"""业务单号分配：ACT-0001 / LOG-000123 / DISC-20261029-0001 / APR-20261029-0001。

不用 `count(*) + 1`，原因有两个，都是真实会出事的那种：

1. **删过数据就重号。** 曾经为了演示清掉几条中间记录，下一次分配算出的号已经在库里，
   撞 `action_no` 唯一键，接口直接 500 —— 而且只在"删过数据"的库上复现，最难查。
2. **并发必撞。** 两个请求同时读到同一个 count，都算出 N+1，谁先提交谁赢，
   另一个收到 IntegrityError。压测或两个人同时点按钮就会遇到。

这里用一张 `sequence_counter` 表：`UPDATE ... SET value = value + 1` 由数据库
在行锁内完成「读-改-写」，再回读当前值。删除业务数据不会让号回退，
重置数据库时把计数表一起清空（`mock.world.loader.WIPE_ORDER` 里有它），
所以演示环境仍然从 0001 开始。

格式与语义分开：`next_value()` 只负责号，`format_code()` 负责拼前缀与补零。
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.db.models import SequenceCounter


def next_value(session: Session, name: str) -> int:
    """取该序列的下一个值（从 1 开始）。

    首次分配时插入计数器行；如果另一个请求抢先插入了同一行，唯一键会冲突，
    此时退化成一次自增即可——冲突本身说明行已经存在。
    """
    result = session.execute(
        update(SequenceCounter)
        .where(SequenceCounter.name == name)
        .values(value=SequenceCounter.value + 1)
    )
    if result.rowcount:
        return int(
            session.execute(
                select(SequenceCounter.value).where(SequenceCounter.name == name)
            ).scalar_one()
        )

    try:
        with session.begin_nested():
            session.add(SequenceCounter(name=name, value=1))
        return 1
    except IntegrityError:
        session.execute(
            update(SequenceCounter)
            .where(SequenceCounter.name == name)
            .values(value=SequenceCounter.value + 1)
        )
        return int(
            session.execute(
                select(SequenceCounter.value).where(SequenceCounter.name == name)
            ).scalar_one()
        )


def format_code(prefix: str, value: int, width: int = 4, middle: str = "", sep: str = "-") -> str:
    """拼单号：`ACT` + `M` + 1 → `ACT-M0001`；`DISC` + `20261029` + 3 → `DISC-20261029-0003`。"""
    parts = [prefix]
    if middle:
        parts.append(middle)
    parts.append(str(value).zfill(width))
    return sep.join(parts)


def next_code(
    session: Session,
    name: str,
    *,
    prefix: str,
    width: int = 4,
    middle: str = "",
    sep: str = "-",
) -> str:
    """取下一个业务单号。`name` 是序列名，建议与单号语义一致（如 `action` / `action.manual`）。"""
    return format_code(prefix, next_value(session, name), width=width, middle=middle, sep=sep)
