"""统一分页：一次只取一页，`meta.pagination` 告诉前端还有多少。

**为什么默认不分页**（`page_size=0`）：
238 个端点的既有契约是「items 就是全部」。如果把默认值改成每页 50 条，
所有页面和 500 多个用例会在同一个提交里同时失配——分页能力还没用上，
先制造一批「明明有数据却显示为空」的故障。所以这里显式开启：不传 `page_size`
时行为与改造前一致，传了才切分。

**为什么在 SQL 侧切**（而不是 `rows[offset:offset+size]`）：
内存切分只是让响应变短，数据库照样把整表读出来，订单过十万行时请求会先超时。
`paginate_stmt` 先 COUNT 再 LIMIT/OFFSET，翻页才是真的翻页。

单页上限 200 是刻意的：分页的目的是不让一次请求把整表拉出来，
允许 `page_size=100000` 等于把这个目的取消掉。

**为什么还要有游标（keyset）模式**：`LIMIT 50 OFFSET 200000` 让数据库先数完
前 20 万行再丢掉，页越深越慢，最后一条数据的代价是 O(n)。游标模式把"第几页"
换成"从哪一行之后"，条件是 `(排序键, 主键) < (上一页最后一行)`，走索引直接定位，
深度与耗时无关。代价是**不能跳页**（只能一页页往后翻），而且不返回总数——
数总数本身就要扫全表，与"深翻页要快"是矛盾的。两者按需选：后台表格翻页用
offset（要页码、要总数），导出/日志/附件这类"一直往后拉"的场景用游标。
"""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from core.errors import invalid_argument

MAX_PAGE_SIZE = 200
DEFAULT_KEYSET_SIZE = 50


@dataclass(frozen=True)
class PageParams:
    page: int = 1
    page_size: int = 0  # 0 = 不分页（保持旧行为）

    @property
    def enabled(self) -> bool:
        return self.page_size > 0

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size if self.enabled else 0


def page_meta(total: int, params: PageParams) -> dict[str, Any]:
    """分页信息。`mode=all` 表示本次没有切分，`total` 仍是真实总数。"""
    if not params.enabled:
        return {
            "mode": "all",
            "page": 1,
            "page_size": 0,
            "total": total,
            "pages": 1 if total else 0,
            "has_next": False,
            "has_prev": False,
        }
    pages = math.ceil(total / params.page_size) if total else 0
    return {
        "mode": "paged",
        "page": params.page,
        "page_size": params.page_size,
        "total": total,
        "pages": pages,
        "has_next": params.page * params.page_size < total,
        "has_prev": params.page > 1,
    }


def slice_page(rows: Sequence[Any], params: PageParams) -> tuple[list[Any], dict[str, Any]]:
    """内存切分。仅用于「已在内存里做过处理」的列表（如关键词模糊匹配之后）。"""
    total = len(rows)
    if not params.enabled:
        return list(rows), page_meta(total, params)
    return list(rows[params.offset : params.offset + params.page_size]), page_meta(total, params)


def paginate_stmt(session: Session, stmt, params: PageParams) -> tuple[list[Any], dict[str, Any]]:
    """SQL 侧分页：先 COUNT，再 LIMIT/OFFSET。

    COUNT 用子查询包一层，`order_by(None)` 必须去掉——带着 ORDER BY 的
    子查询在部分数据库上会被优化器展开成大排序，白白多扫一遍。
    """
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = int(session.scalar(count_stmt) or 0)
    if params.enabled:
        stmt = stmt.limit(params.page_size).offset(params.offset)
    rows = list(session.execute(stmt).scalars())
    return rows, page_meta(total, params)


# ---------------- 游标（keyset）分页 ----------------

