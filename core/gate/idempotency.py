"""幂等：键 = sha256(agent|action|business_key|snapshot_version)，命中即返回首次结果。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from core.db.models import IdempotencyKey

DEFAULT_TTL_HOURS = 72

# 首次请求还在处理中时，同键重试要等多久才算「这条记录可能已经死了」。
# 太短会把正常的慢请求当成僵死记录放过去重放（重复下单）；
# 太长会让进程崩溃后的重试白等一圈。
IN_PROGRESS_GRACE_SECONDS = 120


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


def in_progress_hold(record: IdempotencyKey, now: datetime) -> int:
    """返回同键重试还需要等待的秒数；0 表示可以当成新请求处理。

    只有状态是 in_progress 且还没超过宽限期时才需要等：
    - status=succeeded → 上层应直接重放首次结果（返回 0，交给调用方判断）；
    - status=failed → 首次请求失败了，重试是有意义的（返回 0）；
    - in_progress 且超时 → 多半是进程崩了留下的僵死记录（返回 0）。

    SQLite 读出来的时间常常没带时区，直接和 UTC 相减会抛 TypeError，这里统一补齐。
    """
    if record.status != "in_progress":
        return 0
    created = record.created_at if record.created_at.tzinfo else record.created_at.replace(tzinfo=UTC)
    remaining = IN_PROGRESS_GRACE_SECONDS - (now - created).total_seconds()
    return max(0, int(remaining))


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
