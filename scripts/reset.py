"""清库并重新装载（可指定数据集），同时把时钟拨回数据集起点。"""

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
    parser.add_argument("--no-faults", action="store_true")
    args = parser.parse_args()
    boot()
    names = loader.available_datasets() if args.dataset == "all" else [args.dataset]
    with get_session() as session:
        result = loader.reset(session, DbClock(session), datasets=names, keep_faults=not args.no_faults)
        session.commit()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
