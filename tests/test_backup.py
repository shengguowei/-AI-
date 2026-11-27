"""备份 / 恢复的可恢复性验收。

备份脚本最容易「看起来成功」：文件生成了、大小不为 0、命令退出码 0，
但打开一看是空的或半个库。这里不看退出码，只打开副本数行数。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup as backup_script  # noqa: E402

# SQLite 的热备份测试用 backup API + WAL checkpoint，对 PG 不成立：
# PG 走 pg_dump -Fc，那是另一套流程，单独在 test_pg_backup.py 里验。
# 只跳过 SQLite 专属用例，不让整个文件在 PG job 里消失。
sqlite_only = pytest.mark.skipif(
    not str(backup_script.get_settings().database_url).startswith("sqlite"),
    reason="SQLite 热备份专属",
)


@sqlite_only
def test_backup_is_readable_and_manifest_is_honest(tmp_path):
    out = tmp_path / "backups"
    target = backup_script.backup(out, keep=7)

    assert target.exists() and target.stat().st_size > 0
    info = backup_script._inspect(target)
    assert info["ok"], info
    # 关键业务表必须能数出行数，缺表说明表名清单又写错了
    assert all(count is not None for count in info["rows"].values()), info["rows"]
    assert info["rows"]["warehouse"] > 0

    manifest = json.loads(target.with_suffix(".json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == backup_script._digest(target)
    assert manifest["snapshot_version"]


@sqlite_only
def test_backup_does_not_touch_other_files(tmp_path):
    """清理旧备份时只删自己产出的文件，别人放进来的东西不能碰。"""
    out = tmp_path / "backups"
    out.mkdir()
    keep_me = out / "notes.txt"
    keep_me.write_text("人为放的文件", encoding="utf-8")

    backup_script.backup(out, keep=1)
    backup_script.backup(out, keep=1)

    assert keep_me.exists(), "清理逻辑误删了非备份文件"
    assert len(list(out.glob("wh-[0-9]*-[0-9]*.db"))) == 1


@sqlite_only
def test_corrupted_backup_is_rejected(tmp_path):
    """坏文件必须被拒，不能拿它去覆盖线上库。"""
    bad = tmp_path / "wh-20260101-000000.db"
    bad.write_bytes(b"not a database at all")

    info = backup_script._inspect(bad)
    assert not info["ok"]

    with pytest.raises(SystemExit):
        backup_script.restore(bad, tmp_path / "backups")


@sqlite_only
def test_restore_refuses_without_confirmation(tmp_path, monkeypatch):
    """--yes 是硬门槛：恢复会覆盖线上库，不能靠人记得。"""
    monkeypatch.setattr(sys, "argv", ["backup.py", "--restore", str(tmp_path / "x.db")])
    with pytest.raises(SystemExit) as exc:
        backup_script.main()
    assert "--yes" in str(exc.value)


@sqlite_only
def test_sqlite_backup_reads_through_wal(tmp_path):
    """WAL 里已提交但未落盘的数据必须出现在备份里，否则备份等于丢最近几分钟。"""
    source = tmp_path / "wal.db"
    conn = sqlite3.connect(source)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t (name) VALUES ('未落盘的行')")
    conn.commit()

    target = tmp_path / "copy.db"
    dst = sqlite3.connect(target)
    try:
        conn.backup(dst)
    finally:
        dst.close()
        conn.close()

    rows = sqlite3.connect(target).execute("SELECT COUNT(*) FROM t").fetchone()[0]
    assert rows == 1
