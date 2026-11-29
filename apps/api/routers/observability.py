"""可观测性接口：链路、指标、告警、健康检查。

对外提供的东西刻意分成三类，对应用户的三种问题：
- 这次为什么慢/错了 → /trace、/runs/{id}/timeline
- 整体现在什么状态 → /summary、/timeseries
- 需不需要人马上处理 → /alerts、/health/ready
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    ActionLog,
    ActionRequest,
    AgentRun,
    AlertEvent,
    Approval,
    EvidenceItem,
    OutputRevision,
    ToolCall,
    TraceSpan,
)
from core.errors import not_found
from core.obs import slo
from core.obs.alerts import ack_alert, close_alert, list_alerts, scan_overdue_approvals, to_dict
from core.obs.metrics import summary as metric_summary
from core.obs.metrics import timeseries as metric_timeseries
from core.obs.tracer import span_tree
from core.tools import breaker

router = APIRouter(
    tags=["observability"], dependencies=[Depends(require_any("observability:read"))]
)


class AckRequest(BaseModel):
    note: str = Field(min_length=5, max_length=500)


class CloseRequest(BaseModel):
    note: str | None = None


@router.get("/observability/summary")
def observability_summary(ctx: Ctx, window_minutes: int = Query(60, ge=5, le=1440)) -> dict:
    ctx.require("read")
    data = metric_summary(ctx.session, window_minutes=window_minutes)
    data["thresholds"] = {
        "slow_run_ms": ctx.settings.slow_run_ms,
        "slow_tool_ms": ctx.settings.slow_tool_ms,
        "slow_request_ms": ctx.settings.slow_request_ms,
        "approval_ttl_hours": ctx.settings.approval_ttl_hours,
    }
    return respond(ctx, data)


@router.get("/observability/slo")
def observability_slo(ctx: Ctx) -> dict:
    """SLO 与错误预算：三个 SLI、预算余量、1h/6h 烧穿速度。

    和 /summary 的区别：summary 是"现在什么样"，这里是"这算不算好"。
    样本不足时 `calibrating` 为 true——那意味着这些百分比还不能当承诺用。
    """
    ctx.require("read")
    return respond(ctx, slo.evaluate(ctx.session))


@router.get("/observability/timeseries")
def observability_timeseries(
    ctx: Ctx,
    name: str | None = None,
    window_minutes: int = Query(180, ge=5, le=1440),
    step_minutes: int = Query(5, ge=1, le=120),
) -> dict:
    ctx.require("read")
    return respond(ctx, metric_timeseries(ctx.session, name=name, window_minutes=window_minutes, step_minutes=step_minutes))


@router.get("/observability/trace/{trace_id}")
def observability_trace(ctx: Ctx, trace_id: str) -> dict:
    ctx.require("read")
    tree = span_tree(ctx.session, trace_id)
    if not tree["spans"]:
        # 兼容：前端手上只有 run_id 时也能直接拿到链路
        run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == trace_id)).scalar_one_or_none()
        if run is not None and run.trace_id:
            tree = span_tree(ctx.session, run.trace_id)
    if not tree["spans"]:
        raise not_found("调用链", trace_id)
    return respond(ctx, tree)


@router.get("/observability/runs/{run_id}/timeline")
def run_timeline(ctx: Ctx, run_id: str) -> dict:
    """把一次运行的全过程按时间铺开：span、工具、证据、动作、修订。"""
    ctx.require("read")
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行记录", run_id)

    events: list[dict[str, Any]] = []
    spans = ctx.session.execute(
        select(TraceSpan).where(TraceSpan.run_id == run_id).order_by(TraceSpan.started_at, TraceSpan.id)
    ).scalars().all()
    for span in spans:
        events.append(
            {
                "at": span.started_at.isoformat(),
                "kind": "span",
                "name": span.name,
                "status": span.status,
                "duration_ms": span.duration_ms,
                "detail": span.attributes or {},
            }
        )

    tools = ctx.session.execute(select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)).scalars().all()
    for tool in tools:
        events.append(
            {
                "at": tool.created_at.isoformat(),
                "kind": "tool",
                "name": tool.tool_name,
                "status": "ok" if tool.ok else "error",
                "duration_ms": tool.elapsed_ms,
                "detail": {"args": tool.args, "error_code": tool.error_code},
            }
        )

    evidence = ctx.session.execute(select(EvidenceItem).where(EvidenceItem.run_id == run_id)).scalars().all()
    for item in evidence:
        events.append(
            {
                "at": item.created_at.isoformat(),
                "kind": "evidence",
                "name": item.id,
                "status": "ok",
                "duration_ms": 0,
                "detail": {"claim": item.claim, "source": f"{item.source_table}#{item.source_pk}"},
            }
        )

    actions = ctx.session.execute(select(ActionRequest).where(ActionRequest.run_id == run_id)).scalars().all()
    for action in actions:
        events.append(
            {
                "at": action.created_at.isoformat(),
                "kind": "action",
                "name": action.action_no,
                "status": action.status,
                "duration_ms": 0,
                "detail": {"type": action.action_type, "payload": action.payload},
            }
        )

    revisions = ctx.session.execute(
        select(OutputRevision).where(OutputRevision.run_id == run_id).order_by(OutputRevision.revision_no)
    ).scalars().all()
    for revision in revisions:
        events.append(
            {
                "at": revision.created_at.isoformat(),
                "kind": "revision",
                "name": f"r{revision.revision_no}",
                "status": revision.status,
                "duration_ms": 0,
                "detail": {"editor": revision.editor_id, "reason": revision.reason, "ops": len(revision.ops or [])},
            }
        )

    events.sort(key=lambda item: item["at"])
    return respond(
        ctx,
        {
            "run_id": run_id,
            "agent": run.agent,
            "status": run.status,
            "trace_id": run.trace_id,
            "started_at": run.started_at.isoformat(),
            "duration_ms": run.duration_ms,
            "revision_no": max((item.revision_no for item in revisions), default=0),
            "events": events,
        },
    )


@router.get("/observability/alerts")
def observability_alerts(
    ctx: Ctx,
    status: str | None = None,
    severity: str | None = None,
    code: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    ctx.require("read")
    rows = list_alerts(ctx.session, status=status, severity=severity, code=code, limit=limit)
    open_count = ctx.session.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.status == "open")
    ).scalar_one()
    return respond(ctx, {"items": [to_dict(row) for row in rows], "open_count": int(open_count)})


@router.post("/observability/alerts/scan")
def observability_scan(ctx: Ctx) -> dict:
    """巡检：审批超期、运行积压、库存不变量。可被外部定时任务调用。"""
    ctx.require("ack_alert")
    overdue = scan_overdue_approvals(ctx.session, now=ctx.clock.now())

    from mock.world.invariants import check_all

    broken = 0
    try:
        results = check_all(ctx.session)
        for item in results:
            if not item.get("ok"):
                broken += 1
                from core.obs.alerts import raise_alert

                raise_alert(
                    ctx.session,
                    code="INVARIANT_BROKEN",
                    detail=f"{item.get('code')} {item.get('name')}：{item.get('detail')}",
                    ref_type="invariant",
                    ref_id=str(item.get("code")),
                    at=ctx.clock.now(),
                )
    except Exception:  # noqa: BLE001 - 巡检不能因为单项失败整体报错
        pass

    queued = ctx.session.execute(
        select(func.count(AgentRun.id)).where(AgentRun.status.in_(("queued", "running")))
    ).scalar_one()
    return respond(
        ctx,
        {
            "scanned_at": datetime.now(UTC).isoformat(),
            "overdue_approvals": overdue,
            "broken_invariants": broken,
            "queued_runs": int(queued),
        },
    )


@router.post("/observability/alerts/{alert_no}/ack")
def observability_ack(ctx: Ctx, alert_no: str, payload: AckRequest) -> dict:
    ctx.require("ack_alert")
    alert = ack_alert(ctx.session, alert_no, actor=ctx.actor, note=payload.note)
    return respond(ctx, to_dict(alert))


@router.post("/observability/alerts/{alert_no}/close")
def observability_close(ctx: Ctx, alert_no: str, payload: CloseRequest) -> dict:
    ctx.require("ack_alert")
    alert = close_alert(ctx.session, alert_no, actor=ctx.actor, note=payload.note)
    return respond(ctx, to_dict(alert))


@router.get("/observability/health/live")
def health_live(ctx: Ctx) -> dict:
    """存活探针：只证明进程没死，不查依赖。K8s liveness 用。"""
    return respond(ctx, {"status": "alive", "at": datetime.now(UTC).isoformat()})


@router.get("/observability/health/ready")
def health_ready(ctx: Ctx, request: Request) -> dict:
    """就绪探针：逐项检查依赖，任一致命项失败即 503。

    返回 503 由调度层摘流量；这里不 raise，让运维能看到具体哪一项挂了。
    """
    ctx.require("read")
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, critical: bool = True) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "critical": critical})

    try:
        ctx.session.execute(text("SELECT 1"))
        add("database", True, "SELECT 1 通过")
    except Exception as exc:  # noqa: BLE001
        add("database", False, f"{type(exc).__name__}: {exc}")

    # 先看方言再决定查不查，而不是"查了再吞异常"：PostgreSQL 上一条失败的语句
    # 会把整个事务置为 aborted，后面每一条查询都会报 InFailedSqlTransaction——
    # 表面上只是"表数检查跳过"，实际把整个 ready 探针打成了 500。
    dialect = ctx.session.get_bind().dialect.name
    if dialect == "sqlite":
        tables = ctx.session.execute(
            text("SELECT count(*) FROM sqlite_master WHERE type='table'")
        ).scalar_one()
        add("schema", int(tables) >= 30, f"{tables} 张表")
    else:
        add("schema", True, f"{dialect}：表数检查仅对 SQLite 生效", critical=False)

    add("llm", ctx.settings.llm_enabled, f"mode={ctx.settings.llm_mode}", critical=False)

    try:
        from core.adapters.base import list_adapters

        adapters = list_adapters()
        healthy = [item for item in adapters if item.ok]
        add(
            "adapters",
            len(adapters) >= 6,
            f"{len(adapters)} 个适配器，{len(healthy)} 健康" + (f"，异常：{[a.name for a in adapters if not a.ok]}" if len(healthy) < len(adapters) else ""),
            critical=False,
        )
    except Exception as exc:  # noqa: BLE001
        add("adapters", False, f"{type(exc).__name__}: {exc}", critical=False)

    try:
        probe = ctx.settings.data_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add("disk", True, f"{ctx.settings.data_dir} 可写")
    except Exception as exc:  # noqa: BLE001
        add("disk", False, f"{type(exc).__name__}: {exc}")

    pending = ctx.session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
    ).scalar_one()
    add(
        "approval_backlog",
        int(pending) <= 50,
        f"待审批 {pending} 单",
        critical=False,
    )

    open_alerts = ctx.session.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.status == "open")
    ).scalar_one()
    add("alert_backlog", int(open_alerts) <= 20, f"未确认告警 {open_alerts} 条", critical=False)

    # 限流后端：Redis 不通时业务照常跑（自动降级为进程内），但**保护能力下降**——
    # 多副本各算各的，真实上限变成配置值 × 副本数。所以它不进 critical（不该摘流量），
    # 但必须出现在探针结果里，让值班的人知道"现在这层保护是打折的"。
    limiter = getattr(request.app.state, "read_limiter", None)
    if limiter is not None and getattr(limiter, "backend", "memory") == "redis":
        ping = getattr(limiter, "ping", None)
        healthy = bool(ping()) if callable(ping) else False
        stats = limiter.stats()
        add(
            "rate_limit_backend",
            healthy,
            "Redis 令牌桶正常"
            if healthy
            else f"Redis 不可达，已降级为进程内限流（错误 {stats.get('errors')} 次）；多副本下上限按副本数放大",
            critical=False,
        )

    ready = all(item["ok"] for item in checks if item["critical"])
    return respond(
        ctx,
        {"ready": ready, "checks": checks, "checked_at": datetime.now(UTC).isoformat()},
        extra={"status": "ready" if ready else "not_ready"},
    )


@router.get("/observability/circuits")
def list_circuits(ctx: Ctx) -> dict:
    """外部依赖熔断状态：哪些工具正在被断供、跳了几次、什么时候能探。"""
    ctx.require("read")
    return respond(ctx, breaker.view(ctx.session))


@router.post("/observability/circuits/{key}/reset")
def reset_circuit(ctx: Ctx, key: str) -> dict:
    """手工合闸。确认依赖已恢复时用它跳过冷却期——所以要留痕，找得到人。"""
    # 用 ack_alert 而不是 write：合闸与确认告警是同一类动作，
    # 都是"有人看过并确认了"，不该给所有能写业务数据的人。
    ctx.require("ack_alert")
    return respond(ctx, breaker.reset(ctx.session, key))


@router.get("/observability/stats")
def observability_stats(ctx: Ctx) -> dict:
    """数据量概览，用于判断是否需要归档（span/metric 会持续增长）。"""
    ctx.require("read")

    def count(model: Any) -> int:
        return int(ctx.session.execute(select(func.count(model.id))).scalar_one())

    oldest = ctx.session.execute(select(func.min(TraceSpan.started_at))).scalar_one()
    # 孤儿 span：指向的运行已经不存在了。重置不清监控表时就会攒出来，
    # 看板上表现为「点进去啥也没有」——比没有数据更误导人，所以单独计数。
    orphan_spans = int(
        ctx.session.execute(
            select(func.count(TraceSpan.id)).where(
                TraceSpan.run_id.is_not(None),
                ~TraceSpan.run_id.in_(select(AgentRun.run_id)),
            )
        ).scalar_one()
    )
    return respond(
        ctx,
        {
            "runs": count(AgentRun),
            "tool_calls": count(ToolCall),
            "spans": count(TraceSpan),
            "orphan_spans": orphan_spans,
            "evidence": count(EvidenceItem),
            "actions": count(ActionRequest),
            "approvals": count(Approval),
            "action_logs": count(ActionLog),
            "alerts": count(AlertEvent),
            "revisions": count(OutputRevision),
            "oldest_span_at": oldest.isoformat() if oldest else None,
            "retention_days": ctx.settings.span_retention_days,
        },
    )


# ----------------------------------------------------------------------
# LLM 出口热路由：中台 ↔ 直连
# ----------------------------------------------------------------------
class RouteModeRequest(BaseModel):
    mode: str = Field(pattern="^(auto|hub|direct)$")
    reason: str = Field(default="", max_length=200)


@router.get("/observability/llm-route")
def get_llm_route(ctx: Ctx) -> dict:
    """当前出口、是否配置了降级路径、探测阈值。

    单独做一个端点而不是塞进 /summary：故障时要能一条命令看清"现在到底走哪"，
    而不是在一大坨指标里找。
    """
    ctx.require("read")
    from core.agents.route import get_route

    return respond(ctx, get_route(ctx.settings).snapshot())


@router.put("/observability/llm-route")
def set_llm_route(ctx: Ctx, body: RouteModeRequest) -> dict:
    """人工切出口。切到直连是故障处置动作，必须留操作人与原因。"""
    ctx.require("ack_alert")
    from core.agents.route import get_route

    try:
        snapshot = get_route(ctx.settings).set_mode(body.mode, actor=ctx.actor, reason=body.reason)
    except ValueError as exc:
        from core.errors import ApiError

        raise ApiError(400, "WH-400-INVALID_ARGUMENT", str(exc), {"field": "mode"}) from exc

    # 切换是运维动作，必须进审计流水：事后要能回答"是谁在几点把流量切走的"
    from apps.api.audit import record

    record(
        ctx,
        "llm_route_switched",
        {"mode": body.mode, "reason": body.reason or "未说明", "active": snapshot["active"]},
    )
    return respond(ctx, snapshot)
