"""不变量检查：任何一条不通过都不允许继续演示。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db.session import get_session  # noqa: E402
from mock.world import invariants  # noqa: E402
from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    boot(seed_if_empty=True)
    with get_session() as session:
        results = invariants.check_all(session)
    for item in results:
        flag = "PASS" if item["ok"] else "FAIL"
        print(f"[{flag}] {item['code']} {item['name']} {'' if item['ok'] else item['detail']}")
    ok = all(item["ok"] for item in results)
    print(json.dumps({"all_ok": ok}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
