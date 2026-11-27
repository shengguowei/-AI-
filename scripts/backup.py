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

两种方言走两条路：
- SQLite 用 `Connection.backup()` 做一致性快照，产物是 .db；
- PostgreSQL 用 `pg_dump -Fc`（自定义格式，可选择性恢复），产物是 .dump。
  密码只通过 PGPASSWORD 环境变量传递，绝不拼进命令行——命令行在 ps 里人人可见。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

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
        raise SystemExit(f"db_path() 只适用于 SQLite，当前方言：{url.split(':', 1)[0]}")
    raw = url.split("///", 1)[-1]
    path = Path(raw)
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


def is_pg() -> bool:
    return get_settings().database_url.startswith(("postgresql", "postgres"))


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


# ---------------------------------------------------------------------------
# PostgreSQL：pg_dump / pg_restore
# ---------------------------------------------------------------------------


def pg_tool(name: str) -> list[str]:
    """pg 工具命令。允许用环境变量加前缀，支持容器里执行而文件留在宿主机。

    生产机上 pg_dump 常在数据库容器里而不在 API 容器里。允许写成
    `WH_PG_DUMP_BIN="docker exec -i wh-pg-1 pg_dump"`，归档通过 stdin/stdout 过管道，
    密码仍只走 PGPASSWORD 环境变量。
    """
    raw = os.getenv(f"WH_{name.upper()}_BIN", "").strip()
    return shlex.split(raw) if raw else [name]


def pg_dsn(url: str | None = None) -> tuple[list[str], dict[str, str]]:
    """把 SQLAlchemy URL 拆成 pg 命令行参数与环境变量。

    返回 (args, env)：密码只放进 env 的 PGPASSWORD，不进 args。
    `psycopg` / `psycopg2` 这类 driver 后缀要剥掉，pg_dump 不认。
    """
    url = url or get_settings().database_url
    parts = urlsplit(url)
    scheme = parts.scheme.split("+", 1)[0]
    if scheme not in ("postgresql", "postgres"):
        raise SystemExit(f"不是 PostgreSQL URL：{scheme}")

    # 容器前缀模式下，DATABASE_URL 里的 host/port 是给宿主机看的（例如 15432），
    # 容器内要连自己的 5432。允许显式覆盖，避免把"容器里的地址"硬编码进脚本。
    host = os.getenv("WH_PG_CONTAINER_HOST", "").strip() or (parts.hostname or "127.0.0.1")
    port = os.getenv("WH_PG_CONTAINER_PORT", "").strip() or str(parts.port or 5432)
    args = [
        "--host=" + host,
        "--port=" + port,
        "--username=" + unquote(parts.username or "postgres"),
        "--dbname=" + (parts.path.lstrip("/") or "postgres"),
    ]
    env = dict(os.environ)
    password = unquote(parts.password or "")
    if password:
        env["PGPASSWORD"] = password
    else:
        # 别让上一次备份留在环境变量里的密码串到这里：那样连的是旧凭据却不报错。
        env.pop("PGPASSWORD", None)
    return args, env


