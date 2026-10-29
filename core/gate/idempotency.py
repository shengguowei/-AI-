"""幂等：键 = sha256(agent|action|business_key|snapshot_version)，命中即返回首次结果。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from core.db.models import IdempotencyKey

DEFAULT_TTL_HOURS = 72


def make_key(agent: str, action: str, business_key: str, snapshot_version: str) -> str:
    raw = f"{agent}|{action}|{business_key}|{snapshot_version}".encode()
    return hashlib.sha256(raw).hexdigest()


def request_hash(payload: Any) -> str:
    import json

    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def reserve(session: Session, key: str, scope: str, payload: Any, now: datetime | None = None) -> tuple[IdempotencyKey, bool]:
    """返回 (记录, 是否已存在)。已存在且成功 → 调用方应直接返回首次结果。"""
    existing = session.get(IdempotencyKey, key)
    now = now or datetime.now(UTC)
    if existing is not None:
        return existing, True
    record = IdempotencyKey(
        key=key,
        scope=scope,
        request_hash=request_hash(payload),
        response=None,
        status="in_progress",
        created_at=now,
        expires_at=now + timedelta(hours=DEFAULT_TTL_HOURS),
    )
    session.add(record)
    session.flush()
    return record, False


def complete(session: Session, key: str, response: Any) -> None:
    record = session.get(IdempotencyKey, key)
    if record is None:
        return
    record.response = response
    record.status = "succeeded"
    session.flush()


def fail(session: Session, key: str, response: Any = None) -> None:
    record = session.get(IdempotencyKey, key)
    if record is None:
        return
    record.response = response
    record.status = "failed"
    session.flush()
