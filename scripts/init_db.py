"""初始化数据库结构（幂等）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    boot(seed_if_empty=False)
    print("数据库结构已就绪（31 张表 + batch_segment + v_inventory_position）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
