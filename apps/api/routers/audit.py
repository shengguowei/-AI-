"""审计：动作日志、回放、统计。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import OPEN_APPROVAL_STATUSES, ActionLog, AgentRun, Approval, ToolCall
from core.errors import not_found

router = APIRouter(
    prefix="/audit", tags=["audit"], dependencies=[Depends(require_any("audit:read"))]
)


@router.get("/action-logs")
def action_logs(
    ctx: Ctx,
    agent: str | None = None,
    decision: str | None = None,
    limit: int = Query(30, ge=1, le=200),
) -> dict:
    ctx.require("audit")
    stmt = select(ActionLog)
    if agent:
        stmt = stmt.where(ActionLog.agent == agent)
    if decision:
        stmt = stmt.where(ActionLog.decision == decision)
    rows = ctx.session.execute(stmt.order_by(ActionLog.created_at.desc()).limit(limit)).scalars().all()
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
                "decision_by": row.decision_by,
                "snapshot_version": row.snapshot_version,
                "prompt_version": row.prompt_version,
                "model": row.model,
                "created_at": row.created_at.isoformat(),
                "suggestion": (row.suggestion or {}).get("conclusion") if isinstance(row.suggestion, dict) else None,
            }
            for row in rows
        ],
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
            "decision_by": row.decision_by,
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
    tools = ctx.session.execute(select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)).scalars().all()
    log = ctx.session.execute(
        select(ActionLog).where(ActionLog.run_id == run_id).order_by(ActionLog.created_at.desc())
    ).scalars().first()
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
    tokens = ctx.session.execute(select(func.coalesce(func.sum(AgentRun.tokens_in + AgentRun.tokens_out), 0))).scalar_one()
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
