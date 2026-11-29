"""排序全序护栏：只按时间列排的 ORDER BY，在时间并列时顺序是不确定的。

`core/paging.py` 的文档已经写清了原因：业务时间（`created_at`、`occurred_at`、
`ordered_at`）会重复——演示回放、历史补数、批量导入都会把上百行写进同一秒。
`ORDER BY 时间 DESC` 只定义了"这些行都相等"，没有定义它们之间的先后。
数据库可以按任意顺序返回并列行（换个执行计划、换个版本、换了库都可能变），
于是 `LIMIT/OFFSET` 翻页出现两种症状：

* 第 1 页最后几行在第 2 页又出现一次（重复）；
* 某几行夹在两页之间，从来没被返回过（漏行）。

两种症状都只在数据量上来之后才偶发，页面上的表现是"有几条看不到"，
排查时又因为单页看起来完全正常而被当成前端问题。

所以规则只有一条：**首个排序键是时间列时，末尾必须跟主键兜底**。
本文件用两道护栏守它：

1. 静态扫描——`apps/` `core/` `mock/` 里所有 `order_by`，首键是时间列就必须带主键；
2. 行为验证——25 行同一秒的数据，逐页翻完必须不重不漏。

扫描器本身也带用例：护栏失效（比如 AST 形状变了导致一个都没命中）时，
"没有违规"和"根本没检查"看起来是一样的，必须有东西把这两者区分开。
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Date, DateTime, delete, select

import core.db.models as models_module
from core.db.models import InventoryLedger
from core.db.session import session_scope
from core.paging import PageParams, paginate_stmt

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("apps", "core", "mock")
# 显式例外标记：写在同一语句的注释里即可跳过。
OPT_OUT = "order: single-key"


def _time_columns() -> dict[str, set[str]]:
    """模型名 -> 时间列名。没有 id 列的表不参与（补不了主键）。"""
    found: dict[str, set[str]] = {}
    for name in dir(models_module):
        table = getattr(getattr(models_module, name), "__table__", None)
        if table is None or "id" not in table.columns:
            continue
        cols = {
            col.key
            for col in table.columns
            if isinstance(col.type, (DateTime, Date)) and col.key != "id"
        }
        if cols:
            found[name] = cols
    return found


TIME_COLUMNS = _time_columns()


def _key(node: ast.AST) -> tuple[str, str] | None:
    """把 `X.col` / `X.col.asc()` / `X.col.desc()` / `desc(X.col)` 解析成 (模型, 列)。"""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"asc", "desc"} and not node.args:
            return _key(func.value)
        if isinstance(func, ast.Name) and func.id in {"asc", "desc"} and len(node.args) == 1:
            return _key(node.args[0])
        return None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id, node.attr
    return None


def violations_in_source(src: str, name: str = "<source>") -> list[str]:
    """返回"首键是时间列但没带主键"的 order_by 清单。"""
    lines = src.splitlines()
    out: list[str] = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == "order_by"):
            continue
        if not node.args:
            continue
        first = _key(node.args[0])
        if first is None:
            continue
        model, column = first
        if column not in TIME_COLUMNS.get(model, set()):
            continue
        if any((k := _key(arg)) is not None and k[1] == "id" for arg in node.args):
            continue
        if OPT_OUT in "\n".join(lines[node.lineno - 1 : node.end_lineno]):
            continue
        out.append(f"{name}:{node.lineno} 首键 {model}.{column} 是时间列，缺主键兜底")
    return out


def test_repo_order_by_time_keys_have_id_tiebreak() -> None:
    found: list[str] = []
    scanned = 0
    for base in SCAN_DIRS:
        for path in sorted((ROOT / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            scanned += 1
            found.extend(
                violations_in_source(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
            )
    # 扫描面塌了（路径改了/解析全失败）时，下面的空列表会是假的通过。
    assert scanned > 100, f"只扫到 {scanned} 个文件，静态检查的扫描范围不对"
    assert not found, "以下 ORDER BY 只按时间排，时间并列时翻页会重复或漏行：\n" + "\n".join(found)


def test_checker_flags_single_time_key() -> None:
    assert violations_in_source("stmt = select(ActionLog).order_by(ActionLog.created_at.desc())")


def test_checker_flags_desc_wrapper() -> None:
    assert violations_in_source("stmt = select(ActionLog).order_by(desc(ActionLog.created_at))")


def test_checker_flags_multi_key_without_id() -> None:
    src = "stmt = select(ActionLog).order_by(ActionLog.created_at.desc(), ActionLog.agent)"
    assert violations_in_source(src)


def test_checker_accepts_id_tiebreak() -> None:
    src = "stmt = select(ActionLog).order_by(ActionLog.created_at.desc(), ActionLog.id.desc())"
    assert not violations_in_source(src)


def test_checker_accepts_non_time_first_key() -> None:
    assert not violations_in_source("stmt = select(ActionLog).order_by(ActionLog.agent, ActionLog.created_at)")


def test_checker_accepts_explicit_opt_out() -> None:
    src = (
        "stmt = select(ActionLog).order_by(ActionLog.created_at.desc())"
        f"  # {OPT_OUT}：这里已经按 run_no 唯一过滤，时间并列不存在"
    )
    assert not violations_in_source(src)


def test_equal_timestamps_page_without_repeat_or_gap(client) -> None:
    """25 行同一秒，按 10/10/5 翻完三页，必须是 25 个不同主键。"""
    stamp = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
    ids = [f"TIEPAGE{i:024d}" for i in range(25)]
    with session_scope() as session:
        session.execute(delete(InventoryLedger).where(InventoryLedger.event_id.like("TEST-TIE-%")))
        for index, row_id in enumerate(ids):
            session.add(
                InventoryLedger(
                    id=row_id,
                    event_id=f"TEST-TIE-{index:03d}",
                    sku="SKU-TIE",
                    warehouse_code="WH-TIE",
                    event_type="adjust",
                    qty_delta=1,
                    qty_after=index,
                    occurred_at=stamp,
                    source_system="pytest",
                    created_at=stamp,
                )
            )
        session.flush()

        stmt = select(InventoryLedger).where(InventoryLedger.sku == "SKU-TIE").order_by(
            InventoryLedger.occurred_at.desc(), InventoryLedger.id.desc()
        )
        seen: list[str] = []
        for page in (1, 2, 3):
            rows, meta = paginate_stmt(session, stmt, PageParams(page=page, page_size=10))
            assert len(rows) == (10 if page < 3 else 5)
            seen.extend(row.id for row in rows)
        assert meta["total"] == 25

        session.execute(delete(InventoryLedger).where(InventoryLedger.event_id.like("TEST-TIE-%")))

    assert len(seen) == 25, f"翻完三页只拿到 {len(seen)} 行，有漏行"
    assert len(set(seen)) == 25, "同一行在多页里重复出现"
    assert set(seen) == set(ids)
