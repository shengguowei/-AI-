"""Agent 运行、运行记录、工具轨迹、证据溯源。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.agents.runner import AgentRunner
from core.db.models import AgentRun, EvidenceItem, ToolCall
from core.errors import not_found, state_conflict
from core.tools.spec import ToolContext

router = APIRouter(tags=["agents"])

# Agent → 运行它所需的权限点。
# 这张表是「能力」与「权限」两层之间的桥：`require("run_agent")` 回答
# "这个人能不能跑 Agent"，这里回答"能跑哪一个"。少了它，客服可以跑库龄诊断、
# 财务可以跑退货定级——菜单藏起来了，接口却敞着，部门隔离就只是视觉设计。
AGENT_PERMISSIONS: dict[str, str] = {
    "inventory_risk": "replenishment:run",
    "discrepancy": "discrepancy:run",
    "aging_disposition": "aging:run",
    "returns_grading": "returns:run",
    # 财务域第一个：只读归因。没有登记这一条，`get(agent)` 返回 None，
    # 于是只要具备 "能跑 Agent" 这一个能力，任何部门都能跑财务分析——
    # 菜单藏起来了，接口却敞着。
    "profit_attribution": "finance:run",
    # 运营域第一个。注意这里**没有**对应的 `sales:read`：
    # 销量诊断产出的是"给运营的行动建议"，不是报表；管理层要看结论走运营复盘，
    # 不需要自己跑一次模型。所以可见范围就按"能跑的人"算，与 finance 那边
    # （run_perm 换成 read 后正好是 finance:read）不一样。
    "sales_diagnosis": "sales:run",
}


def _visible_agents(ctx: Ctx) -> set[str]:
    """当前账号能看到哪几个 Agent 的运行记录。

    `/runs` 只校验了能力 `read`，而运行结论里存的就是各 Agent 的诊断原文——
    客服可以绕开库龄菜单，直接从这个接口读到库龄结论。所以按"能看哪个资源"
    收窄：跑它需要 `*:run`，读它的结论需要对应的 `*:read`。
    """
    allowed: set[str] = set()
    for agent, run_perm in AGENT_PERMISSIONS.items():
        read_perm = run_perm.replace(":run", ":read")
        if ctx.has_perm(run_perm) or ctx.has_perm(read_perm):
            allowed.add(agent)
    return allowed


def _ensure_visible(ctx: Ctx, agent: str) -> None:
    if agent not in _visible_agents(ctx):
        ctx.require_perm(AGENT_PERMISSIONS.get(agent, "read").replace(":run", ":read"))


class RunRequest(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)
    trigger: str = "manual"
    options: dict[str, Any] = Field(default_factory=dict)
    # 幂等键：同一把 key 在 24 小时内重复提交，直接回放上次结果，不再花一次模型钱。
    # 最典型的用途是事件重投与用户连点——没有它，"重复提交"就是双倍账单加两条互相矛盾的结论。
    idempotency_key: str | None = Field(default=None, max_length=96)
    # 超时预算：不中断执行，但超了必须留痕（status=timeout + 告警），否则 SLA 违约是隐形的
    timeout_ms: int | None = Field(default=None, ge=1000, le=600_000)
    max_attempts: int = Field(default=3, ge=1, le=5)


@router.post("/agents/{agent}/run")
def run_agent(ctx: Ctx, agent: str, payload: RunRequest) -> dict:
    ctx.require("run_agent")
    # 能力层只回答"能不能跑 Agent"，具体能跑哪一个由下面这行决定。
    required = AGENT_PERMISSIONS.get(agent)
    if required:
        ctx.require_perm(required)
    runner = AgentRunner(ctx.session, ctx.clock, ctx.settings)
    result = runner.run(
        agent,
        payload.input,
        trigger=payload.trigger,
        actor=ctx.actor,
        options=payload.options,
        trace_id=ctx.trace_id,
        parent_span_id=ctx.span_id or None,
        idempotency_key=payload.idempotency_key,
        timeout_ms=payload.timeout_ms,
        max_attempts=payload.max_attempts,
        shop_scope=ctx.shop_scope,
    )
    data = dict(result["output"])
    data["tool_trace"] = result["tool_trace"]
    return respond(
        ctx,
        data,
        degraded=result["degraded"],
        extra={
            "run_id": result["run_id"],
            "run_status": result["status"],
            "duration_ms": result["duration_ms"],
            "trace_id": result.get("trace_id"),
            # 结果可还原：把提示词版本、模型、成本直接带回，前端能在结论旁标注来源，
            # "这句结论是哪个提示词第几版写的"不用再查一次接口
            "provenance": result.get("provenance"),
            # 幂等重放必须显式告知：否则调用方以为这次真的又跑了一遍
            "replayed": result.get("replayed", False),
            "reliability": result.get("reliability"),
        },
    )


@router.get("/runs")
def list_runs(
    ctx: Ctx,
    agent: str | None = None,
    status: str | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> dict:
    ctx.require("read")
    visible = _visible_agents(ctx)
    stmt = select(AgentRun).where(AgentRun.agent.in_(visible))
    if agent:
        stmt = stmt.where(AgentRun.agent == agent)
    if status:
        stmt = stmt.where(AgentRun.status == status)
    rows = ctx.session.execute(stmt.order_by(AgentRun.started_at.desc(), AgentRun.id.desc()).limit(limit)).scalars().all()
    return respond(
        ctx,
        [
            {
                "run_id": row.run_id,
                "agent": row.agent,
                "agent_version": row.agent_version,
                "status": row.status,
                "degraded": row.degraded,
                "trigger": row.trigger,
                "snapshot_version": row.snapshot_version,
                "started_at": row.started_at.isoformat(),
                "duration_ms": row.duration_ms,
                "prompt_version": row.prompt_version,
                # 指纹与版本一起给：只有版本号时，"有人原地改了 md 文件"这件事看不出来
                "prompt_digest": row.prompt_digest,
                # 灰度与模型路由的决定理由。没有它，配置改了之后无法回答
                # "这一版是谁选的"，审计只留配置变更也串不到具体运行。
                "routing_reason": row.routing_reason,
                "model": row.model,
                "model_provider": row.model_provider,
                "cost_usd": float(row.cost_usd or 0),
                # 任务可靠性：这一行是不是重试、还能不能再试，列表里就要看得见
                "attempt_no": row.attempt_no,
                "max_attempts": row.max_attempts,
                "retry_of": row.retry_of,
                "timeout_ms": row.timeout_ms,
                "retryable": row.status in AgentRunner.RETRYABLE,
                "conclusion": (row.output or {}).get("conclusion", "")[:120],
            }
            for row in rows
        ],
    )


@router.get("/runs/{run_id}")
def get_run(ctx: Ctx, run_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if row is None:
        raise not_found("运行记录", run_id)
    _ensure_visible(ctx, row.agent)
    return respond(
        ctx,
        row.output or {},
        degraded=row.degraded,
        extra={
            "run_status": row.status,
            "attempt_no": row.attempt_no,
            "max_attempts": row.max_attempts,
            "retry_of": row.retry_of,
            "timeout_ms": row.timeout_ms,
            "cancel_requested": row.cancel_requested,
            "duration_ms": row.duration_ms,
            "error_code": row.error_code,
            "retryable": row.status in AgentRunner.RETRYABLE,
        },
    )


@router.get("/runs/{run_id}/tools")
def get_run_tools(ctx: Ctx, run_id: str) -> dict:
    ctx.require("read")
    # 工具轨迹里带着参数与结果摘要，同样按 agent 可见范围收窄
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is not None:
        _ensure_visible(ctx, run.agent)
    rows = ctx.session.execute(
        select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)
    ).scalars().all()
    return respond(
        ctx,
        [
            {
                "seq": row.seq,
                "tool_name": row.tool_name,
                "type": row.tool_type,
                "args": row.args,
                "ok": row.ok,
                "elapsed_ms": row.elapsed_ms,
                "source_system": row.source_system,
                "snapshot_version": row.snapshot_version,
                "error_code": row.error_code,
                "result_digest": row.result_digest,
            }
            for row in rows
        ],
    )


@router.post("/runs/{run_id}/cancel")
def cancel_run(ctx: Ctx, run_id: str) -> dict:
    ctx.require("run_agent")
    row = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if row is None:
        raise not_found("运行记录", run_id)
    _ensure_visible(ctx, row.agent)
    # 取消是"请求"不是"生效"：Agent 同步执行，跑到一半拦不住。
    # 但"已经跑完了还说取消成功"是撒谎——那种情况必须明确 409。
    if row.status in AgentRunner.TERMINAL:
        raise state_conflict(
            f"运行已经结束（{row.status}），取消不了。想重来请用重试。",
            run_id=run_id,
            status=row.status,
        )
    row.cancel_requested = True
    row.status = "cancelled"
    row.error_code = "WH-409-CANCELLED"
    row.finished_at = ctx.clock.now()
    ctx.session.flush()
    return respond(ctx, {"run_id": run_id, "status": row.status, "cancelled": True})


@router.post("/runs/{run_id}/retry")
def retry_run(ctx: Ctx, run_id: str) -> dict:
    """重跑一次失败/超时/被取消的运行。

    三条硬规则：
    1. 只有没做成的能重试——succeeded/degraded 是"做成了"，重跑只是重复烧钱；
    2. 有次数上限，超过就报 409 让人去看原因，而不是无限重试把预算烧穿；
    3. 新的一次必须挂 `retry_of`，否则"这是第几次、上次为什么失败"永远查不出来。
    """
    ctx.require("run_agent")
    row = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if row is None:
        raise not_found("运行记录", run_id)
    _ensure_visible(ctx, row.agent)
    required = AGENT_PERMISSIONS.get(row.agent)
    if required:
        ctx.require_perm(required)
    if row.status not in AgentRunner.RETRYABLE:
        raise state_conflict(
            f"运行状态为 {row.status}，不需要重试（只有 failed / timeout / cancelled 可重试）",
            run_id=run_id,
            status=row.status,
        )
    if row.attempt_no >= row.max_attempts:
        raise state_conflict(
            f"已经重试 {row.attempt_no} 次，达到上限 {row.max_attempts}。请先排查原因再手工重跑。",
            run_id=run_id,
            attempt_no=row.attempt_no,
            max_attempts=row.max_attempts,
        )
    if row.cancel_requested:
        raise state_conflict("这次运行已被取消，不允许再自动重试", run_id=run_id)

    runner = AgentRunner(ctx.session, ctx.clock, ctx.settings)
    result = runner.run(
        row.agent,
        row.input or {},
        trigger=row.trigger,
        actor=ctx.actor,
        options={},
        trace_id=row.trace_id,
        # 幂等键继承 + 带上尝试序号：既保证"重试 ≠ 重复提交"，
        # 又保证同一把键的重试不会被误判成重放
        idempotency_key=f"{row.idempotency_key}#{row.attempt_no + 1}" if row.idempotency_key else None,
        attempt_no=row.attempt_no + 1,
        max_attempts=row.max_attempts,
        timeout_ms=row.timeout_ms,
        retry_of=row.run_id,
    )
    data = dict(result["output"])
    data["tool_trace"] = result["tool_trace"]
    return respond(
        ctx,
        data,
        degraded=result["degraded"],
        extra={
            "run_id": result["run_id"],
            "run_status": result["status"],
            "duration_ms": result["duration_ms"],
            "trace_id": result.get("trace_id"),
            "provenance": result.get("provenance"),
            "reliability": result.get("reliability"),
            "retried_from": run_id,
        },
    )


@router.post("/runs/reap")
def reap_runs(ctx: Ctx) -> dict:
    """手工触发孤儿回收。启动时会自动跑一次，这里给运维一个随时可点的入口。"""
    ctx.require("run_agent")
    from core.agents.reaper import reap_stale_runs

    result = reap_stale_runs(ctx.session, ctx.clock)
    return respond(ctx, result)


@router.get("/evidence/{evidence_id}")
def evidence(ctx: Ctx, evidence_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.execute(select(EvidenceItem).where(EvidenceItem.id == evidence_id)).scalar_one_or_none()
    if row is None:
        rows = ctx.session.execute(
            select(EvidenceItem).where(EvidenceItem.run_id == evidence_id).limit(1)
        ).scalars().first()
        row = rows
    if row is None:
        alt = ctx.session.execute(
            select(EvidenceItem).where(EvidenceItem.source_pk == evidence_id).limit(1)
        ).scalars().first()
        row = alt
    if row is None:
        raise not_found("证据", evidence_id)

    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    source_row = _resolve_source(ctx, row.source_table, row.source_pk, tool_ctx)
    linked = []
    if row.source_table == "v_inventory_position":
        from core.db.models import InventoryLedger

        sku, _, warehouse = row.source_pk.partition("|")
        linked = [
            item.id
            for item in ctx.session.execute(
                select(InventoryLedger).where(InventoryLedger.sku == sku, InventoryLedger.warehouse_code == warehouse).limit(5)
            ).scalars()
        ]
    return respond(
        ctx,
        {
            "evidence_id": row.id,
            "run_id": row.run_id,
            "claim": row.claim,
            "value": float(row.value_num) if row.value_num is not None else row.value_text,
            "unit": row.unit,
            "source": {"table": row.source_table, "pk": row.source_pk, "row": source_row},
            "snapshot": {"version": row.snapshot_version, "as_of": row.as_of.isoformat()},
            "linked_ledger": linked,
        },
    )


def _resolve_source(ctx: Ctx, table: str, pk: str, tool_ctx: ToolContext) -> Any:
    from core.db.models import (
        Batch,
        EventInbox,
        InboundOrderLine,
        InventoryLedger,
        InventorySnapshotLine,
        ProductMapping,
        ReturnCase,
        SalesDaily,
    )

    if table == "v_inventory_position":
        sku, _, warehouse = pk.partition("|")
        from core.domain import snapshot as snapshot_service

        summary = snapshot_service.position_summary(ctx.session, sku, warehouse)
        return {
            "sku": summary["sku"],
            "warehouse_code": summary["warehouse_code"],
            "available_qty": summary["available_qty"],
            "reserved_qty": summary["reserved_qty"],
            "unsellable_qty": summary["unsellable_qty"],
            "frozen_qty": summary["frozen_qty"],
            "in_transit_qty": summary["in_transit_qty"],
            "amount": f"{summary['amount']:.4f}",
            "currency": "USD",
        }
    if table == "sales_daily":
        sku, _, rest = pk.partition("|")
        warehouse, _, window = rest.partition("|")
        if not warehouse:
            # 同一张表上有两种 pk 格式，靠"第二段是不是空"区分（仓代码里不含 `|`）：
            # `sku|warehouse|window` 给库存诊断用，看某个仓的近期日均；
            # `sku|起始日` 给销量诊断用，看窗口内的逐日序列（多仓求和）。
            # 后者不能复用前者：诊断要的是逐日曲线，均值会把"活动第一天冲高、
            # 第四天回落"压成一条平线——而那道回落正是它要发现的东西。
            start = date.fromisoformat(rest) if rest else None
            stmt = select(SalesDaily).where(SalesDaily.sku == sku)
            if start:
                stmt = stmt.where(SalesDaily.stat_date >= start, SalesDaily.stat_date <= start + timedelta(days=6))
            rows = ctx.session.execute(stmt.order_by(SalesDaily.stat_date, SalesDaily.id)).scalars().all()
            by_day: dict[str, int] = {}
            for row in rows:
                key = row.stat_date.isoformat()
                by_day[key] = by_day.get(key, 0) + row.qty
            return {
                "sku": sku,
                "window": [start.isoformat(), (start + timedelta(days=6)).isoformat()] if start else None,
                "daily": [{"date": key, "qty": value} for key, value in sorted(by_day.items())],
                "sample_days": len(by_day),
                "total_qty": sum(by_day.values()),
            }
        rows = ctx.session.execute(
            select(SalesDaily)
            .where(SalesDaily.sku == sku, SalesDaily.warehouse_code == warehouse)
            .order_by(SalesDaily.stat_date.desc(), SalesDaily.id.desc())
            .limit(7)
        ).scalars().all()
        return {
            "sku": sku,
            "warehouse_code": warehouse,
            "window": window,
            "avg_daily": round(sum(r.qty for r in rows) / max(len(rows), 1), 2),
            "sample_days": len(rows),
        }
    if table == "promotion_plan":
        from core.db.models import PromotionPlan

        sku, _, start = pk.partition("|")
        stmt = select(PromotionPlan).where(PromotionPlan.sku == sku)
        if start:
            stmt = stmt.where(PromotionPlan.start_date == date.fromisoformat(start))
        row = ctx.session.execute(stmt.order_by(PromotionPlan.start_date, PromotionPlan.id)).scalars().first()
        return (
            {
                "sku": row.sku,
                "marketplace": row.marketplace,
                "start_date": row.start_date.isoformat(),
                "end_date": row.end_date.isoformat(),
                "uplift_ratio": float(row.uplift_ratio or 1),
                "status": row.status,
            }
            if row
            else None
        )
    if table == "price_change_task":
        from core.db.models import PriceChangeTask

        row = ctx.session.execute(select(PriceChangeTask).where(PriceChangeTask.task_no == pk)).scalars().first()
        return (
            {
                "task_no": row.task_no,
                "sku": row.sku,
                "status": row.status,
                "from_price": float(row.current_price) if row.current_price is not None else None,
                "target_price": float(row.target_price) if row.target_price is not None else None,
                "reason_code": row.reason_code,
                "effective_at": row.effective_at.isoformat() if row.effective_at else None,
            }
            if row
            else None
        )
    if table == "listing":
        from core.db.models import Listing

        row = ctx.session.execute(select(Listing).where(Listing.sku == pk)).scalars().first()
        return (
            {
                "sku": row.sku,
                "store_name": row.store_name,
                "marketplace": row.marketplace,
                "status": row.status,
                "price": float(row.price) if row.price is not None else None,
                "currency": row.currency,
                "sync_status": row.sync_status,
                "last_price_change_at": (
                    row.last_price_change_at.isoformat() if row.last_price_change_at else None
                ),
            }
            if row
            else None
        )
    if table == "inbound_order_line":
        row = ctx.session.get(InboundOrderLine, pk)
        return (
            {
                "line_id": row.id,
                "sku": row.sku,
                "qty_ordered": row.qty_ordered,
                "qty_open": row.qty_open,
                "expected_sellable_date": row.expected_sellable_date.isoformat() if row.expected_sellable_date else None,
                "status": row.status,
            }
            if row
            else None
        )
    if table == "product_mapping":
        sku, _, warehouse = pk.partition("|")
        row = ctx.session.execute(
            select(ProductMapping).where(ProductMapping.sku == sku, ProductMapping.warehouse_code == warehouse)
        ).scalar_one_or_none()
        return {"sku": sku, "box_qty": row.box_qty if row else None, "title_cn": row.title_cn if row else None}
    if table == "batch":
        row = ctx.session.get(Batch, pk)
        return (
            {
                "batch_id": row.id,
                "batch_no": row.batch_no,
                "first_received_at": row.first_received_at.isoformat(),
                "qty_remaining": row.qty_remaining,
                "bin_code": row.bin_code,
                "quality_status": row.quality_status,
            }
            if row
            else None
        )
    if table == "inventory_snapshot_line":
        stmt = select(InventorySnapshotLine).where(InventorySnapshotLine.batch_id == pk)
        row = ctx.session.execute(
            stmt.order_by(InventorySnapshotLine.created_at.desc(), InventorySnapshotLine.id.desc())
        ).scalars().first()
        if row is None:
            return None
        return {
            "batch_id": row.batch_id,
            "sku": row.sku,
            "available_qty": row.available_qty,
            "reserved_qty": row.reserved_qty,
            "unsellable_qty": row.unsellable_qty,
            "age_days": row.age_days,
            "amount": f"{row.amount:.4f}",
        }
    if table == "event_inbox":
        row = ctx.session.execute(select(EventInbox).where(EventInbox.event_id == pk)).scalar_one_or_none()
        return (
            {"event_id": row.event_id, "type": row.type, "qty": row.qty, "payload": row.payload, "occurred_at": row.occurred_at.isoformat()}
            if row
            else None
        )
    if table == "inventory_ledger":
        if "|" in pk:
            # 销量诊断用的 pk 是 `sku|起始日`：证据说的是"期内入库 N 次"这种汇总，
            # 没有单行主键可指。这里回落成那一段的事件清单与分类计数，
            # 而不是返回 None 让人以为证据查不到。
            sku, _, start = pk.partition("|")
            stmt = select(InventoryLedger).where(InventoryLedger.sku == sku)
            if start:
                stmt = stmt.where(InventoryLedger.occurred_at >= date.fromisoformat(start))
            rows = ctx.session.execute(stmt.order_by(InventoryLedger.occurred_at, InventoryLedger.id)).scalars().all()
            counts: dict[str, int] = {}
            for item in rows:
                counts[item.event_type] = counts.get(item.event_type, 0) + 1
            return {
                "sku": sku,
                "since": start,
                "events": len(rows),
                "by_type": counts,
                "note": "汇总回查。qty_after 是批次级快照，不据此判断每日可售",
            }
        row = ctx.session.get(InventoryLedger, pk)
        return (
            {
                "id": row.id,
                "event_type": row.event_type,
                "qty_delta": row.qty_delta,
                "qty_after": row.qty_after,
                "ref_no": row.ref_no,
                "occurred_at": row.occurred_at.isoformat(),
            }
            if row
            else None
        )
    if table == "return_case":
        row = ctx.session.get(ReturnCase, pk)
        return (
            {
                "rma_no": row.rma_no,
                "qty": row.qty,
                "refund_status": row.refund_status,
                "physical_status": row.physical_status,
                "qc_status": row.qc_status,
                "image_score": float(row.image_score) if row.image_score is not None else None,
            }
            if row
            else None
        )
    if table in ("operation_log", "sync_log"):
        from core.adapters.base import get_adapter

        logs = get_adapter("wms").get_operation_logs(tool_ctx, sku="SKU-A", window_days=7).data if table == "operation_log" else get_adapter("oms").get_sync_logs(tool_ctx, sku="SKU-A", window_days=7).data
        return {"note": "外部旁路日志（Mock 数据集）", "rows": logs}
    if table == "fin_channel_order":
        # pk = "期间" 或 "期间|渠道"。汇总类证据没有单行主键，
        # 所以按"期间 + 维度"回查那一组日汇总，返回的是能被核对的合计，不是一句占位说明。
        from core.db.models import FinChannelOrder
        from core.tools.finance import month_end

        period, _, channel = pk.partition("|")
        start = date.fromisoformat(f"{period}-01")
        stmt = select(FinChannelOrder).where(
            FinChannelOrder.stat_date >= start, FinChannelOrder.stat_date <= month_end(period)
        )
        if channel and channel != "all":
            stmt = stmt.where(FinChannelOrder.channel == channel)
        rows = list(ctx.session.execute(stmt).scalars())
        if not rows:
            return None
        return {
            "period": period,
            "channel": channel or "all",
            "rows": len(rows),
            "stores": sorted({row.store_name for row in rows}),
            "gross": f"{sum(row.gross_amount for row in rows):.4f}",
            "refund": f"{sum(row.refund_amount for row in rows):.4f}",
            "cost": f"{sum(row.cost_amount for row in rows):.4f}",
            "platform_fee": f"{sum(row.fee_amount for row in rows):.4f}",
            "ad_fee": f"{sum(row.ad_amount for row in rows):.4f}",
            "qty": sum(row.qty for row in rows),
        }
    if table == "fin_expense":
        # pk = "期间" 或 "期间|科目"。科目为 all 时返回该期间全部（不含广告）。
        from core.db.models import FinExpense

        period, _, category = pk.partition("|")
        stmt = select(FinExpense).where(FinExpense.period == period)
        if category and category != "all":
            stmt = stmt.where(FinExpense.category == category)
        rows = list(ctx.session.execute(stmt).scalars())
        if not rows:
            return None
        booked = [row for row in rows if row.category != "advertising"]
        return {
            "period": period,
            "category": category or "all",
            "rows": len(rows),
            "expense_no": [row.expense_no for row in rows][:5],
            "amount_excl_ad": f"{sum(row.amount for row in booked):.4f}",
            "statuses": sorted({row.status for row in rows}),
        }
    if table == "fin_period":
        from core.db.models import FinPeriod

        row = ctx.session.execute(select(FinPeriod).where(FinPeriod.period == pk)).scalar_one_or_none()
        return (
            {
                "period": row.period,
                "status": row.status,
                "closed_at": row.closed_at.isoformat() if row.closed_at else None,
                "has_checkpoint": bool(row.checkpoint),
            }
            if row
            else None
        )
    return {"note": f"{table} 为计算/聚合来源，原始行见同名接口"}