def _coerce(column, raw: Any) -> Any:
    """把游标里的字符串还原成列的真实类型，否则比较会变成字符串比较。

    字符串比较下 `"2026-11-9" > "2026-11-11"` 成立，而日期不是——游标跳行
    这类问题只在跨月、跨位数的时候才暴露，正好最难复现。
    """
    if raw is None:
        return None
    try:
        py_type = column.type.python_type
    except NotImplementedError:
        return raw
    if py_type is datetime:
        return datetime.fromisoformat(str(raw))
    if py_type is date:
        return date.fromisoformat(str(raw))
    if py_type is int:
        return int(raw)
    if py_type is Decimal:
        return Decimal(str(raw))
    return raw


def _comparable(session: Session, value: Any) -> Any:
    """SQLite 的 DATETIME 列存的是不带时区的字符串。

    拿带时区的 datetime 去比较，拼出来的字面量会多一段 `+00:00`，
    与库里的格式对不上，于是条件恒假、翻页直接到底——所以入库前统一去时区。
    """
    if isinstance(value, datetime) and value.tzinfo is not None:
        if session.get_bind().dialect.name == "sqlite":
            return value.astimezone().replace(tzinfo=None)
    return value


def encode_cursor(values: Sequence[Any]) -> str:
    payload = []
    for value in values:
        if isinstance(value, datetime | date):
            payload.append(value.isoformat())
        elif isinstance(value, Decimal):
            payload.append(str(value))
        else:
            payload.append(value)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    # urlsafe + 去掉 padding：游标要能直接放进 query string，不该要求前端转义
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> list[Any]:
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except Exception as exc:  # noqa: BLE001 — 任何解析失败都是"游标非法"
        raise invalid_argument("游标非法，请从第一页重新开始", cursor=cursor[:40]) from exc


def page_meta_keyset(count: int, page_size: int, next_cursor: str | None) -> dict[str, Any]:
    """游标模式的分页信息：没有 total，也没有页码。"""
    return {
        "mode": "keyset",
        "page": None,
        "page_size": page_size,
        "count": count,
        # total 恒为 None 并且是**故意**的：要总数就得扫全表，与游标的目的相反。
        # 前端见到 mode=keyset 应当显示"还有下一批"，而不是"N / M 页"。
        "total": None,
        "pages": None,
        "has_next": next_cursor is not None,
        "has_prev": False,
        "next_cursor": next_cursor,
    }


def paginate_keyset(
    session: Session,
    stmt,
    sort_col,
    params: PageParams,
    cursor: str | None = None,
    id_col=None,
) -> tuple[list[Any], dict[str, Any]]:
    """游标分页：`(排序键, 主键) < (上一页最后一行)`。

    为什么要带主键做二级排序：业务时间（`ordered_at`、`created_at`）会重复，
    同一秒里的 200 条订单在只按时间比较时，第二页会从中间某处重新开始，
    表现为"翻页后有几条重复出现、有几条彻底看不到"。加上主键才是全序。
    """
    if id_col is None:
        entity = stmt.column_descriptions[0].get("entity")
        if entity is None:
            raise ValueError("游标分页必须 select(Model)，否则拿不到主键做二级排序")
        id_col = entity.id
    page_size = params.page_size or DEFAULT_KEYSET_SIZE
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))

    stmt = stmt.order_by(sort_col.desc(), id_col.desc())
    if cursor:
        values = decode_cursor(cursor)
        if len(values) != 2:
            raise ValueError("游标非法")
        last_sort, last_id = _coerce(sort_col, values[0]), _coerce(id_col, values[1])
        last_sort = _comparable(session, last_sort)
        stmt = stmt.where(
            or_(sort_col < last_sort, and_(sort_col == last_sort, id_col < last_id))
        )

    # 多取一条只为了判断"还有没有下一页"，比再发一次 COUNT 便宜得多
    rows = list(session.execute(stmt.limit(page_size + 1)).scalars())
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    next_cursor = None
    if has_more and rows:
        tail = rows[-1]
        next_cursor = encode_cursor([getattr(tail, sort_col.key), getattr(tail, id_col.key)])
    return rows, page_meta_keyset(len(rows), page_size, next_cursor)

