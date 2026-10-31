"""装载演示数据集（默认 sku_a_v1 + sku_b_v1）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.clock import DbClock  # noqa: E402
from core.db.session import get_session  # noqa: E402
from mock.world import loader  # noqa: E402
from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="all", help="逗号分隔，all 表示 mock/datasets 下全部")
    parser.add_argument("--keep-faults", action="store_true", default=True)
    args = parser.parse_args()
    boot()
    names = loader.available_datasets() if args.dataset == "all" else [item.strip() for item in args.dataset.split(",") if item.strip()]
    with get_session() as session:
        result = loader.seed(session, DbClock(session), datasets=names)
        session.commit()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
