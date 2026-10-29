"""初始化数据库结构（幂等）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    boot(seed_if_empty=False)
    from core.config import get_settings
    from core.db.migrate import apply_migrations
    from core.db.session import get_engine, get_session

    with get_session() as session:
        report = apply_migrations(get_engine(), session)

    print(f"数据库结构已就绪（{len(__import__('core.db.models', fromlist=['Base']).Base.metadata.tables)} 张表 + 视图）")
    print(f"schema 版本记录：{get_settings().database_url}")
    if report["applied"]:
        print(f"本次补列：{', '.join(report['applied'])}")
    if report.get("backfilled"):
        print(f"回填历史行：{report['backfilled']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
