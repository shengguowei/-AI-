"""数据库备份 / 恢复。

为什么要单独写，而不是让人 `cp data/wh.db`：
1. **一致性**：SQLite 开着 WAL 时，主库文件里可能缺最新已提交的事务（还在 -wal 里），
   直接复制会得到一个「看起来正常、其实少了最近几分钟单据」的库。
   官方 `Connection.backup()` 会持锁做一致性快照，这是唯一安全的复制方式。
2. **可验证**：备份完立刻打开副本做 integrity_check 并数一遍关键表，
   否则「备份成功」只是一句 self-report。
3. **可回滚**：恢复前先把当前库另存一份，恢复错了还能退回去。

用法：
    python scripts/backup.py                       # 备份到 data/backups/
    python scripts/backup.py --keep 10             # 只保留最近 10 份
    python scripts/backup.py --list                # 看已有备份
    python scripts/backup.py --verify <file>       # 校验某份备份
    python scripts/backup.py --restore <file> --yes  # 恢复（会先自动备份当前库）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import get_settings  # noqa: E402

# 数这些表就够了：能证明「业务数据在」，而不是空壳
KEY_TABLES = (
    "warehouse",
    "batch",
    "inventory_ledger",
    "inventory_snapshot",
    "agent_run",
    "action_request",
    "approval",
    "discrepancy_case",
    "return_case",
    "output_revision",
)


def db_path() -> Path:
    settings = get_settings()
    url = settings.database_url
    if not url.startswith("sqlite"):
        raise SystemExit(
            f"当前 DATABASE_URL 不是 SQLite（{url.split(':', 1)[0]}），"
            "请用数据库自带的备份工具（mysqldump / pg_dump）。"
        )
    raw = url.split("///", 1)[-1]
    path = Path(raw)
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _inspect(path: Path) -> dict:
    """打开副本做体检：完整性 + 关键表行数 + schema 版本。

    文件不是 SQLite（截断、被覆盖、下错文件）时 sqlite3 会直接抛 DatabaseError，
    不能让调用方吃 traceback：这里统一翻成 ok=False，由上层给一句人话。
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return {"integrity": f"无法打开：{exc}", "ok": False, "rows": {}, "schema_version": None, "snapshot_version": None}
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts: dict[str, int | None] = {}
        for table in KEY_TABLES:
            try:
                counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            except sqlite3.Error:
                # 表不存在就是 None。之前这里写 -1 且打印时过滤掉了，
                # 结果表名写错也看不出来——清单里少了东西必须显式可见。
                counts[table] = None
        schema_version = None
        try:
            row = conn.execute("SELECT version FROM schema_migration ORDER BY applied_at DESC LIMIT 1").fetchone()
            schema_version = row[0] if row else None
        except sqlite3.Error:
            pass
        snapshot = None
        try:
            row = conn.execute(
                "SELECT snapshot_version FROM inventory_snapshot ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            snapshot = row[0] if row else None
        except sqlite3.Error:
            pass
    except sqlite3.DatabaseError as exc:
        return {
            "integrity": f"文件已损坏或不完整：{exc}",
            "ok": False,
            "rows": {},
            "schema_version": None,
            "snapshot_version": None,
        }
    finally:
        conn.close()
    return {
        "integrity": check,
        "ok": check == "ok",
        "rows": counts,
        "schema_version": schema_version,
        "snapshot_version": snapshot,
    }


def backup(out_dir: Path, keep: int) -> Path:
    source = db_path()
    if not source.exists():
        raise SystemExit(f"数据库不存在：{source}（先 make migrate && make seed）")

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"wh-{stamp()}.db"

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        # 一致性快照：WAL 里未落盘的事务也会被带上
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    info = _inspect(target)
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "source": str(source),
        "size_bytes": target.stat().st_size,
        "sha256": _digest(target),
        **info,
    }
    (target.with_suffix(".json")).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"备份完成：{target}")
    print(f"  大小 {manifest['size_bytes'] / 1024:.0f} KB   sha256 {manifest['sha256'][:16]}…")
    print(f"  完整性 {info['integrity']}   schema {info['schema_version']}   快照 {info['snapshot_version']}")
    print(
        "  行数："
        + "  ".join(
            f"{name}={'缺失' if count is None else count}" for name, count in info["rows"].items()
        )
    )
    if any(count is None for count in info["rows"].values()):
        print("  ⚠ 有表不存在：备份可能来自旧 schema，恢复前请先确认版本一致")
    if not info["ok"]:
        raise SystemExit("备份文件完整性检查未通过，已保留现场，请勿用于恢复")

    _prune(out_dir, keep)
    return target


