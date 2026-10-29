"""审批闸门：状态机 + 过期 + 驳回原因必填。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Approval
from core.errors import invalid_argument, not_found, stale_snapshot
from core.ids import ulid

DEFAULT_TTL_HOURS = 24


def create_approval(
    session: Session,
    *,
    approval_no: str,
    biz_type: str,
    biz_id: str,
    requested_by: str,
    snapshot_version: str,
    amount=None,
    currency: str | None = None,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> Approval:
    now = now or datetime.now(UTC)
    approval = Approval(
        id=ulid(),
        approval_no=approval_no,
        biz_type=biz_type,
        biz_id=biz_id,
        status="pending",
        requested_by=requested_by,
        requested_at=now,
        amount=amount,
        currency=currency,
        expires_at=now + timedelta(hours=ttl_hours),
        snapshot_version=snapshot_version,
        created_at=now,
    )
    session.add(approval)
    session.flush()
    return approval


def get_approval(session: Session, approval_id: str) -> Approval:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise not_found("审批单", approval_id)
    return approval


def decide(
    session: Session,
    approval_id: str,
    decision: str,
    *,
    actor: str,
    reason: str = "",
    now: datetime | None = None,
) -> Approval:
    approval = get_approval(session, approval_id)
    now = now or datetime.now(UTC)
    if approval.status != "pending":
        raise invalid_argument(f"审批单状态为 {approval.status}，不可重复决定", approval_status=approval.status)
    expires_at = approval.expires_at if approval.expires_at.tzinfo else approval.expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        approval.status = "expired"
        session.flush()
        raise stale_snapshot("审批已过期（默认 24h），需重新计算并重新发起")
    if decision == "approve":
        approval.status = "approved"
    elif decision == "reject":
        if len(reason.strip()) < 5:
            raise invalid_argument("驳回原因必填且不少于 5 个字")
        approval.status = "rejected"
        approval.reject_reason = reason
    else:
        raise invalid_argument("decision 只能是 approve 或 reject")
    approval.decided_by = actor
    approval.decided_at = now
    session.flush()
    return approval


def pending_count(session: Session) -> int:
    rows = session.execute(select(Approval).where(Approval.status == "pending")).scalars().all()
    return len(rows)
