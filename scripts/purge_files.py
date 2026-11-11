"""附件物理清理：按保留期销毁已软删的字节，回收孤儿文件。

为什么是脚本而不是纯接口：清理要遍历整个附件目录（rglob），放到请求里会让
某一个人的下载卡在一次全盘扫描上。运维按 cron 跑，人只在需要核对时用接口 dry-run。

用法：
    python scripts/purge_files.py                    # 只看不动（默认 dry-run）
    python scripts/purge_files.py --apply            # 真的删
    python scripts/purge_files.py --apply --days 90  # 覆盖保留期
    python scripts/purge_files.py --apply --orphans  # 连同孤儿文件一起删

建议 cron：`30 3 * * * cd /app && python scripts/purge_files.py --apply --orphans`
——放在凌晨三点半，是因为清理要抢写锁；白天跑会和业务写入互相等。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.db.session import get_session  # noqa: E402
from core.storage import LocalFileStore, purge_expired  # noqa: E402
from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="附件物理清理")
    parser.add_argument("--apply", action="store_true", help="真的删；不加就是 dry-run")
    parser.add_argument("--days", type=int, default=None, help="保留期天数（默认取 FILE_RETENTION_DAYS）")
    parser.add_argument("--orphans", action="store_true", help="连同磁盘上没有库记录的孤儿文件一起删")
    args = parser.parse_args()

    boot()
    settings = get_settings()
    days = settings.file_retention_days if args.days is None else args.days
    store = LocalFileStore(settings.files_dir, max_bytes=settings.upload_max_bytes)

    with get_session() as session:
        report = purge_expired(
            session,
            store,
            retention_days=days,
            dry_run=not args.apply,
            include_orphans=args.orphans,
        )
        if args.apply:
            session.commit()

    payload = report.summary()
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if not args.apply:
        print("\n（dry-run：没有删除任何文件。确认无误后加 --apply）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
