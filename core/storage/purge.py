"""附件物理清理：把"软删且已过保留期"的字节真正删掉，并回收孤儿文件。

**为什么必须单独做一个动作，而不是删除时就删盘**：
删除请求可能被重放、可能是误操作，而磁盘删除不可逆。库里留行 + 过保留期再清，
才留出了"发现删错了还能恢复"的窗口。保留期默认 180 天（见 `Settings.file_retention_days`）。

**为什么清理后不删库里的行**：行本身就是证据——谁在什么时候传了什么、
有多大、sha256 是多少、谁删的。字节没了，事实还在。所以这里是
「删盘 + 打 `purged_at` 戳」，之后下载返回 410 而不是 404：
410 说的是"这份附件曾经存在，已按保留策略销毁"，404 说的是"你找错了"。

**孤儿文件**：磁盘上有、库里没有。来源是上传写完盘但事务回滚（进程被杀、
后面某一环抛异常），以及本模块上一轮清到一半中断。它们永远不会被任何页面
引用，只会在磁盘上慢慢堆积，所以要能被扫出来。默认只报告不删——
"库里没记录"也可能是备份恢复顺序不对，先看清楚再动手。

本模块只做数据动作，不做调度：定时任务交给 `scripts/purge_files.py`（配 cron）。
放在请求里做全盘扫描，会把一个用户的下载卡在一次 rglob 上。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import AppFile
from core.storage.store import LocalFileStore


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


@dataclass
class PurgeReport:
    dry_run: bool
    retention_days: int
    cutoff: str
    candidates: int = 0
    purged: int = 0
    missing_on_disk: int = 0
    freed_bytes: int = 0
    orphans: list[dict[str, Any]] = field(default_factory=list)
    stale_temp: list[str] = field(default_factory=list)
    details: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "retention_days": self.retention_days,
            "cutoff": self.cutoff,
            "candidates": self.candidates,
            "purged": self.purged,
            "missing_on_disk": self.missing_on_disk,
            "freed_bytes": self.freed_bytes,
            "orphan_count": len(self.orphans),
            "orphans": self.orphans[:20],
            "stale_temp": self.stale_temp[:20],
            "details": self.details[:50],
        }


def find_orphans(session: Session, store: LocalFileStore) -> tuple[list[dict[str, Any]], list[str]]:
    """扫出磁盘上不在库里的文件，以及上传中断留下的 `.part` 临时文件。"""
    known = {
        row
        for row in session.execute(select(AppFile.storage_path)).scalars().all()
        if row
    }
    orphans: list[dict[str, Any]] = []
    stale_temp: list[str] = []
    root = store.root
    if not root.exists():
        return orphans, stale_temp
    for item in root.rglob("*"):
        if not item.is_file():
            continue
        relative = item.relative_to(root).as_posix()
        if relative.endswith(".part"):
            # 原子写用的是 rename，正常流程不会留下 .part；留下就是上次被打断了
            stale_temp.append(relative)
            continue
        if relative in known:
            continue
        orphans.append({"path": relative, "bytes": item.stat().st_size})
    return orphans, stale_temp


def purge_expired(
    session: Session,
    store: LocalFileStore,
    retention_days: int,
    now: datetime | None = None,
    dry_run: bool = True,
    include_orphans: bool = False,
) -> PurgeReport:
    """清理超过保留期的软删附件。

    `dry_run=True` 是默认值：这个函数会在运维脚本里无人值守地跑，
    默认"只看不动"，要真删必须显式传 False。写反一次的代价是数据永久丢失。
    """
    now = _aware(now) or datetime.now(UTC)
    cutoff = now - timedelta(days=max(retention_days, 0))
    report = PurgeReport(dry_run=dry_run, retention_days=retention_days, cutoff=cutoff.isoformat())

    stmt = select(AppFile).where(
        AppFile.deleted_at.is_not(None),
        AppFile.deleted_at <= cutoff,
        AppFile.purged_at.is_(None),
    )
    rows = session.execute(stmt).scalars().all()
    report.candidates = len(rows)
    for row in rows:
        size = int(row.size_bytes or 0)
        path_exists = True
        try:
            target = store.path(row.storage_path)
        except Exception:  # noqa: BLE001 — 文件不在盘上不算错误，补个戳就是了
            path_exists = False
            target = None
        if not path_exists:
            report.missing_on_disk += 1
        if not dry_run:
            if target is not None:
                target.unlink(missing_ok=True)
            row.purged_at = now
            report.purged += 1
        report.freed_bytes += size
        report.details.append(
            {
                "file_no": row.file_no,
                "filename": row.filename,
                "bytes": size,
                "deleted_at": _aware(row.deleted_at).isoformat() if row.deleted_at else None,
                "on_disk": path_exists,
            }
        )

    orphans, stale_temp = find_orphans(session, store)
    report.orphans = orphans
    report.stale_temp = stale_temp
    if not dry_run:
        if include_orphans:
            for item in orphans:
                (store.root / item["path"]).unlink(missing_ok=True)
            report.orphans = []
        for relative in stale_temp:
            (store.root / relative).unlink(missing_ok=True)
        report.stale_temp = []
        session.flush()
    return report
