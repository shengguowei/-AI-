"""单号分配的并发正确性：多连接同时取号，不许重号、不许跳号。

为什么要单独一个文件：`test_robustness.py` 里的单号用例全是串行的，
而"并发撞号"恰恰是当初换成计数器表的**原因**。串行用例能证明格式对、
删数据不回退，但证明不了并发——那条只能靠真并发跑。

一条纪律：SQLite 的并发度必须比 PG 低。SQLite 是单写者，
4 个以上连接高频写会直接 `database is locked`（这不是缺陷，是它本来的样子，
也正是这个项目要换 PG 的原因之一）。PG 上跑到 8 个连接才有意义。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import delete, select

from core.db.models import SequenceCounter
from core.db.sequence import next_value
from core.db.session import get_session
from tests.conftest import IS_PG

# PG 才是多写者场景；SQLite 三个连接就够暴露"有没有串行化"，再多只会撞写锁。
# PG 的次数控制在 60：每次取号是一次独立事务（含 fsync），上千次会把用例拖到几分钟，
# CI 上不值得。要更狠的手工压测跑 scripts/seq_stress.py。
WORKERS = 8 if IS_PG else 2
ROUNDS = 60 if IS_PG else 40


def _take(name: str, times: int) -> list[int]:
    got: list[int] = []
    for _ in range(times):
        with get_session() as session:
            got.append(next_value(session, name))
            session.commit()
    return got


def _reset(name: str) -> None:
    with get_session() as session:
        session.execute(delete(SequenceCounter).where(SequenceCounter.name == name))
        session.commit()


@pytest.mark.usefixtures("client")
def test_concurrent_allocation_yields_unique_numbers():
    """WORKERS 个连接各取 ROUNDS 次，结果必须正好是 1..WORKERS*ROUNDS。"""
    name = "ut_concurrent"
    _reset(name)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        chunks = list(pool.map(_take, [name] * WORKERS, [ROUNDS] * WORKERS))

    values = [v for chunk in chunks for v in chunk]
    total = WORKERS * ROUNDS
    assert len(values) == total
    assert len(set(values)) == total, f"出现重号：{total - len(set(values))} 个"
    assert sorted(values) == list(range(1, total + 1)), "号必须连续，不许跳"

    with get_session() as session:
        final = session.execute(
            select(SequenceCounter.value).where(SequenceCounter.name == name)
        ).scalar_one()
    assert final == total


@pytest.mark.usefixtures("client")
def test_concurrent_first_allocation_does_not_collide():
    """冷启动竞争：计数器行不存在时多个连接同时抢第一个号。

    这是唯一真正的竞争窗口——行一旦存在，加一由行锁天然串行。
    所以专门测"每轮先删行、再同时抢"，并且要求结果恰好是 1..WORKERS 的排列。
    """
    name = "ut_cold"
    for _ in range(10):
        _reset(name)
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            got = [v for chunk in pool.map(_take, [name] * WORKERS, [1] * WORKERS) for v in chunk]
        assert sorted(got) == list(range(1, WORKERS + 1)), f"首号抢出了重复：{sorted(got)}"


@pytest.mark.usefixtures("client")
def test_fallback_path_still_works(monkeypatch):
    """SQLite < 3.35 没有 RETURNING，会退回 UPDATE→INSERT 三段式。

    这条路径平时跑不到（本机 SQLite 3.53），但一旦部署到老库上就会自动启用。
    不测它，等于把"能不能降级"留成一句承诺。
    """
    from core.db import sequence

    monkeypatch.setattr(sequence, "_upsert_value", lambda session, name: None)
    name = "ut_legacy"
    _reset(name)

    with get_session() as session:
        assert sequence.next_value(session, name) == 1
        assert sequence.next_value(session, name) == 2
        session.commit()

    # 计数器行已存在，再走一次也是加一
    with get_session() as session:
        assert sequence.next_value(session, name) == 3
        session.commit()
