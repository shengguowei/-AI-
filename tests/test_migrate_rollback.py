"""回滚演练的判据验收。

回滚这件事很容易"看起来能回"：库能打开、接口能起、首页能出来，就算回滚成功了。
真实情况是三条独立的性质，缺一条都会在出事当天翻车：

1. **只退代码时旧代码写得进去**。迁移加的新列如果在新库上是 NOT NULL，
   旧代码的 INSERT 不带这一列，直接 500——而同一份代码在老库上却能跑，
   因为迁移补的列天然可空。这个不对称只有对比着测才看得见；
2. **退库能干净退回去**。恢复前留的退路必须自己也是完整的（WAL 里的数据不能丢），
   恢复后旧库的 -wal 必须清掉，否则会出现"恢复了一半"的混合状态；
3. **回滚之后还能再上线**。恢复完再迁移一次，列要补得回来、并且可重复执行。

这里不测脚本的排版和打印，只测这三条性质。完整的往返由
`python scripts/migrate_drill.py --rollback --source <上线前的备份>` 跑。
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backup as backup_script  # noqa: E402
import migrate_drill  # noqa: E402

from core.db.models import Base  # noqa: E402

sqlite_only = pytest.mark.skipif(
    not str(backup_script.get_settings().database_url).startswith("sqlite"),
    reason="回滚演练与热恢复都是 SQLite 路径；PG 走 pg_restore --clean",
)


def _fresh_engine(tmp_path: Path):
    """建一个当前 schema 的空库。直接用 metadata.create_all，不碰全局 engine——

    测试套件的其它用例共用 conftest 里那个 engine，改写全局绑定会让后续用例
    连到别的库上，症状是"莫名其妙一堆 404"。
    """
    path = tmp_path / "fresh.db"
    engine = create_engine("sqlite:///" + path.as_posix(), future=True)
    Base.metadata.create_all(engine)
    return engine, path


# ---------------------------------------------------------------------------
# 性质 1：旧代码写得进去
# ---------------------------------------------------------------------------


@sqlite_only
def test_每个迁移新增列都能接受旧代码的写入(tmp_path):
    """新增列必须可空或带库级默认值。

    这条断言看着"很结构"，实际是最直接的回滚兼容性判据：
    迁移补列时写的是 `ALTER TABLE ADD COLUMN x TYPE`（可空），而 create_all
    建出来的列跟着模型走。模型上一旦有人把新列写成 `nullable=False` 而不给
    server_default，新库就再也承受不了代码回滚——而且没有任何用例会红。
    """
    engine, _path = _fresh_engine(tmp_path)
    try:
        added = migrate_drill._added_columns_by_table()
        offenders: list[str] = []
        for table, columns in added.items():
            if table not in Base.metadata.tables:
                continue
            for column in columns:
                if column not in Base.metadata.tables[table].columns:
                    offenders.append(f"{table}.{column}（模型里没有这一列）")
                    continue
                info = {
                    row[1]: row
                    for row in sqlite3.connect(engine.url.database).execute(f'PRAGMA table_info("{table}")')
                }.get(column)
                if info is None:
                    continue
                _cid, _name, _type, notnull, dflt, _pk = info
                if notnull and dflt is None:
                    offenders.append(f"{table}.{column}（NOT NULL 且无默认值）")
        assert not offenders, "这些新列在新建库上挡不住旧代码的写入：" + "；".join(offenders)
    finally:
        engine.dispose()


@sqlite_only
def test_旧代码插入不会被新列挡住(tmp_path):
    """用"只写旧列"的 INSERT 打一遍最关键的几张表。"""
    engine, _path = _fresh_engine(tmp_path)
    try:
        added = migrate_drill._added_columns_by_table()
        checked = 0
        for table in ("agent_run", "alert_event", "prompt_snapshot", "listing", "app_file"):
            if table not in added:
                continue
            result = migrate_drill._insert_row(engine, table, skip=set(added[table]))
            assert result["ok"], f"{table} 被新列挡住了：{result}"
            assert result.get("blocked_by_new_columns") in (None, [])
            checked += 1
        assert checked >= 4, "关键表没覆盖到，用例失去意义"
    finally:
        engine.dispose()


@sqlite_only
def test_NOT_NULL新列会被识别为回滚障碍(tmp_path):
    """反向验证：真有不兼容的列时，判据必须报警，不能一律放行。

    没有这条，"全部通过"可能只是判据根本没在看。
    """
    path = tmp_path / "probe.db"
    engine = create_engine("sqlite:///" + path.as_posix(), future=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE block_probe (id VARCHAR(32) PRIMARY KEY, extra VARCHAR(8) NOT NULL)"))
        result = migrate_drill._insert_row(engine, "block_probe", skip={"extra"})
        assert not result["ok"], "新列 NOT NULL 没写值却通过了，判据失效"
        assert result["blocked_by_new_columns"] == ["extra"]
    finally:
        engine.dispose()

    # 同样的表加上库级默认值之后，应当放行——这正是不给默认值就会出事的地方
    engine = create_engine("sqlite:///" + path.as_posix(), future=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE block_probe RENAME TO block_probe_old"))
            conn.execute(
                text("CREATE TABLE block_probe (id VARCHAR(32) PRIMARY KEY, extra VARCHAR(8) NOT NULL DEFAULT 'x')")
            )
        assert migrate_drill._insert_row(engine, "block_probe", skip={"extra"})["ok"]
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 性质 2：退库能干净退回去
# ---------------------------------------------------------------------------


@sqlite_only
def test_恢复前的退路包含WAL里的最新数据(tmp_path):
    """恢复前那份"退路"必须自己也是完整的。

    它在生产上的唯一用途是"恢复错了拿回来"。如果它用 shutil.copy2 复制，
    WAL 里已提交的事务就丢了——而那种"少了最近几分钟"的库，恰恰是出事时
    最不该出现在手里的东西。
    """
    source = tmp_path / "wal.db"
    conn = sqlite3.connect(source)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t (name) VALUES ('只在 WAL 里的一行')")
    conn.commit()

    safety = tmp_path / "safety.db"
    backup_script._snapshot_db(source, safety)
    conn.close()

    rows = sqlite3.connect(safety).execute("SELECT COUNT(*) FROM t").fetchone()[0]
    assert rows == 1, "退路少了 WAL 里的事务"


@sqlite_only
def test_恢复不会留下上一个库的wal内容(tmp_path):
    """恢复后残留的 -wal/-shm 不能带任何事务。

    判据是"内容为空"而不是"文件不存在"：删除在部分环境里会被拦（本机就有一个
    把 unlink 转成移入回收站的垫子），而 0 字节的 -wal 与没有 -wal 等价。
    真正危险的是"文件还在、里面还是上一个库的事务"——下次连接会被回放，
    得到恢复了一半的混合状态。
    """
    out = tmp_path / "backups"
    out.mkdir()
    live = tmp_path / "live.db"

    archive = tmp_path / "wh-20260101-000000.db"
    src = sqlite3.connect(archive)
    src.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    src.execute("INSERT INTO t (v) VALUES ('备份里的行')")
    src.commit()
    src.close()

    live.write_bytes(archive.read_bytes())
    stale = [live.with_name(live.name + suffix) for suffix in ("-wal", "-shm")]
    for path in stale:
        # 模拟"上一个库"留下的、带着内容的 WAL
        path.write_bytes(b"stale-wal-content" * 8)

    backup_script.restore(archive, out, target=live)

    leftovers = [f"{path.name}={path.stat().st_size}B" for path in stale if path.exists() and path.stat().st_size]
    assert not leftovers, "恢复后残留了上一个库的 WAL 内容：" + "，".join(leftovers)

    # 内容确实来自备份，且没有被回放搅乱
    assert sqlite3.connect(live).execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


@sqlite_only
def test_回滚演练在旧库上能跑通(tmp_path):
    """端到端：拿一个"上一版形状"的库，走完 上线 → 只退代码 → 退库 → 再上线。

    源库只造两张表，不搬全量 schema：演练要证明的是流程与判据，不是数据量。
    create_all 会把其余表补成空表，与真实上线时一样。
    """
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(
        """
        CREATE TABLE alert_event (
            id VARCHAR(32) PRIMARY KEY,
            alert_no VARCHAR(48) NOT NULL UNIQUE,
            code VARCHAR(48) NOT NULL,
            title VARCHAR(200) NOT NULL,
            created_at DATETIME NOT NULL
        );
        CREATE TABLE prompt_snapshot (
            id VARCHAR(32) PRIMARY KEY,
            agent VARCHAR(32) NOT NULL,
            version VARCHAR(16) NOT NULL,
            digest VARCHAR(16) NOT NULL,
            text TEXT NOT NULL,
            size INTEGER NOT NULL,
            path VARCHAR(255) NOT NULL,
            origin VARCHAR(16) NOT NULL,
            first_seen_at DATETIME NOT NULL,
            last_seen_at DATETIME NOT NULL
        );
        CREATE TABLE schema_migration (
            id VARCHAR(32) PRIMARY KEY,
            version VARCHAR(32) NOT NULL,
            description VARCHAR(200) NOT NULL,
            applied_at DATETIME NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    result = subprocess.run(
        [sys.executable, "scripts/migrate_drill.py", "--rollback", "--source", str(old)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output[-2000:]
    assert "结论：通过" in output, output[-2000:]
    # 两条路都要真的走过，不能只跑了一半就报通过
    assert "rollback_a_code_only" in output and "rollback_b_database" in output
    assert "alert_event.notified_at" in output


@sqlite_only
def test_最新schema的库会明确说没有可回滚的迁移(tmp_path):
    """在已经是最新版本的库上跑，应当拒绝而不是报"不通过"。

    这两种结果差别很大：一种是"没东西可演"，一种是"回滚有风险"。
    混在一起会让人以为回滚不可用。
    """
    engine, path = _fresh_engine(tmp_path)
    engine.dispose()

    result = subprocess.run(
        [sys.executable, "scripts/migrate_drill.py", "--rollback", "--source", str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 2
    assert "没有可回滚的迁移" in result.stdout
