"""迁移台账的版本号长度护栏。

真实故障（2026-11-29，GitHub Actions 的 PostgreSQL 作业）：
`COLUMN_PATCHES` 里新增一条 `2026.11.28-store-credential-source`，34 字符，
而 `schema_migration.version` 是 `VARCHAR(32)`。SQLite 不校验 VARCHAR 长度，
所以本地、以及 SQLite 作业全绿；换到 PostgreSQL 就 `StringDataRightTruncation`，
报错位置在「往台账写一行」，看上去像迁移器有 bug，实际只是列太窄。

这件事有两个层面，分开测：
1. **列宽够不够**：所有版本号都要装得下，并且留出余量给后来者；
2. **放宽列宽必须早于写台账**：补列本身要写台账，如果先补列后放宽，
   失败会发生在迁移中途——一半列补了、一行记录没有，比"完全没跑"更难排查。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.db import migrate
from core.db.models import Base, SchemaMigration


def _version_width() -> int:
    col = SchemaMigration.__table__.c.version
    return int(col.type.length or 0)


def test_台账列宽能装下所有历史版本号():
    width = _version_width()
    too_long = [v for v, _, _ in migrate.COLUMN_PATCHES if len(v) > width]
    assert too_long == [], f"版本号超过 VARCHAR({width})，PostgreSQL 上写台账会直接失败：{too_long}"


def test_台账列宽留有余量():
    """最长的现有版本号占多少，决定下限；余量太小等于把下一个名字也写死。"""
    width = _version_width()
    longest = max(len(v) for v, _, _ in migrate.COLUMN_PATCHES)
    assert width >= longest + 8, f"最长版本号 {longest} 字符，列宽 {width} 余量不足 8"


def test_放宽列宽在写台账之前执行(monkeypatch):
    """用事件序列断言顺序，而不是断言实现细节。

    放宽列宽是唯一能挽救"台账太窄"的动作，它必须发生在第一次 `_record` 之前；
    这里把两个函数替换成记录器，看谁先被调用。
    """
    events: list[str] = []

    def fake_widen(engine, session):  # noqa: ARG001 - 签名对齐
        events.append("widen")
        return ["schema_migration.version→VARCHAR(64)"]

    def fake_record(session, version, description, applied):  # noqa: ARG001
        events.append(f"record:{version}")

    monkeypatch.setattr(migrate, "_widen_columns", fake_widen)
    monkeypatch.setattr(migrate, "_record", fake_record)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        migrate.apply_migrations(engine, session)

    assert events, "迁移没有产生任何事件，测试前提不成立"
    assert events[0] == "widen", f"第一次写台账发生在放宽列宽之前：{events[:3]}"
    assert all(e.startswith(("widen", "record")) for e in events)


@pytest.mark.parametrize("version", [v for v, _, _ in migrate.COLUMN_PATCHES])
def test_版本号在PG上可写入(version: str):
    """直接按 PostgreSQL 的判定标准检查：超过声明宽度就是非法值。"""
    assert len(version) <= _version_width(), f"{version} 长度 {len(version)} 超过列宽 {_version_width()}"
