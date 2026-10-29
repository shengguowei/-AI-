"""审批：待办、明细、决定。"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.db.models import ActionLog, ActionRequest, Approval
from core.errors import not_found
from core.tools.action import ActionService

router = APIRouter(prefix="/approvals", tags=["approvals"])


class DecideRequest(BaseModel):
    decision: str
    reason: str = ""
    amount_approved: dict | None = None


@router.get("")
def list_approvals(ctx: Ctx, status: str | None = "pending", biz_type: str | None = None) -> dict:
    ctx.require("read")
    stmt = select(Approval)
    if status and status != "all":
        stmt = stmt.where(Approval.status == status)
    if biz_type:
        stmt = stmt.where(Approval.biz_type == biz_type)
    rows = ctx.session.execute(stmt.order_by(Approval.requested_at.desc())).scalars().all()
    items = []
    for row in rows:
        action = ctx.session.get(ActionRequest, row.biz_id)
        items.append(
            {
                "approval_id": row.id,
                "approval_no": row.approval_no,
                "biz_type": row.biz_type,
                "biz_id": row.biz_id,
                "status": row.status,
                "requested_by": row.requested_by,
                "requested_at": row.requested_at.isoformat(),
                "expires_at": row.expires_at.isoformat(),
                "amount": {"amount": f"{row.amount:.4f}", "currency": row.currency} if row.amount is not None else None,
                "snapshot_version": row.snapshot_version,
                "action": {
                    "action_id": action.id,
                    "action_no": action.action_no,
                    "status": action.status,
                    "payload": action.payload,
                    "risk_level": action.risk_level,
                }
                if action
                else None,
            }
        )
    return respond(ctx, {"items": items, "total": len(items)})


@router.get("/{approval_id}")
def get_approval(ctx: Ctx, approval_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.get(Approval, approval_id)
    if row is None:
        raise not_found("审批单", approval_id)
    action = ctx.session.get(ActionRequest, row.biz_id)
    log = ctx.session.execute(
        select(ActionLog).where(ActionLog.approval_id == approval_id).order_by(ActionLog.created_at.desc())
    ).scalars().first()
    return respond(
        ctx,
        {
            "approval_id": row.id,
            "approval_no": row.approval_no,
            "biz_type": row.biz_type,
            "biz_id": row.biz_id,
            "status": row.status,
            "requested_by": row.requested_by,
            "requested_at": row.requested_at.isoformat(),
            "decided_by": row.decided_by,
            "decided_at": row.decided_at.isoformat() if row.decided_at else None,
            "reject_reason": row.reject_reason,
            "expires_at": row.expires_at.isoformat(),
            "amount": {"amount": f"{row.amount:.4f}", "currency": row.currency} if row.amount is not None else None,
            "snapshot_version": row.snapshot_version,
            "action": {"action_id": action.id, "action_no": action.action_no, "status": action.status, "payload": action.payload, "idempotency_key": action.idempotency_key} if action else None,
            "evidence": (log.evidence if log else None),
            "suggestion": (log.suggestion if log else None),
        },
    )


@router.post("/{approval_id}/decide")
def decide(ctx: Ctx, approval_id: str, payload: DecideRequest) -> dict:
    ctx.require("decide")
    service = ActionService(ctx.session, ctx.clock)
    result = service.decide(approval_id, payload.decision, actor=ctx.actor, reason=payload.reason)
    return respond(ctx, result)
