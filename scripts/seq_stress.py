"""并发验证：多连接同时取号，检查是否出现重复/丢号。

用法：
    WH_TEST_DATABASE_URL=... python scripts/seq_stress.py --name ut --workers 8 --per 200
不给环境变量就跑当前 DATABASE_URL（默认 SQLite）。
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import delete, select  # noqa: E402

from core.db.models import SequenceCounter  # noqa: E402
from core.db.sequence import next_value  # noqa: E402
from core.db.session import get_session  # noqa: E402


def _worker(args: tuple[str, int]) -> list[int]:
    name, times = args
    got: list[int] = []
    for _ in range(times):
        with get_session() as session:
            got.append(next_value(session, name))
            session.commit()
    return got


def _cold_rounds(name: str, workers: int, rounds: int) -> tuple[int, list[int]]:
    """每轮先删掉计数器行，再让 workers 个连接同时抢"第一次分配"。

    这才是真正的竞争窗口：行已存在时 UPDATE 自增由行锁天然串行，
    只有"行不存在 → 一起 INSERT"这一瞬间会撞唯一键。
    """
    bad: list[int] = []
    for round_no in range(rounds):
        with get_session() as session:
            session.execute(delete(SequenceCounter).where(SequenceCounter.name == name))
            session.commit()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            got = [v for chunk in pool.map(_worker, [(name, 1)] * workers) for v in chunk]
        values = sorted(got)
        if values != list(range(1, workers + 1)):
            bad.append(round_no)
            print(f"  第 {round_no} 轮异常：{values}")
    return rounds, bad


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="stress")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--per", type=int, default=200)
    parser.add_argument("--keep", action="store_true", help="不预清理计数器行")
    parser.add_argument("--cold-rounds", type=int, default=0, help="冷启动竞争轮数（每轮先删行再并发抢首号）")
    args = parser.parse_args()

    if args.cold_rounds:
        rounds, bad = _cold_rounds(args.name, args.workers, args.cold_rounds)
        print(f"冷启动竞争 {rounds} 轮 × {args.workers} 个连接")
        print("结论：" + ("通过" if not bad else f"失败（{len(bad)} 轮出现重复）"))
        return 0 if not bad else 1

    if not args.keep:
        with get_session() as session:
            session.execute(delete(SequenceCounter).where(SequenceCounter.name == args.name))
            session.commit()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        chunks = list(pool.map(_worker, [(args.name, args.per)] * args.workers))

    values = [v for chunk in chunks for v in chunk]
    expect = args.workers * args.per
    uniq = set(values)
    with get_session() as session:
        final = session.execute(
            select(SequenceCounter.value).where(SequenceCounter.name == args.name)
        ).scalar_one_or_none()

    print(f"取号 {len(values)} 次，期望 {expect} 次")
    print(f"唯一值 {len(uniq)} 个，重复 {len(values) - len(uniq)} 个")
    print(f"最小值 {min(values)}，最大值 {max(values)}，计数器终值 {final}")
    if len(uniq) != len(values):
        dup = sorted({v for v in values if values.count(v) > 1})
        print(f"重复值样本：{dup[:10]}")
    ok = len(uniq) == len(values) and final == max(values)
    print("结论：" + ("通过" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
