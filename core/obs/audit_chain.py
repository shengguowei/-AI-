"""审计日志的防篡改链。

**为什么需要它。** `action_log` 已经挂了 `before_update` / `before_delete` 钩子，
ORM 层任何修改都会抛 `append-only`——**但那只拦得住"通过代码改"**。任何能连上数据库的人
一句 `UPDATE action_log SET decision='approved'` 就改完了，系统自己发现不了：
下次打开审计页看到的仍然是"合规"的记录。

这正是两者的分工：
- ORM 约束 → 防应用层写错、防同事误操作；
- 哈希链   → 防"绕过应用直接改库"，因为改完之后**证明不了没改过**。

做法是最朴素的哈希链，和区块链同一个原理但不需要任何分布式共识：

    entry_hash = sha256(prev_hash + 本行内容规范化 JSON)

于是篡改有三种形态，全都留痕：

- 改某一行 → 这一行的 entry_hash 对不上（**tampered**）；
- 删某一行 → 下一行的 prev_hash 接不上（**broken**）；
- 插一行 → 要么撞到已有 prev_hash 造成分叉（**fork**），要么被当成断链。

**它防不住什么，要说清楚。** 防不住有数据库写权限的人整条重算（他有代码就能
重生整条链）。要防那个得靠外部锚定——定期把链头哈希发到 WORM 存储或第三方时间戳，
本项目没做。所以这里的定位是：**让"悄悄改一行"从零成本变成"必须重算整条链"**，
而不是宣称"绝对不可篡改"。

**为什么用 `before_flush` 事件而不是在写入口调用。** 写审计有两条路径
（`apps/api/audit.py` 的人工动作、`core/tools/action.py` 的 Agent 动作），
以后还会有第三条。在入口逐个加一行，早晚漏一个；漏的那个恰好就是"没人看着的地方"。
挂在 flush 上，任何新增的写入路径都自动被封存。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import ActionLog

# 链的起点。用 64 个 0 而不是空串，是为了让第一行的 prev_hash 也占满一列，
# 一眼能看出"这是链头"而不是"这一行忘了填"。
GENESIS = "0" * 64

# 参与哈希的字段。选的是**事实性内容**：谁、什么时候、对什么、做了什么决定、
# 依据是什么。不含主键 `id`：链序已经由它决定（见 `chain_order()`），把随机的
# 尾段一起哈希进去，只会让"把一批同内容的历史行重新挂链"这种正当操作做不成。
CHAIN_FIELDS: tuple[str, ...] = (
    "log_no",
    "run_id",
    "agent",
    "action_id",
    "approval_id",
    "decision",
    "decision_by",
    "decision_at",
    "evidence",
    "suggestion",
    "snapshot_version",
    "prompt_version",
    "model",
    "tool_trace",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "receipt",
    "trace_id",
    "created_at",
)


def _dt(value: datetime | None) -> str | None:
    """统一成 naive UTC 的 isoformat。

    **必须去掉时区**：写库时对象上是 `aware`，从 SQLite 读回来是 `naive`，
    直接把两者的 isoformat 拼进哈希，会得到两个不同的字符串——于是每次校验
    都报"全表被篡改"，而实际上一个字节都没动。这是哈希链最经典的坑。
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return repr(value)
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def payload_of(log: ActionLog) -> dict[str, Any]:
    """把一行日志摊成待哈希的字典。**顺序与内容都要稳定**，否则校验必然失败。

    数值列必须显式归一化：`before_flush` 钩子跑在 SQLAlchemy 应用列默认值**之前**，
    所以写入那一刻 `tokens_in` 还是 `None`，而读回来是 `0`；`cost_usd` 同理
    （`None` vs `Decimal("0")`）。不归一化的话，**每一行**都会在下次校验时报"被篡改"，
    而实际上一个字节都没动——这种"全员误报"比漏报更能让人放弃用这个功能。
    """
    result: dict[str, Any] = {}
    for field in CHAIN_FIELDS:
        value = getattr(log, field, None)
        if isinstance(value, datetime):
            result[field] = _dt(value)
        elif field in ("tokens_in", "tokens_out"):
            result[field] = int(value or 0)
        elif field == "cost_usd":
            # Decimal 的 str() 在不同精度下会变（1.0 vs 1.000000），
            # 用定点 6 位统一，与列定义 Numeric(12, 6) 对齐
            result[field] = f"{value or 0:.6f}"
        else:
            result[field] = _jsonable(value)
    return result


def canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute(prev_hash: str, log: ActionLog) -> str:
    body = canonical(payload_of(log))
    return hashlib.sha256(f"{prev_hash}|{body}".encode()).hexdigest()


def chain_order() -> tuple:
    """链的排序键：**按写入顺序，不按业务时间，也不按业务单号**。

    两个都试过，都被现实打回来了：

    1. `created_at` 不能用。本系统有业务时钟，可以时间旅行到过去演示"上个月的场景"。
       于是 `created_at` 是**业务时间**，和"谁先写进来"没有关系——一条补录的历史单，
       业务时间在上个月，实际是刚才写进去的。按它排链会得到"后写的排在前面"，
       每次校验都报断链。
    2. `log_no` 也不够。它看起来是序列号（`ALOG-000001`）严格递增，但那是**在单号
       格式不变的前提下**。历史行的前缀从 `LOG-` 改成 `ALOG-` 之后，字典序里
       `ALOG-000007` 排在 `LOG-000001` 前面——链序整体错位，校验报两处断链，
       而数据其实一条没错。单号是给人看的业务标识，随时可能被改格式；
       拿它当物理顺序用，是把展示层的决定泄进了存储层。

    所以用主键 `id`：它是 ULID（10 位毫秒时间 + 3 位同毫秒序号 + 随机尾），
    由 `core/ids.ulid()` 生成，**同进程严格单调递增**，语义就是插入顺序，
    且是主键天然唯一有序。单号怎么改都影响不到它，十万条也不会撞上宽度限制。
    """
    return (ActionLog.id,)


def head_hash(session: Session) -> str:
    """当前链头。取最后写入那一行的 entry_hash。"""
    with session.no_autoflush:
        value = session.execute(
            select(ActionLog.entry_hash)
            .where(ActionLog.entry_hash.is_not(None))
            .order_by(ActionLog.id.desc())
            .limit(1)
        ).scalar()
    return value or GENESIS


def _stamp_new(session: Session, _flush_context, _instances) -> None:
    """在 flush 之前给所有新日志盖章。一次 flush 里有多行时按顺序串起来。"""
    pending = [
        obj for obj in session.new if isinstance(obj, ActionLog) and not getattr(obj, "entry_hash", None)
    ]
    if not pending:
        return
    # `session.new` 是无序集合，必须先定序，否则同一批的两行会互相引用成环。
    # 这里必须与 chain_order() 用同一个键，否则"盖章的顺序"和"校验的顺序"会不一致。
    pending.sort(key=lambda row: row.id or "")
    prev = head_hash(session)
    for log in pending:
        log.prev_hash = prev
        log.entry_hash = compute(prev, log)
        prev = log.entry_hash


_INSTALLED = False


def install() -> None:
    """挂上 flush 钩子。幂等：重复调用不会装两次（装两次会算两遍，第二遍覆盖第一遍）。"""
    global _INSTALLED
    if _INSTALLED:
        return
    from sqlalchemy import event

    event.listen(Session, "before_flush", _stamp_new)
    _INSTALLED = True


