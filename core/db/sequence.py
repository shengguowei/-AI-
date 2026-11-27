"""业务单号分配：ACT-0001 / LOG-000123 / DISC-20261029-0001 / APR-20261029-0001。

不用 `count(*) + 1`，原因有两个，都是真实会出事的那种：

1. **删过数据就重号。** 曾经为了演示清掉几条中间记录，下一次分配算出的号已经在库里，
   撞 `action_no` 唯一键，接口直接 500 —— 而且只在"删过数据"的库上复现，最难查。
2. **并发必撞。** 两个请求同时读到同一个 count，都算出 N+1，谁先提交谁赢，
   另一个收到 IntegrityError。压测或两个人同时点按钮就会遇到。

这里用一张 `sequence_counter` 表，让数据库在行锁内完成「读-改-写」。
删除业务数据不会让号回退，重置数据库时把计数表一起清空
（`mock.world.loader.WIPE_ORDER` 里有它），所以演示环境仍然从 0001 开始。

实现用一条 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`：

- `ON CONFLICT DO UPDATE` 把"行不存在就插入 / 存在就加一"合成一个语句，
  不再需要"先 UPDATE，影响 0 行再 INSERT，撞唯一键再退回来 UPDATE"这三段式；
- `RETURNING` 直接拿回新值，省掉回读的第二次往返，也不会读到自己没写到的旧值；
- 最重要的是**不再靠捕获 IntegrityError 走正常路径**。PostgreSQL 里一条语句报错会把
  整个事务置为 aborted，靠 SAVEPOINT 救回来是对的，但那意味着每个新序列名的
  首次分配都在 PG 日志里留一条 `ERROR: duplicate key value`。日志里天天有 ERROR，
  真出事时那条就被埋掉了。

为什么不用 PG 原生 `CREATE SEQUENCE`：序列名是业务动态拼的（`action.manual`、
`disc.20261029`…），要按名建序列就得在运行期做 DDL，既需要建表权限，也会因为
拼接串不同而无限增长。收益（少一次行锁）不抵这个代价。

格式与语义分开：`next_value()` 只负责号，`format_code()` 负责拼前缀与补零。
"""

from __future__ import annotations

import functools

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.db.models import SequenceCounter


@functools.lru_cache(maxsize=8)
def _sqlite_supports_returning(url: str) -> bool:
    """SQLite 3.35 才有 RETURNING；更低版本退回三段式。按 URL 缓存，只查一次。"""
    from sqlalchemy import create_engine

    engine = create_engine(url, future=True)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("select sqlite_version()")).scalar_one()
    except Exception:  # 查不到就按不支持处理，宁走保守路径
        return False
    finally:
        engine.dispose()
    parts = tuple(int(p) for p in str(version).split(".")[:3] if p.isdigit())
    return parts >= (3, 35, 0)


def _upsert_value(session: Session, name: str) -> int | None:
    """一条语句完成「有则加一、无则插入 1」，返回新值。方言不支持时返回 None。"""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    elif dialect == "sqlite":
        url = str(session.get_bind().url)
        if not _sqlite_supports_returning(url):
            return None
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:  # 目前只支持这两种，其它方言退回保守路径
        return None

    stmt = (
        dialect_insert(SequenceCounter)
        .values(name=name, value=1)
        .on_conflict_do_update(
            index_elements=[SequenceCounter.name],
            # 引用表名而不是 excluded.value：excluded 是"本次想插入的值"（恒为 1）
            set_={"value": SequenceCounter.value + 1},
        )
        .returning(SequenceCounter.value)
    )
    return int(session.execute(stmt).scalar_one())


def _legacy_value(session: Session, name: str) -> int:
    """旧路径：UPDATE → 回读，影响 0 行时插入。只在方言不支持 UPSERT 时使用。"""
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
        # 说明另一个连接刚刚插入了这一行（或插入后又回滚了，此时这条 UPDATE 影响 0 行）
        session.execute(
            update(SequenceCounter)
            .where(SequenceCounter.name == name)
            .values(value=SequenceCounter.value + 1)
        )
        value = session.execute(
            select(SequenceCounter.value).where(SequenceCounter.name == name)
        ).scalar_one_or_none()
        if value is None:
            # 极端情况：对方插入后回滚，本连接也没写成。再试一次插入，失败就该抛出去。
            with session.begin_nested():
                session.add(SequenceCounter(name=name, value=1))
            return 1
        return int(value)


def next_value(session: Session, name: str) -> int:
    """取该序列的下一个值（从 1 开始）。

    并发安全由数据库保证：`ON CONFLICT DO UPDATE` 在唯一索引上取行锁，
    第二个写者排队等第一个提交，然后基于**已提交的值**加一，不会两个人都拿到同一个号。
    """
    value = _upsert_value(session, name)
    return value if value is not None else _legacy_value(session, name)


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