def _prune(out_dir: Path, keep: int) -> None:
    """只清理本脚本自己产出的 wh-YYYYmmdd-HHMMSS.db，不碰目录里其它文件。"""
    if keep <= 0:
        return
    files = sorted(out_dir.glob("wh-[0-9]*-[0-9]*.db"))
    for old in files[:-keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
        print(f"  已清理旧备份 {old.name}")


def list_backups(out_dir: Path) -> None:
    files = sorted(out_dir.glob("wh-[0-9]*-[0-9]*.db"))
    if not files:
        print(f"{out_dir} 下没有备份")
        return
    for path in files:
        meta_file = path.with_suffix(".json")
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
        print(
            f"{path.name}  {path.stat().st_size / 1024:>7.0f} KB  "
            f"快照 {meta.get('snapshot_version') or '-'}  "
            f"运行数 {meta.get('rows', {}).get('agent_run', '?')}"
        )


def verify(path: Path) -> None:
    if not path.exists():
        raise SystemExit(f"文件不存在：{path}")
    info = _inspect(path)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not info["ok"]:
        raise SystemExit("校验未通过")


def restore(path: Path, out_dir: Path) -> None:
    if not path.exists():
        raise SystemExit(f"文件不存在：{path}")
    info = _inspect(path)
    if not info["ok"]:
        raise SystemExit("备份文件本身不完整，拒绝恢复")

    target = db_path()
    safety_dir = out_dir / "pre-restore"
    safety_dir.mkdir(parents=True, exist_ok=True)
    stamp_now = stamp()
    if target.exists():
        # 恢复前先留退路：恢复错了还能退回来
        safety = safety_dir / f"wh-{stamp_now}.db"
        shutil.copy2(target, safety)
        print(f"当前库已另存：{safety}")

    # 关键一步：先把当前库的 WAL 合并回主库并清空。
    # 不清的话，残留的 -wal 会在下次打开新库时被回放到恢复后的数据上，
    # 得到「恢复了一半」的混合状态——比不恢复更难查。
    if target.exists():
        conn = sqlite3.connect(target)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    shutil.copy2(path, target)
    print(f"已恢复：{path.name} → {target}")
    print(f"  快照 {info['snapshot_version']}，agent_run {info['rows'].get('agent_run')} 条")


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="数据库备份 / 恢复")
    parser.add_argument("--out", default=str(settings.data_dir / "backups"), help="备份目录")
    parser.add_argument("--keep", type=int, default=7, help="保留最近 N 份（<=0 表示不清理）")
    parser.add_argument("--list", action="store_true", help="列出已有备份")
    parser.add_argument("--verify", metavar="FILE", help="校验指定备份")
    parser.add_argument("--restore", metavar="FILE", help="恢复指定备份")
    parser.add_argument("--yes", action="store_true", help="恢复时跳过确认")
    args = parser.parse_args()

    out_dir = Path(args.out)
    if args.list:
        list_backups(out_dir)
        return
    if args.verify:
        verify(Path(args.verify))
        return
    if args.restore:
        if not args.yes:
            raise SystemExit("恢复会覆盖当前数据库。确认无误后加 --yes 执行。")
        restore(Path(args.restore), out_dir)
        return
    backup(out_dir, args.keep)


if __name__ == "__main__":
    main()
