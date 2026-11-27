"""迁移演练：拿一份真实旧库，跑一遍"上线时会做的事"，再核对有没有丢东西。

为什么必须演练而不是"相信 migrate.py 写对了"：
- 迁移只在新库上测过，等于没测。新库走的是 create_all，根本不经过补列逻辑；
- 真实旧库里会有空表、有历史脏数据、有本地才有的索引，这些只在真库上才出现；
- 演练要能回答三个问题：**列补上了吗 / 数据少了吗 / 再跑一遍还安全吗**。

`--rollback` 再往前一步：演练「这版上线后要退回去」。
回滚有两条互不相同的路，任何一条没走过都不能说"可回滚"：

1. **只退代码，库留在新版本**（回滚 binary、不动机器）：旧代码不认识的列必须
   可空或带库级默认值，否则旧代码的 INSERT 直接违反 NOT NULL。同一份 schema，
   老库（迁移补的列，天然可空）与新库（create_all 建的列，NOT NULL）行为不同，
   所以两条都要验；
2. **退库**（恢复上线前备份）：数据会退到备份那一刻，上线后写的东西全部消失。
   演练不做"应该没事"的判断，而是数出**具体丢了多少行、哪些列的值没了**，
   并验证恢复之后还能重新迁移上线。

用法：
    python scripts/migrate_drill.py                      # 取最近一份备份
    python scripts/migrate_drill.py --source data/wh.db   # 指定库
    python scripts/migrate_drill.py --keep                # 保留演练副本，便于人工核对
    python scripts/migrate_drill.py --rollback            # 回滚演练（在副本上做，不动源库）
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

DRILL_DIR = ROOT / "data" / "_drill"

# 这些表是"业务事实"，迁移之后行数必须一条不少。
# 不列全 86 张：挑的是丢了会立刻上新闻的那几张，全列会让报告淹没在噪声里。
CRITICAL_TABLES = (
    "inventory_snapshot",
    "inventory_snapshot_line",
    "agent_run",
    "tool_call",
    "action_request",
    "action_log",
    "prompt_snapshot",
    "approval",
    "alert_event",
    "app_user",
    "sku_master",
)


def _snapshot(source: Path, target: Path) -> None:
    """用 SQLite 的 backup API 复制。

    直接 `cp` 在 WAL 模式下会漏掉还在 -wal 里的已提交事务，得到一份"看起来正常、
    其实少了最近几分钟"的库——用它演练，等于用一份假数据证明迁移没问题。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _table_counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(path))
    try:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        counts: dict[str, int] = {}
        for name in names:
            try:
                counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            except sqlite3.Error:
                counts[name] = -1
        return counts
    finally:
        conn.close()


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _pg_drill(url: str) -> int:
    """PostgreSQL 上的迁移演练：先造出"少一列"的现场，再看迁移能不能补回来。

    为什么要"手工删一列"而不是等一个真实的旧 PG 库：PG 的旧库在这里拿不到，
    而这条演练要证明的恰恰是 `ALTER TABLE ADD COLUMN` 在 PG 上能跑、且可重复执行。
    删列 → 迁移补回 → 再跑一遍无变化，这三步就把这件事证明完了。
    """
    import json as _json

    from sqlalchemy import inspect, text

    from core.db.init import create_all
    from core.db.migrate import apply_migrations
    from core.db.session import get_session, init_engine

    engine = init_engine(url)
    create_all()

    with engine.begin() as conn:
        # PG 支持 DROP COLUMN IF EXISTS；SQLite 3.35+ 才支持，所以这条只在 PG 分支用
        conn.execute(text("ALTER TABLE alert_event DROP COLUMN IF EXISTS notified_at"))

    def _has_column() -> bool:
        return "notified_at" in {col["name"] for col in inspect(engine).get_columns("alert_event")}

    assert not _has_column(), "准备阶段失败：列没删掉，后续结论不成立"

    with get_session() as session:
        first = apply_migrations(engine, session)
    with get_session() as session:
        second = apply_migrations(engine, session)

    restored = _has_column()
    report = {
        "engine": "postgresql",
        "columns_added": [c for c in first.get("applied", [])],
        "column_restored": restored,
        "second_run_added": second.get("applied", []),
        "idempotent": not second.get("applied"),
    }
    print(_json.dumps(report, ensure_ascii=False, indent=2))
    ok = restored and not second.get("applied")
    print("\n结论：" + ("通过（PG 上可补列、可重复执行）" if ok else "不通过"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# 回滚演练（--rollback）
#
# 三条原则，决定了下面代码为什么这么写：
# 1. **只在副本上做**。回滚演练要真的覆盖一个库，碰到 data/wh.db 就等于把演练
#    变成了事故；所以一切操作针对 data/_drill/ 下的副本。
# 2. **复用生产代码路径**。恢复用的是 scripts/backup.py 的 restore()，迁移用的是
#    core.db.migrate 的 apply_migrations。演练自己另写一遍"差不多"的实现，
#    验证的就只是那份替代品。
# 3. **报数字，不报感觉**。"回滚安全"要落成"丢了 4 行、3 个列值归零"，
#    否则这句话在真出事时没有任何指导价值。
# ---------------------------------------------------------------------------


def _versions(path: Path) -> list[str]:
    """库里的迁移台账。回滚后它必须跟着一起退——台账比数据"新"是最难查的状态。"""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        return [row[0] for row in conn.execute("SELECT version FROM schema_migration ORDER BY applied_at")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _added_columns_by_table() -> dict[str, list[str]]:
    """迁移会加哪些列。回滚演练要跳过的正是这些列（旧代码不认识它们）。"""
    from core.db.migrate import COLUMN_PATCHES

    out: dict[str, list[str]] = {}
    for _version, _desc, patches in COLUMN_PATCHES:
        for table, column, _ddl in patches:
            out.setdefault(table, []).append(column)
    return out


def _dummy(col: dict, *, unique: bool) -> object:
    """给"旧代码会写的列"编一个类型合适的值。"""
    from core.ids import ulid

    if col.get("primary_key"):
        return ulid()
    text_type = str(col["type"]).upper()
    if "BOOL" in text_type:
        return False
    if "INT" in text_type:
        return 0
    if any(key in text_type for key in ("NUMERIC", "DECIMAL", "FLOAT", "REAL", "DOUBLE")):
        return 0
    if any(key in text_type for key in ("DATETIME", "TIMESTAMP", "DATE", "TIME")):
        return "2026-01-01 00:00:00"
    if "JSON" in text_type:
        return "{}"
    # 唯一值要带完整 ulid 后缀：ulid 的前缀是「同一毫秒内相同」的，
    # 截前 8 位批量插入必然撞唯一键（实测 alert_no 三行全一样）。
    return f"drill-{ulid()}" if unique else "drill"


def _insert_row(
    engine,
    table: str,
    *,
    skip: set[str],
    extra: dict[str, object] | None = None,
    unique_strings: bool = False,
) -> dict:
    """按模型口径插一行，但**不写 skip 里的列**——用旧代码的写法插。

    判定标准不是"插入成功"：真实表上有 CHECK / UNIQUE 约束，随便编的值可能撞上，
    那和回滚没关系。这里只关心一种失败：**因为新列 NOT NULL 而插不进去**。

    三档取值，对应旧代码真实的三种写法：
    - 库级默认值（迁移补的新列、以及后来加了 server_default 的列）→ 不写，交给库；
    - Python 侧默认值 → 写默认值（SQLAlchemy 就是这么发的，不是"留空"）；
    - 其余必填 → 按类型编一个，只为让 INSERT 能走完。
    可空列直接不写：与写 NULL 等价。
    """
    from sqlalchemy import inspect, text

    from core.db.models import Base

    insp = inspect(engine)
    model = Base.metadata.tables.get(table)
    params: dict[str, object] = dict(extra or {})
    columns: list[str] = []
    for col in insp.get_columns(table):
        name = col["name"]
        if name in params:
            columns.append(name)
            continue
        if name in skip or col.get("computed"):
            continue
        # 整数自增主键不写
        if col.get("primary_key") and "INT" in str(col["type"]).upper():
            continue
        if col.get("default") is not None:
            continue
        mapped = model.columns.get(name) if model is not None else None
        py_default = None
        if mapped is not None and mapped.default is not None and not mapped.default.is_callable:
            py_default = mapped.default.arg
        if py_default is not None:
            columns.append(name)
            # Decimal 不能直接绑到 sqlite3（实测报 "type 'decimal.Decimal' is not supported"）
            params[name] = float(py_default) if isinstance(py_default, Decimal) else py_default
            continue
        if col.get("nullable") and not col.get("primary_key"):
            continue
        columns.append(name)
        params[name] = _dummy(col, unique=unique_strings or bool(col.get("primary_key")))

    statement = f'INSERT INTO "{table}" ({", ".join(columns)}) VALUES ({", ".join(":" + c for c in columns)})'
    # 关外键：这套行只为验证"新列挡不挡得住旧代码的 INSERT"，随便编的主键满足不了
    # 关联表。开着外键会把结论污染成"插不进去"，而原因其实和回滚无关。
    # AUTOCOMMIT 是必须的：PRAGMA 在事务里执行是静默无效的。
    try:
        # AUTOCOMMIT 是必须的：PRAGMA 在事务里执行是静默无效的。
        # 选项必须加在 engine 上，不能写成 engine.connect().execution_options(...)：
        # 后者返回的是连接的"分支"，关掉分支不会关闭父连接，连接一直占着文件，
        # SQLite 的 WAL 就永远回收不掉，后面对同一个库做任何独占操作都会 locked。
        autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
        with autocommit.connect() as conn:
            if engine.dialect.name == "sqlite":
                conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.execute(text(statement), params)
        return {"ok": True, "omitted": sorted(skip), "columns_written": len(columns), "error": None}
    except Exception as exc:  # noqa: BLE001 - 约束冲突与"回滚不兼容"要区分开
        message = str(exc).splitlines()[0][:200]
        blamed = [name for name in skip if name in message and "NOT NULL" in message.upper()]
        return {
            "ok": not blamed,
            "omitted": sorted(skip),
            "columns_written": len(columns),
            "error": message,
            "blocked_by_new_columns": blamed,
        }


def _post_release_writes(engine) -> dict:
    """模拟"上线之后才产生的数据"：新列上的值 + 新写入的行。

    这两样东西在退库时会消失，是回滚的真实代价。演练要把它们数出来，
    而不是笼统地说"会丢一些数据"。

    老库里这些表可能是空的（演示库常见），更新 0 行等于什么也没演。所以这里
    先尽量复用真实行，行数不够就用新版本的口径补写几条——**补写的行同样是
    "上线后才存在的数据"**，退库时该消失就得消失。

    用传进来的引擎，不自己 create_engine：同一个文件开两个引擎时，各自的连接池
    互不知情，回滚要切日志模式会撞上对方留下的读锁（实测 database is locked）。
    """
    from sqlalchemy import inspect, text

    from core.ids import ulid

    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    written: dict[str, object] = {}
    tables = set(inspect(engine).get_table_names())

    if "alert_event" in tables:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE alert_event SET notified_at = :now "
                    "WHERE id IN (SELECT id FROM alert_event WHERE notified_at IS NULL LIMIT 3)"
                ),
                {"now": now},
            )
        # 老库这一列可能是 0 行：补三条"上线后才产生"的告警。否则退库的代价是 0，
        # 演练什么也没证明。
        for _ in range(3):
            _insert_row(engine, "alert_event", skip=set(), extra={"notified_at": now}, unique_strings=True)
        with engine.connect() as conn:
            written["alert_event_rows_with_notified_at"] = conn.execute(
                text("SELECT COUNT(*) FROM alert_event WHERE notified_at IS NOT NULL")
            ).scalar_one()

    if "prompt_snapshot" in tables:
        added_cols = _added_columns_by_table().get("prompt_snapshot", [])
        cols = {col["name"] for col in inspect(engine).get_columns("prompt_snapshot")}
        extra = {"algo": "drill-v2"} if "algo" in cols else {}
        extra.update({"agent": "rollback_drill", "version": f"v-{ulid()[-6:]}", "digest": ulid()[-12:]})
        for name in ("first_seen_at", "last_seen_at"):
            if name in cols:
                extra[name] = now
        written["prompt_snapshot_insert"] = _insert_row(
            engine, "prompt_snapshot", skip=set(added_cols) - set(extra), extra=extra
        )
        with engine.connect() as conn:
            written["prompt_snapshot_rows"] = int(
                conn.execute(text("SELECT COUNT(*) FROM prompt_snapshot")).scalar_one()
            )
    return written


# 迁移台账不是业务数据：回滚后它跟着退、重新上线它再长回来，这是设计意图，
# 不是"行数对不上"。把它排除在行数比较之外，否则每次演练都误报。
LEDGER_TABLES = {"schema_migration"}


def _counts_match(baseline: dict[str, int], other: dict[str, int]) -> bool:
    """老表行数一个不能少。

    不能直接比整个字典：重新上线时 create_all 会把"旧库根本没有的表"建出来，
    整字典比较永远返回 False，这条判据就废了。新增表由报告单独列出。
    """
    return all(
        other.get(table, 0) == count
        for table, count in baseline.items()
        if table not in LEDGER_TABLES
    )


def _rollback_drill(source: Path, keep: bool) -> int:

    import backup as backup_script

    from core.db.init import create_all
    from core.db.migrate import apply_migrations
    from core.db.session import dispose_engine, get_session, init_engine

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    work = DRILL_DIR / f"rollback-{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    live = work / "live.db"
    print(f"源库：{source}")
    print(f"演练目录：{work}")
    _snapshot(source, live)

    added = _added_columns_by_table()
    baseline_counts = _table_counts(live)
    baseline_versions = _versions(live)
    print(f"  基准：{len(baseline_counts)} 张表，迁移台账 {len(baseline_versions)} 条")

    # 上线前的备份：生产上就是 deploy 之前跑的那次 backup.py
    pre_release = work / "pre-release.db"
    _snapshot(live, pre_release)

    # —— 第 1 步：上线（迁移）——
    engine = init_engine("sqlite:///" + live.as_posix())
    create_all()
    with get_session() as session:
        first = apply_migrations(engine, session)
    if not first.get("applied"):
        dispose_engine()
        shutil.rmtree(work, ignore_errors=True)
        if not keep:
            shutil.rmtree(DRILL_DIR, ignore_errors=True)
        print("源库已是最新 schema：没有可回滚的迁移。回滚演练请指定上线前的备份（--source）。")
        return 2
    after_migrate_counts = _table_counts(live)
    print(f"  迁移补列 {len(first.get('applied', []))} 个")

    # —— 第 2 步：上线后写入 ——
    post = _post_release_writes(engine)
    after_writes_counts = _table_counts(live)

    # —— 第 3 步：回滚方式 A，只退代码 ——
    code_rollback = {
        table: _insert_row(engine, table, skip=set(columns))
        for table, columns in added.items()
        if table in after_writes_counts
    }

    # 同一段落在新库上的行为（create_all 建的列是 NOT NULL，最容易在这里翻车）
    dispose_engine()
    fresh = work / "fresh.db"
    fresh_engine = init_engine("sqlite:///" + fresh.as_posix())
    create_all()
    fresh_counts = _table_counts(fresh)
    fresh_rollback = {
        table: _insert_row(fresh_engine, table, skip=set(columns))
        for table, columns in added.items()
        if table in fresh_counts
    }
    dispose_engine()

    # —— 第 4 步：回滚方式 B，退库（走生产同一段恢复代码）——
    backup_script.restore(pre_release, work / "backups", target=live)
    after_restore_counts = _table_counts(live)
    after_restore_versions = _versions(live)

    conn = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables_now = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        columns_now = {
            table: {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            for table in added
            if table in tables_now
        }

        def _count(sql: str, table: str, column: str | None = None) -> int | None:
            """回滚后列/表可能整块消失，数不出来就返回 None，不能假设它还在。"""
            if table not in tables_now:
                return None
            if column and column not in columns_now.get(table, set()):
                return None
            return int(conn.execute(sql).fetchone()[0])

        restored_notified = _count(
            "SELECT COUNT(*) FROM alert_event WHERE notified_at IS NOT NULL", "alert_event", "notified_at"
        )
        restored_snapshots = _count("SELECT COUNT(*) FROM prompt_snapshot", "prompt_snapshot")
    finally:
        conn.close()

    lost_rows = {
        table: (baseline_counts.get(table, 0), after_restore_counts.get(table, 0))
        for table in baseline_counts
        if table not in LEDGER_TABLES
        and after_restore_counts.get(table, 0) != baseline_counts.get(table, 0)
    }
    columns_dropped = sorted(
        f"{table}.{column}"
        for table, columns in added.items()
        for column in columns
        if column not in columns_now.get(table, set())
    )

    # —— 第 5 步：回滚之后再上线，会不会卡住 ——
    # 与真实启动顺序一致：create_all 补表，再补列。恢复回来的旧库缺后来新增的整张表，
    # 少了 create_all 这一步，回填逻辑会撞上"no such table"——那是演练不忠实，
    # 不是回滚有风险。
    engine = init_engine("sqlite:///" + live.as_posix())
    create_all()
    with get_session() as session:
        again = apply_migrations(engine, session)
    with get_session() as session:
        third = apply_migrations(engine, session)
    final_counts = _table_counts(live)
    dispose_engine()

    # 结论判据：三条都必须成立
    code_ok = all(item["ok"] for item in code_rollback.values()) and all(
        item["ok"] for item in fresh_rollback.values()
    )
    restore_ok = integrity == "ok" and not lost_rows and after_restore_versions == baseline_versions
    redeploy_ok = bool(again.get("applied")) and not third.get("applied") and _counts_match(baseline_counts, final_counts)

    report = {
        "source": str(source),
        "work_dir": str(work),
        "baseline": {
            "tables": len(baseline_counts),
            "migration_versions": len(baseline_versions),
            "rows": {table: baseline_counts[table] for table in CRITICAL_TABLES if table in baseline_counts},
        },
        "migrate": {
            "columns_added": first.get("applied", []),
            "indexes_created": first.get("indexes", []),
            "backfilled_rows": first.get("backfilled", 0),
            "row_counts_unchanged": _counts_match(baseline_counts, after_migrate_counts),
            "new_tables_from_create_all": sorted(set(after_migrate_counts) - set(baseline_counts)),
        },
        "post_release_writes": post,
        "rollback_a_code_only": {
            "migrated_db": code_rollback,
            "fresh_db": fresh_rollback,
            "ok": code_ok,
        },
        "rollback_b_database": {
            "integrity": integrity,
            "migration_versions_back_to": len(after_restore_versions),
            "row_counts_match_baseline": not lost_rows,
            "lost_rows": lost_rows,
            "columns_gone_with_the_rollback": columns_dropped,
            "post_release_values_gone": {
                "alert_event.notified_at": f"演练写入 {post.get('alert_event_rows_with_notified_at')} 行，恢复后 {restored_notified}",
                "prompt_snapshot": f"演练写入 {post.get('prompt_snapshot_rows')} 行，恢复后 {restored_snapshots}",
            },
            "ok": restore_ok,
        },
        "redeploy_after_rollback": {
            "columns_added": again.get("applied", []),
            "second_run_added": third.get("applied", []),
            "row_counts_match_baseline": _counts_match(baseline_counts, final_counts),
            "ok": redeploy_ok,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))

    ok = code_ok and restore_ok and redeploy_ok
    if not ok:
        broken = [
            name
            for name, flag in (("只退代码", code_ok), ("退库", restore_ok), ("回滚后再上线", redeploy_ok))
            if not flag
        ]
        print("\n结论：不通过 —— " + "、".join(broken) + " 有问题，见上面各项")
    else:
        print(
            "\n结论：通过。只退代码时旧代码仍能写入（老库与新库一致）；退库能干净恢复到上线前，"
            "上线后写入的数据按预期消失；恢复后重新迁移可再次上线且幂等。"
        )

    if not keep:
        shutil.rmtree(DRILL_DIR, ignore_errors=True)
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="用真实旧库演练一次迁移")
    parser.add_argument("--source", type=Path, help="要演练的库（默认取最近一份备份）")
    parser.add_argument("--keep", action="store_true", help="保留演练副本")
    parser.add_argument("--rollback", action="store_true", help="回滚演练：只退代码 / 退库 / 回滚后重新上线")
    parser.add_argument("--pg-url", help="改在 PostgreSQL 上演练（形如 postgresql+psycopg://user:pw@host/db）")
    args = parser.parse_args()

    if args.pg_url:
        if args.rollback:
            print("--rollback 目前只覆盖 SQLite：PG 上退库走 pg_restore --clean，是另一条要单独验的路径")
            return 2
        return _pg_drill(args.pg_url)

    source = args.source
    if source is None:
        backups = sorted((ROOT / "data" / "backups").glob("wh-*.db"))
        if not backups:
            print("找不到可用的备份，请用 --source 指定一个旧库")
            return 2
        source = backups[-1]
    if not source.exists():
        print(f"源库不存在：{source}")
        return 2

    if args.rollback:
        return _rollback_drill(source, args.keep)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = DRILL_DIR / f"drill-{stamp}.db"
    print(f"源库：{source}")
    print(f"副本：{target}")
    _snapshot(source, target)

    before = _table_counts(target)
    critical_before = {t: before.get(t, 0) for t in CRITICAL_TABLES}

    from core.db.init import create_all
    from core.db.migrate import apply_migrations
    from core.db.session import get_session, init_engine

    engine = init_engine("sqlite:///" + target.as_posix())
    create_all()
    with get_session() as session:
        first = apply_migrations(engine, session)
    with get_session() as session:
        second = apply_migrations(engine, session)

    after = _table_counts(target)
    critical_after = {t: after.get(t, 0) for t in CRITICAL_TABLES}

    # 1) 数据有没有少
    lost = {t: (critical_before[t], critical_after[t]) for t in CRITICAL_TABLES if critical_after.get(t, 0) < critical_before[t]}
    # 2) 表有没有多/少
    new_tables = sorted(set(after) - set(before))
    lost_tables = sorted(set(before) - set(after))
    # 3) 幂等：第二遍不该再补任何列
    not_idempotent = bool(second.get("applied"))

    report = {
        "source": str(source),
        "copy": str(target),
        "tables_before": len(before),
        "tables_after": len(after),
        "new_tables": new_tables,
        "lost_tables": lost_tables,
        "columns_added_first_run": first.get("applied", []),
        "columns_added_second_run": second.get("applied", []),
        "indexes_created": first.get("indexes", []),
        "backfilled_rows": first.get("backfilled", 0),
        "critical_before": critical_before,
        "critical_after": critical_after,
        "lost_rows": lost,
        "idempotent": not not_idempotent,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))

    failed = bool(lost) or bool(lost_tables) or not_idempotent
    print("\n结论：" + ("通过（无丢表、无丢行、可重复执行）" if not failed else "不通过，见上面的 lost_rows / lost_tables / idempotent"))

    if not args.keep:
        shutil.rmtree(DRILL_DIR, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