def _pg_run(command: list[str], env: dict[str, str], *, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """跑 pg 工具。归档走 stdin/stdout 二进制管道，不依赖容器与宿主机共享路径。"""
    try:
        return subprocess.run(
            command,
            env=env,
            check=False,
            input=stdin,
            capture_output=True,
            timeout=1800,
        )
    except FileNotFoundError:
        raise SystemExit(f"找不到命令 {command[0]}：请安装 postgresql-client 或配置 WH_PG_*_BIN") from None
    except subprocess.TimeoutExpired:
        raise SystemExit(f"命令超时（30 分钟）：{' '.join(command[:2])}…") from None


def pg_available() -> bool:
    """pg_dump / pg_restore 是否可用（本机 PATH 或容器命令前缀）。"""
    dump_ok = shutil.which(pg_tool("pg_dump")[0]) is not None
    restore_ok = shutil.which(pg_tool("pg_restore")[0]) is not None
    return dump_ok and restore_ok


def _pg_inspect(path: Path) -> dict:
    """用 `pg_restore -l` 读归档目录表；文件截断/格式错会得到非 0 退出码。"""
    if not path.exists():
        return {"integrity": "文件不存在", "ok": False, "rows": {}, "toc_entries": 0}
    args, env = pg_dsn()
    # `pg_restore -l -` 不认 stdin（实测报 "could not open input file"）。
    # 本机模式直接传路径；容器前缀模式先把归档从 stdin 写进容器内临时文件再列目录，
    # 这样宿主机与容器不共享数据卷也能校验。
    raw_tool = os.getenv("WH_PG_RESTORE_BIN", "").strip()
    if raw_tool:
        # docker exec -i <c> sh -c '...'：把末尾的 pg_restore 换成 sh，保留前缀，
        # 否则 `pg_restore -l -` 在这种模式下不认 stdin（实测报 could not open input file）。
        list_cmd = [*shlex.split(raw_tool)[:-1], "sh", "-c", "cat > /tmp/_wh_list.dump && pg_restore -l /tmp/_wh_list.dump"]
    else:
        list_cmd = [*pg_tool("pg_restore"), "-l", str(path)]
    result = _pg_run(list_cmd, env, stdin=None if not raw_tool else path.read_bytes())
    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", "replace").strip()[:200]
        return {"integrity": f"归档不可读：{err}", "ok": False, "rows": {}, "toc_entries": 0}
    entries = [line for line in (result.stdout or b"").decode("utf-8", "replace").splitlines() if line.strip()]
    tables = [line for line in entries if " TABLE " in line]
    missing = [name for name in KEY_TABLES if not any(name in line for line in tables)]
    return {
        "integrity": "ok" if not missing else f"缺关键表：{', '.join(missing)}",
        "ok": not missing,
        "rows": {},  # 行数在备份时从源库取，归档本身不提供计数
        "toc_entries": len(entries),
    }


def pg_backup(out_dir: Path, keep: int) -> Path:
    args, env = pg_dsn()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"wh-{stamp()}.dump"
    result = _pg_run([*pg_tool("pg_dump"), "-Fc", "--no-owner", "--no-privileges", *args], env)
    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", "replace").strip()[:300]
        raise SystemExit(f"pg_dump 失败：{err}")
    if not result.stdout:
        raise SystemExit("pg_dump 没有输出归档，拒绝生成空备份")
    target.write_bytes(result.stdout)

    # 行数从源库取：归档目录表只能证明文件完整，不能证明业务数据非空。
    rows: dict[str, int | None] = {}
    from sqlalchemy import create_engine, text

    engine = create_engine(get_settings().database_url, future=True)
    try:
        with engine.connect() as conn:
            for table in KEY_TABLES:
                try:
                    rows[table] = int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one())  # noqa: S608
                except Exception:  # noqa: BLE001 - 老库缺表要显式留 None，不能假装为 0
                    rows[table] = None
    finally:
        engine.dispose()

    info = _pg_inspect(target)
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "source": args[-1].split("=", 1)[-1],
        "dialect": "postgresql",
        "size_bytes": target.stat().st_size,
        "sha256": _digest(target),
        **info,
        "rows": rows,
    }
    target.with_suffix(".json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"备份完成：{target}")
    print(f"  大小 {manifest['size_bytes'] / 1024:.0f} KB   sha256 {manifest['sha256'][:16]}…")
    print(f"  归档条目 {info['toc_entries']}   完整性 {info['integrity']}")
    print("  行数：" + "  ".join(f"{name}={'缺失' if count is None else count}" for name, count in rows.items()))
    if not info["ok"]:
        raise SystemExit("备份归档校验未通过，已保留现场，请勿用于恢复")
    _prune(out_dir, keep)
    return target


# pg_dump 17 起会在归档头部无条件写 `SET transaction_timeout = 0;`。PG16 及更早的服务端
# 不认识这个 GUC，pg_restore 执行到它就报错并返回非零——而「新客户端 + 老服务端」恰恰是
# 常态：新机器上 apt 装的 pg_dump 一定比生产库的服务端新。归档本身没问题，不能因此判死。
_UNSUPPORTED_GUC = re.compile(r'unrecognized configuration parameter "([A-Za-z0-9_]+)"')

_RESTORE_FLAGS = ("--clean", "--if-exists", "--no-owner", "--no-privileges")


def _toc_without_unsupported(path: Path, env: dict[str, str], params: set[str]) -> Path | None:
    """把 TOC 里目标库不认识的 SET 条目剔掉，返回过滤后的目录表文件。

    只动 SET 条目：那是 pg_restore 自己的会话设置，删掉不影响数据。
    其余条目一行不碰——宁可恢复失败，也不能悄悄少恢复一张表。
    """
    listed = _pg_run([*pg_tool("pg_restore"), "--list"], env, stdin=path.read_bytes())
    if listed.returncode != 0:
        return None
    kept: list[str] = []
    dropped = 0
    for line in listed.stdout.decode("utf-8", "replace").splitlines():
        match = re.search(r"\bSET\s+([A-Za-z0-9_]+)\s*=", line)
        if match and match.group(1) in params:
            dropped += 1
            continue
        kept.append(line)
    if dropped == 0:
        return None
    out = path.parent / f".{path.stem}.toc.list"
    out.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return out


def pg_restore_archive(path: Path, out_dir: Path) -> None:
    args, env = pg_dsn()
    info = _pg_inspect(path)
    if not info["ok"]:
        raise SystemExit("备份归档本身不完整，拒绝恢复")

    # 恢复前先给当前库留一份退路——pg_restore --clean 会删表，错了没有第二次机会。
    safety = pg_backup(out_dir / "pre-restore", keep=3)
    print(f"当前库已另存：{safety}")

    archive = path.read_bytes()
    command = [*pg_tool("pg_restore"), *_RESTORE_FLAGS]
    result = _pg_run([*command, *args], env, stdin=archive)
    if result.returncode != 0:
        # 截断到 300 字符会正好砍在「could not execute query:」之后，
        # 把真正出错的那条 SQL 丢掉；留 1200 字符够装下语句本身。
        err = (result.stderr or b"").decode("utf-8", "replace").strip()
        params = set(_UNSUPPORTED_GUC.findall(err))
        toc = _toc_without_unsupported(path, env, params) if params else None
        if toc is None:
            raise SystemExit(f"pg_restore 失败：{err[:1200]}")
        print(f"目标库不认识 {', '.join(sorted(params))}（客户端比服务端新），剔除该 SET 后重试")
        result = _pg_run([*command, "--list", str(toc), *args], env, stdin=archive)
        toc.unlink(missing_ok=True)
        if result.returncode != 0:
            err2 = (result.stderr or b"").decode("utf-8", "replace").strip()
            raise SystemExit(f"pg_restore 失败（已剔除 {', '.join(sorted(params))}）：{err2[:1200]}")
    print(f"已恢复：{path.name} → {args[-1]}")
    print(f"  归档条目 {info['toc_entries']}")


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _snapshot_db(source: Path, target: Path) -> None:
    """一致性快照：WAL 里已提交但没落盘的事务也会被带上。

    抽出来是因为有两个地方要用，而**只在一个地方用对等于没用**：
    备份用它、恢复前留退路也用它。后者曾经写成 shutil.copy2，于是"退路"
    少了最近几分钟的数据——偏偏它是出事时唯一的退路。
    """
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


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
    if is_pg():
        return pg_backup(out_dir, keep)
    source = db_path()
    if not source.exists():
        raise SystemExit(f"数据库不存在：{source}（先 make migrate && make seed）")

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"wh-{stamp()}.db"

    # 一致性快照：WAL 里未落盘的事务也会被带上
    _snapshot_db(source, target)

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
    """只清理本脚本自己产出的 wh-YYYYmmdd-HHMMSS.{db,dump}，不碰目录里其它文件。"""
    if keep <= 0:
        return
    files = sorted([*out_dir.glob("wh-[0-9]*-[0-9]*.db"), *out_dir.glob("wh-[0-9]*-[0-9]*.dump")])
    for old in files[:-keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
        print(f"  已清理旧备份 {old.name}")


def list_backups(out_dir: Path) -> None:
    files = sorted([*out_dir.glob("wh-[0-9]*-[0-9]*.db"), *out_dir.glob("wh-[0-9]*-[0-9]*.dump")])
    if not files:
        print(f"{out_dir} 下没有备份")
        return
    for path in files:
        meta_file = path.with_suffix(".json")
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
        print(
            f"{path.name}  {path.stat().st_size / 1024:>7.0f} KB  "
            f"方言 {meta.get('dialect', 'sqlite')}  "
            f"快照 {meta.get('snapshot_version') or '-'}  "
            f"运行数 {meta.get('rows', {}).get('agent_run', '?')}"
        )


def verify(path: Path) -> None:
    if not path.exists():
        raise SystemExit(f"文件不存在：{path}")
    info = _pg_inspect(path) if path.suffix == ".dump" else _inspect(path)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not info["ok"]:
        raise SystemExit("校验未通过")


def restore(path: Path, out_dir: Path, target: Path | None = None) -> None:
    """把备份恢复到 target（默认当前库）。

    target 可指定是给演练与测试用的：`migrate_drill.py --rollback` 要在副本上走一遍
    真实的恢复流程，如果它自己抄一遍"checkpoint + 复制"，那演练验证的就不是生产用的
    这段代码了——回滚路径恰恰是最不能"另写一份"的地方。
    """
    if not path.exists():
        raise SystemExit(f"文件不存在：{path}")
    if path.suffix == ".dump":
        pg_restore_archive(path, out_dir)
        return
    info = _inspect(path)
    if not info["ok"]:
        raise SystemExit("备份文件本身不完整，拒绝恢复")

    target = target or db_path()
    safety_dir = out_dir / "pre-restore"
    safety_dir.mkdir(parents=True, exist_ok=True)
    stamp_now = stamp()
    if target.exists():
        # 恢复前先留退路：恢复错了还能退回来。
        # 必须用 backup API 而不是 shutil.copy2：当前库如果是 WAL 模式，最近几分钟
        # 已提交的事务还在 -wal 里，copy2 只复制主文件，得到的"退路"少一截——
        # 而这份退路唯一的用途就是"恢复错了拿回来"，它自己不全等于没有退路。
        safety = safety_dir / f"wh-{stamp_now}.db"
        _snapshot_db(target, safety)
        print(f"当前库已另存：{safety}")

    # 关键一步：先把当前库的 WAL 合并回主库并清空，再切成 DELETE 日志模式。
    #
    # 为什么要切模式，而不是删文件：切到 DELETE 时 SQLite 会自己把 -wal/-shm
    # 合并进主库并删除这两个文件。手工 unlink 在 Windows 上经常失败（本机实测
    # 截断被映射的 -shm 报 Errno 22），而残留的 -shm 属于"另一个库"——
    # 下次连接时 `PRAGMA journal_mode=WAL` 会直接报 database is locked，
    # 现象是"恢复完服务起不来"。让 SQLite 收尾比跟文件系统较劲可靠。
    if target.exists():
        conn = sqlite3.connect(target)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            conn.close()

    shutil.copy2(path, target)
    # 兜底：主库被换掉之后，任何还留着的 -wal/-shm 都属于"上一个库"。
    # 正常情况下上一步切 DELETE 已经把它们删了；但若目标库本来就不是 WAL 模式，
    # 切模式是空操作，残留文件会原地不动。0 字节的 -wal 等价于"没有 WAL"，
    # 比留着一段属于别的库的事务日志安全得多。
    for suffix in ("-wal", "-shm"):
        stale = target.with_name(target.name + suffix)
        if not stale.exists():
            continue
        try:
            stale.write_bytes(b"")
        except OSError as exc:
            print(f"  ⚠ 残留文件 {stale.name} 未能清空（{exc}），请确认没有进程占用该库")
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