def verify(session: Session, *, limit: int | None = None) -> dict[str, Any]:
    """全链校验。返回三类问题，而不是一个 bool——排障要知道是"被改"还是"接不上"。"""
    stmt = select(ActionLog).order_by(*chain_order())
    if limit:
        stmt = stmt.limit(limit)
    with session.no_autoflush:
        rows = list(session.execute(stmt).scalars())

    tampered: list[dict[str, Any]] = []
    broken: list[dict[str, Any]] = []
    unsealed: list[str] = []
    seen_prev: dict[str, str] = {}
    forks: list[dict[str, Any]] = []
    expected_prev = GENESIS
    sealed = 0

    for row in rows:
        if not row.entry_hash:
            # 历史数据（加链之前写的）。不判失败，但要如实计数：
            # 把"未纳入链"混进"校验通过"里，等于宣称保护了一段其实没保护的历史。
            unsealed.append(row.log_no)
            expected_prev = GENESIS
            continue
        sealed += 1
        if row.prev_hash != expected_prev:
            broken.append(
                {"log_no": row.log_no, "expect_prev": expected_prev, "actual_prev": row.prev_hash}
            )
        recomputed = compute(row.prev_hash or GENESIS, row)
        if recomputed != row.entry_hash:
            tampered.append({"log_no": row.log_no, "stored": row.entry_hash, "recomputed": recomputed})
        if row.prev_hash in seen_prev:
            forks.append({"log_no": row.log_no, "prev": row.prev_hash, "also_used_by": seen_prev[row.prev_hash]})
        else:
            seen_prev[row.prev_hash] = row.log_no
        expected_prev = row.entry_hash

    return {
        "checked": len(rows),
        "sealed": sealed,
        "unsealed": len(unsealed),
        "unsealed_samples": unsealed[:10],
        "ok": not tampered and not broken,
        "tampered": tampered[:20],
        "broken": broken[:20],
        "forks": forks[:20],
        "head": expected_prev,
        "algo": "sha256(prev_hash|canonical_json)",
        "limits": "防不住有写权限的人整链重算；要防那个需把链头外锚定（本项目未做）",
    }


def backfill(session: Session) -> dict[str, Any]:
    """给历史日志补链。只补 `entry_hash` 为空的行，已有链不动。

    **补链不是"修复校验失败"**：如果一行已有 entry_hash 但对不上，说明它被改过，
    补链会把这个事实抹掉。所以这里只处理空值，且返回补了多少行供留档。

    实现上用 Core `update()` 而不是改 ORM 对象：`ActionLog` 挂了 `before_update`
    钩子，任何 ORM 层的修改都会抛 `append-only`。补链是唯一被允许改这两列的场景，
    所以它必须显式绕开 ORM——这也正好说明**为什么需要哈希链**：
    约束只拦得住"通过代码改"，拦不住"直接连库改"。
    """
    from sqlalchemy import update

    from core.errors import invalid_argument

    with session.no_autoflush:
        rows = list(session.execute(select(ActionLog).order_by(*chain_order())).scalars())
    pending = [row for row in rows if not row.entry_hash]
    if not pending:
        return {"backfilled": 0, "head": head_hash(session)}

    # 未封存的行必须**连续地待在链头之前**，否则不能自动补。
    # 真实场景正是这样：加链之前写的都在前面，加链之后写的都在后面。
    # 而"夹在中间"意味着库里已经有封存行、中间又冒出未封存行——那不是历史数据，
    # 那是有人绕过应用插了行。这种情况补链会把伪造行当成历史一起盖章，
    # 等于帮篡改者洗白，所以宁可报错让人来查。
    sealed_seen = False
    sandwiched: list[str] = []
    for row in rows:
        if row.entry_hash:
            sealed_seen = True
        elif sealed_seen:
            sandwiched.append(row.log_no)
    if sandwiched:
        raise invalid_argument(
            "有未封存的行夹在已封存行之间，无法自动补链：这不是历史数据，可能有行被绕过应用插入",
            log_nos=sandwiched[:10],
        )

    prev = head_hash(session)
    stamped: list[tuple[str, str, str]] = []
    for row in pending:
        digest = compute(prev, row)
        stamped.append((row.id, prev, digest))
        prev = digest
    for row_id, prev_hash, entry_hash in stamped:
        session.execute(
            update(ActionLog)
            .where(ActionLog.id == row_id)
            .values(prev_hash=prev_hash, entry_hash=entry_hash)
            .execution_options(synchronize_session=False)
        )
    session.flush()
    session.expire_all()
    return {"backfilled": len(stamped), "head": prev}
