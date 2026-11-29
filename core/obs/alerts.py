"""告警：产生、去重、确认、关闭。

两条硬规则，都是被生产事故打出来的：
1. **必须去重**。一次故障会触发几十条同样的告警，刷屏等于没有告警。
2. **必须 ack 才能 close**。不允许"我看到了所以我关了"——要留下处理人和处理说明。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import AlertEvent
from core.ids import ulid

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}

CATALOG: dict[str, dict[str, str]] = {
    "RUN_FAILED": {"severity": "critical", "title": "Agent 运行失败"},
    "RUN_SLOW": {"severity": "warning", "title": "Agent 运行超时阈值"},
    "RUN_DEGRADED": {"severity": "info", "title": "Agent 降级运行（无 LLM）"},
    "TOOL_FAILED": {"severity": "warning", "title": "工具调用失败"},
    "TOOL_SLOW": {"severity": "warning", "title": "工具调用超时阈值"},
    "INVARIANT_BROKEN": {"severity": "critical", "title": "库存不变量被破坏"},
    "APPROVAL_OVERDUE": {"severity": "critical", "title": "审批超期未处理"},
    "LLM_UNAVAILABLE": {"severity": "critical", "title": "LLM 不可用"},
    "RATE_LIMITED": {"severity": "warning", "title": "触发限流"},
    "REVISION_APPLIED": {"severity": "info", "title": "人工修订已生效"},
}

DEDUP_WINDOW_MINUTES = 5


def _next_no(session: Session) -> str:
    seq = session.execute(select(func.count(AlertEvent.id))).scalar_one() + 1
    return f"ALERT-{seq:06d}"


def raise_alert(
    session: Session,
    *,
    code: str,
    detail: str = "",
    ref_type: str | None = None,
    ref_id: str | None = None,
    severity: str | None = None,
    title: str | None = None,
    at: datetime | None = None,
    dedup_key: str | None = None,
) -> AlertEvent | None:
    """产生告警；同 dedup_key 在窗口内已存在则返回 None（表示被抑制）。"""
    meta = CATALOG.get(code, {"severity": "warning", "title": code})
    moment = at or datetime.now(UTC)
    key = dedup_key or f"{code}:{ref_type or ''}:{ref_id or ''}"
    since = moment - timedelta(minutes=DEDUP_WINDOW_MINUTES)
    existing = session.execute(
        select(AlertEvent).where(
            AlertEvent.dedup_key == key,
            AlertEvent.created_at >= since,
            AlertEvent.status != "closed",
        )
    ).scalars().first()
    if existing is not None:
        return None

    alert = AlertEvent(
        id=ulid(),
        alert_no=_next_no(session),
        code=code,
        severity=severity or meta["severity"],
        title=(title or meta["title"])[:200],
        detail=detail,
        ref_type=ref_type,
        ref_id=ref_id,
        status="open",
        dedup_key=key,
        created_at=moment,
    )
    session.add(alert)
    session.flush()
    return alert


def list_alerts(
    session: Session,
    *,
    status: str | None = None,
    severity: str | None = None,
    code: str | None = None,
    limit: int = 50,
) -> list[AlertEvent]:
    stmt = select(AlertEvent)
    if status:
        stmt = stmt.where(AlertEvent.status == status)
    if severity:
        stmt = stmt.where(AlertEvent.severity == severity)
    if code:
        stmt = stmt.where(AlertEvent.code == code)
    return list(session.execute(stmt.order_by(AlertEvent.created_at.desc(), AlertEvent.id.desc()).limit(limit)).scalars().all())


def ack_alert(session: Session, alert_no: str, *, actor: str, note: str) -> AlertEvent:
    from core.errors import ApiError, not_found

    alert = session.execute(select(AlertEvent).where(AlertEvent.alert_no == alert_no)).scalar_one_or_none()
    if alert is None:
        raise not_found("告警", alert_no)
    if alert.status == "closed":
        raise ApiError(409, "WH-409-STATE_CONFLICT", "告警已关闭，不能重复确认", {"alert_no": alert_no})
    if len(note.strip()) < 5:
        raise ApiError(400, "WH-400-INVALID_ARGUMENT", "确认说明至少 5 个字", {"field": "note"})
    alert.status = "ack"
    alert.acked_by = actor
    alert.acked_at = datetime.now(UTC)
    alert.ack_note = note.strip()
    session.flush()
    return alert


def close_alert(session: Session, alert_no: str, *, actor: str, note: str | None = None) -> AlertEvent:
    from core.errors import ApiError, not_found

    alert = session.execute(select(AlertEvent).where(AlertEvent.alert_no == alert_no)).scalar_one_or_none()
    if alert is None:
        raise not_found("告警", alert_no)
    if alert.status != "ack":
        raise ApiError(
            409,
            "WH-409-STATE_CONFLICT",
            "告警必须先确认（ack）才能关闭",
            {"alert_no": alert_no, "status": alert.status},
        )
    alert.status = "closed"
    alert.closed_at = datetime.now(UTC)
    if note:
        alert.ack_note = f"{alert.ack_note or ''}\n[关闭] {note}".strip()
    session.flush()
    return alert


def to_dict(alert: AlertEvent) -> dict[str, Any]:
    return {
        "alert_no": alert.alert_no,
        "code": alert.code,
        "severity": alert.severity,
        "title": alert.title,
        "detail": alert.detail,
        "ref_type": alert.ref_type,
        "ref_id": alert.ref_id,
        "status": alert.status,
        "acked_by": alert.acked_by,
        "acked_at": alert.acked_at.isoformat() if alert.acked_at else None,
        "ack_note": alert.ack_note,
        "closed_at": alert.closed_at.isoformat() if alert.closed_at else None,
        "created_at": alert.created_at.isoformat(),
    }


def scan_overdue_approvals(session: Session, *, now: datetime | None = None) -> int:
    """审批超期巡检：由 /observability/alerts/scan 触发，也可挂定时任务。"""
    from core.db.models import OPEN_APPROVAL_STATUSES, Approval

    moment = now or datetime.now(UTC)
    rows = session.execute(
        select(Approval).where(Approval.status.in_(OPEN_APPROVAL_STATUSES), Approval.expires_at < moment)
    ).scalars().all()
    created = 0
    for row in rows:
        alert = raise_alert(
            session,
            code="APPROVAL_OVERDUE",
            detail=f"审批单 {row.approval_no}（{row.biz_type} {row.biz_id}）已于 {row.expires_at.isoformat()} 过期",
            ref_type="approval",
            ref_id=row.approval_no,
            at=moment,
        )
        if alert is not None:
            created += 1
    return created
