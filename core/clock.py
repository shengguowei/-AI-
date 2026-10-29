"""时钟。禁止业务代码直接 datetime.now()：一切时间走这里，时间旅行才有意义。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import MockClock


class Clock(Protocol):
    def now(self) -> datetime: ...

    def today(self) -> date: ...


class FrozenClock:
    """测试与 CLI 用：不读数据库的固定时钟。"""

    def __init__(self, now: datetime) -> None:
        self._now = now if now.tzinfo else now.replace(tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def today(self) -> date:
        return self._now.date()

    def advance(self, days: int) -> datetime:
        self._now = self._now + timedelta(days=days)
        return self._now


class DbClock:
    """读 mock_clock 单行；没有则用默认起点。"""

    DEFAULT = datetime(2026, 10, 4, 8, 0, tzinfo=UTC)

    def __init__(self, session: Session, default: datetime | None = None) -> None:
        self.session = session
        self.default = default or self.DEFAULT

    def _row(self) -> MockClock | None:
        return self.session.execute(select(MockClock).where(MockClock.id == "singleton")).scalar_one_or_none()

    def now(self) -> datetime:
        row = self._row()
        if row is None:
            return self.default
        value = row.now_utc
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    def today(self) -> date:
        return self.now().date()

    def set(self, target: datetime) -> None:
        row = self._row()
        if row is None:
            row = MockClock(id="singleton", now_utc=target, frozen=False, updated_at=datetime.now(UTC))
            self.session.add(row)
        else:
            row.now_utc = target
            row.updated_at = datetime.now(UTC)
        self.session.flush()
