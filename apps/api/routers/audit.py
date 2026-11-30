"""审计：动作日志、回放、统计。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from apps.api import audit as audit_mod
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import OPEN_APPROVAL_STATUSES, ActionLog, AgentRun, Approval, ToolCall
from core.errors import not_found
from core.obs import audit_chain as audit_chain_mod
from core.paging import PageParams, paginate_keyset, paginate_stmt
from core.privacy.identity import ERASED_DISPLAY
from core.privacy.service import erased_usernames

router = APIRouter(prefix="/audit", tags=["audit"], dependencies=[Depends(require_any("audit:read"))])


@router.get("/action-logs")
def action_logs(
    ctx: Ctx,
    pg: PageQ,
    agent: str | None = None,
    decision: str | None = None,
    limit: int = Query(30, ge=1, le=200),
    after: str | None = Query(
        None, description="游标：审计日志只增不改，深翻页用游标比 OFFSET 稳定（翻页时不会有新日志把行挤下去）"
    ),
    mode: str = Query("offset", description="offset / keyset"),
) -> dict:
    ctx.require("audit")
    stmt = select(ActionLog)
    if agent:
        stmt = stmt.where(ActionLog.agent == agent)
    if decision:
        stmt = stmt.where(ActionLog.decision == decision)
    # 分页开关：不传 page_size 时仍按旧的 limit 截断（前端行为不变），
    # 只在 meta.pagination 里多给一个真实 total，让"还有多少条"可见。
    params = pg if pg.enabled else PageParams(page=1, page_size=limit)
    if after or mode == "keyset":
        rows, pagination = paginate_keyset(ctx.session, stmt, ActionLog.created_at, params, cursor=after)
    else:
        rows, pagination = paginate_stmt(
            ctx.session, stmt.order_by(ActionLog.created_at.desc(), ActionLog.id.desc()), params
        )
    erased = erased_usernames(ctx.session, [row.decision_by for row in rows if row.decision_by])
    return respond(
        ctx,
        [
            {
                "log_id": row.id,
                "log_no": row.log_no,
                "run_id": row.run_id,
                "agent": row.agent,
                "action_id": row.action_id,
                "approval_id": row.approval_id,
                "decision": row.decision,
                # 库里的明文不能动（审计链有哈希），只在读出来时按注销台账脱敏
                "decision_by": ERASED_DISPLAY if row.decision_by in erased else row.decision_by,
                "snapshot_version": row.snapshot_version,
                "prompt_version": row.prompt_version,
                "model": row.model,
                "created_at": row.created_at.isoformat(),
                "suggestion": (row.suggestion or {}).get("conclusion") if isinstance(row.suggestion, dict) else None,
            }
            for row in rows
        ],
        extra={"pagination": pagination},
    )


@router.get("/action-logs/{log_id}")
def action_log_detail(ctx: Ctx, log_id: str) -> dict:
    ctx.require("audit")
    row = ctx.session.get(ActionLog, log_id)
    if row is None:
        raise not_found("审计日志", log_id)
    return respond(
        ctx,
        {
            "log_id": row.id,
            "log_no": row.log_no,
            "run_id": row.run_id,
            "agent": row.agent,
            "action_id": row.action_id,
            "approval_id": row.approval_id,
            "suggestion": row.suggestion,
            "evidence": row.evidence,
            "tool_trace": row.tool_trace,
            "snapshot_version": row.snapshot_version,
            "prompt_version": row.prompt_version,
            "model": row.model,
            "tokens_in": row.tokens_in,
            "tokens_out": row.tokens_out,
            "cost_usd": float(row.cost_usd or 0),
            "decision": row.decision,
            "decision_by": (
                ERASED_DISPLAY
                if row.decision_by in erased_usernames(ctx.session, [row.decision_by] if row.decision_by else [])
                else row.decision_by
            ),
            "decision_at": row.decision_at.isoformat() if row.decision_at else None,
            "receipt": row.receipt,
            "created_at": row.created_at.isoformat(),
        },
    )


@router.get("/runs/{run_id}/replay")
def replay(ctx: Ctx, run_id: str) -> dict:
    """回放：按序返回工具调用与快照，字段缺失即 C12 不通过。"""
    ctx.require("audit")
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行记录", run_id)
    tools = (
        ctx.session.execute(select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)).scalars().all()
    )
    log = (
        ctx.session.execute(
            select(ActionLog)
            .where(ActionLog.run_id == run_id)
            .order_by(ActionLog.created_at.desc(), ActionLog.id.desc())
        )
        .scalars()
        .first()
    )
    snapshots = sorted({item.snapshot_version for item in tools if item.snapshot_version})
    return respond(
        ctx,
        {
            "run_id": run_id,
            "agent": run.agent,
            "agent_version": run.agent_version,
            "prompt_version": log.prompt_version if log else "v1",
            "model": log.model if log else "null",
            "snapshot_versions": snapshots or [run.snapshot_version],
            "tool_trace": [
                {
                    "seq": item.seq,
                    "tool_name": item.tool_name,
                    "type": item.tool_type,
                    "args": item.args,
                    "ok": item.ok,
                    "elapsed_ms": item.elapsed_ms,
                    "result_digest": item.result_digest,
                    "snapshot_version": item.snapshot_version,
                }
                for item in tools
            ],
            "output": run.output,
            "replayable": bool(tools) and bool(snapshots or run.snapshot_version),
        },
    )


@router.get("/stats")
def stats(ctx: Ctx) -> dict:
    ctx.require("audit")
    total_tools = ctx.session.execute(select(func.count(ToolCall.id))).scalar_one()
    failed_tools = ctx.session.execute(select(func.count(ToolCall.id)).where(ToolCall.ok.is_(False))).scalar_one()
    avg_elapsed = ctx.session.execute(select(func.coalesce(func.avg(ToolCall.elapsed_ms), 0))).scalar_one()
    runs = ctx.session.execute(select(func.count(AgentRun.id))).scalar_one()
    degraded = ctx.session.execute(select(func.count(AgentRun.id)).where(AgentRun.degraded.is_(True))).scalar_one()
    approvals_total = ctx.session.execute(select(func.count(Approval.id))).scalar_one()
    approvals_pending = ctx.session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
    ).scalar_one()
    tokens = ctx.session.execute(
        select(func.coalesce(func.sum(AgentRun.tokens_in + AgentRun.tokens_out), 0))
    ).scalar_one()
    return respond(
        ctx,
        {
            "runs": int(runs),
            "degraded_runs": int(degraded),
            "tool_calls": int(total_tools),
            "tool_failure_rate": round(failed_tools / total_tools, 4) if total_tools else 0,
            "avg_tool_elapsed_ms": round(float(avg_elapsed), 1),
            "tokens_total": int(tokens),
            "approvals_total": int(approvals_total),
            "approvals_pending": int(approvals_pending),
            "interception": {
                "pending_ratio": round(approvals_pending / approvals_total, 4) if approvals_total else 0,
                "note": "审批拦截率 = 未决审批 / 全部审批",
            },
        },
    )


# ---------------------------------------------------------------- 防篡改链


@router.get("/integrity")
def audit_integrity(ctx: Ctx) -> dict:
    """校验 action_log 的哈希链，返回三类问题而不是一个 bool。

    `tampered` = 内容被改过；`broken` = 中间少了一行；`forks` = 两条日志指向同一条前驱
    （并发写入的痕迹，也可能是插入）。排障时这三者的处理方式完全不同，所以分开报。

    `unsealed` 是加链之前写的历史行，如实计数——把"未纳入链"混进"校验通过"，
    等于宣称保护了一段其实没保护的历史。
    """
    ctx.require("audit")
    return respond(ctx, audit_chain_mod.verify(ctx.session))


@router.post("/integrity/backfill")
def audit_backfill(ctx: Ctx) -> dict:
    """给历史日志补链。只补空值，已有链不动。

    刻意限定管理员：这个动作会改变历史行。更关键的是——**它不能用来"修复"校验失败**。
    如果一行已有 entry_hash 却对不上，说明它被改过，补链会把这个事实抹掉。
    """
    ctx.require("audit")
    if ctx.role != "admin":
        from core.errors import forbidden

        raise forbidden("补链会写入历史记录，只允许系统管理员执行", role=ctx.role)
    result = audit_chain_mod.backfill(ctx.session)
    if result["backfilled"]:
        # 补链本身也是一次对审计数据的修改，必须留痕；留痕的这一条会被正常封存
        audit_mod.record(ctx, "audit_chain_backfilled", result)
    return respond(ctx, result)
