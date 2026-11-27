"""PG 备份的可恢复性验收。

不看 "pg_dump 退出码 0" 就宣布成功——那只能证明命令跑完了。
真实流程：备份 → 校验归档 → 篡改线上库 → 恢复 → 行数回到备份时的值。
没有 PG 容器或 pg_dump 时整体跳过，而不是伪造一个 pass。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup as backup_script  # noqa: E402

PG_URL = os.getenv("WH_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not PG_URL.startswith(("postgresql", "postgres")) or not backup_script.pg_available(),
    reason="需要 PG 测试容器与 postgresql-client",
)


def test_pg_dsn_keeps_password_out_of_args(monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "旧密码")
    args, env = backup_script.pg_dsn("postgresql+psycopg://wh:s3cr3t@db.internal:5544/wh_test")
    assert "--host=db.internal" in args
    assert "--port=5544" in args
    assert "--dbname=wh_test" in args
    assert "--username=wh" in args
    assert env["PGPASSWORD"] == "s3cr3t", "密码没进环境变量"
    assert not any("s3cr3t" in arg for arg in args), "密码进了命令行，ps 里人人可见"

    # 连接串没写密码时，不能让外部环境里的旧密码串到这里
    _, env2 = backup_script.pg_dsn("postgresql://wh@db.internal/wh_test")
    assert "PGPASSWORD" not in env2


def test_pg_backup_verify_restore_roundtrip(tmp_path):
    """备份 → 校验 → 改库 → 恢复 → 数据回来。"""
    from sqlalchemy import create_engine, text

    out = tmp_path / "backups"
    target = backup_script.backup(out, keep=7)
    assert target.suffix == ".dump"
    assert target.stat().st_size > 0

    info = backup_script._pg_inspect(target)
    assert info["ok"], info
    assert info["toc_entries"] > 10, "归档目录表过短，可能是半个 dump"

    manifest = json.loads(target.with_suffix(".json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == backup_script._digest(target)
    assert manifest["dialect"] == "postgresql"

    engine = create_engine(PG_URL, future=True)
    with engine.begin() as conn:
        before = int(conn.execute(text("SELECT COUNT(*) FROM warehouse")).scalar_one())
        # 制造一次「误删」：恢复后必须回到 before
        conn.execute(text("DELETE FROM warehouse"))
    engine.dispose()

    with engine.begin() as conn:
        assert int(conn.execute(text("SELECT COUNT(*) FROM warehouse")).scalar_one()) == 0
    engine.dispose()

    backup_script.pg_restore_archive(target, out)

    engine = create_engine(PG_URL, future=True)
    with engine.connect() as conn:
        after = int(conn.execute(text("SELECT COUNT(*) FROM warehouse")).scalar_one())
    engine.dispose()
    assert after == before, f"恢复后 warehouse {after} 行，备份时是 {before} 行"


def test_corrupt_dump_is_rejected(tmp_path):
    bad = tmp_path / "wh-20260101-000000.dump"
    bad.write_bytes(b"not a pg custom dump")
    info = backup_script._pg_inspect(bad)
    assert not info["ok"]
    with pytest.raises(SystemExit):
        backup_script.verify(bad)
