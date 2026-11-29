"""动作：草稿、执行、回执。执行必须带 Idempotency-Key。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.db.models import ActionRequest, Approval
from core.errors import invalid_argument, not_found
from core.tools.action import ActionService

router = APIRouter(prefix="/actions", tags=["actions"])


class CreateActionRequest(BaseModel):
    action_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    agent: str = "manual"
    risk_level: str = "medium"
    amount: float | None = None
    currency: str = "USD"
    requires_approval: bool = True


@router.post("")
def create_action(ctx: Ctx, payload: CreateActionRequest) -> dict:
    ctx.require("draft")
    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type=payload.action_type,
        payload=payload.payload,
        agent=payload.agent,
        snapshot_version=None,
        risk_level=payload.risk_level,
        requires_approval=payload.requires_approval,
        amount=payload.amount,
        currency=payload.currency,
        business_key=str(payload.payload.get("sku") or payload.payload.get("case_id") or ""),
        actor=ctx.actor,
    )
    return respond(ctx, result)


@router.get("")
def list_actions(
    ctx: Ctx,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500, description="单页条数"),
    offset: int = Query(0, ge=0, description="跳过条数"),
) -> dict:
    ctx.require("read")
    stmt = select(ActionRequest)
    if status:
        stmt = stmt.where(ActionRequest.status == status)
    # 原来写死 limit(50)：第 51 条以后永远翻不到。分页参数化之后才能真翻页。
    total = ctx.session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        ctx.session.execute(
            stmt.order_by(ActionRequest.created_at.desc(), ActionRequest.id.desc()).limit(limit).offset(offset)
        )
        .scalars()
        .all()
    )
    return respond(
        ctx,
        [
            {
                "action_id": row.id,
                "action_no": row.action_no,
                "action_type": row.action_type,
                "agent": row.agent,
                "status": row.status,
                "risk_level": row.risk_level,
                "payload": row.payload,
                "approval_id": row.approval_id,
                "snapshot_version": row.snapshot_version,
                "created_at": row.created_at.isoformat(),
                "executed_at": row.executed_at.isoformat() if row.executed_at else None,
            }
            for row in rows
        ],
        extra={"total": total, "limit": limit, "offset": offset, "has_more": offset + len(rows) < total},
    )


@router.get("/{action_id}")
def get_action(ctx: Ctx, action_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.get(ActionRequest, action_id)
    if row is None:
        raise not_found("动作", action_id)
    approval = ctx.session.get(Approval, row.approval_id) if row.approval_id else None
    return respond(
        ctx,
        {
            "action_id": row.id,
            "action_no": row.action_no,
            "action_type": row.action_type,
            "agent": row.agent,
            "run_id": row.run_id,
            "status": row.status,
            "risk_level": row.risk_level,
            "requires_approval": row.requires_approval,
            "payload": row.payload,
            "snapshot_version": row.snapshot_version,
            "idempotency_key": row.idempotency_key,
            "approval": {"approval_id": approval.id, "status": approval.status, "expires_at": approval.expires_at.isoformat()} if approval else None,
            "receipt": row.receipt,
            "created_at": row.created_at.isoformat(),
        },
    )


@router.post("/{action_id}/execute")
def execute(ctx: Ctx, action_id: str, idempotency_key: str | None = Header(None, alias="Idempotency-Key")) -> dict:
    ctx.require("execute")
    if not idempotency_key:
        raise invalid_argument("执行类接口必须携带 Idempotency-Key")
    service = ActionService(ctx.session, ctx.clock)
    receipt = service.execute(action_id, idempotency_key=idempotency_key, actor=ctx.actor, role=ctx.role)
    return respond(ctx, receipt)


@router.get("/{action_id}/receipt")
def receipt(ctx: Ctx, action_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.get(ActionRequest, action_id)
    if row is None:
        raise not_found("动作", action_id)
    return respond(
        ctx,
        {
            "action_id": row.id,
            "action_no": row.action_no,
            "status": row.status,
            "receipt": row.receipt,
            "executed_at": row.executed_at.isoformat() if row.executed_at else None,
        },
    )
