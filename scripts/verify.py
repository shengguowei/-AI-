"""DoD 判据：C1–C13 全量验收 + 不变量检查。

一条命令回答"这个 MVP 到底能不能交付"：
  python scripts/verify.py        → 跑全部 14 个场景 + I1–I6 不变量，任一失败即退出码 1

使用独立数据库 data/verify.db，不污染开发库（data/wh.db）。
"""

from __future__ import annotations

import os
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在 import core.config 之前设置，否则 get_settings() 已按默认库地址缓存
VERIFY_DB = ROOT / "data" / "verify.db"
os.environ["DATABASE_URL"] = "sqlite:///" + VERIFY_DB.as_posix()
# 验收脚本走 dev 鉴权：它验的是业务不变量，不是登录流程（登录在 test_auth.py 里单独验）。
# 不设这两个变量的话，默认的 jwt 模式会让每个 HTTP 调用都 401，12 个场景全红——
# 而失败原因看上去像业务问题，实际只是"没带令牌"。
os.environ["AUTH_MODE"] = "dev"
os.environ["WH_ALLOW_DEV_AUTH"] = "1"

from core.db.session import get_session  # noqa: E402
from mock.scenarios import runner  # noqa: E402
from mock.world import invariants  # noqa: E402

EXPECTED_CASES = {
    "C1": "断货缺口",
    "C2": "约束不可行",
    "C3": "幂等",
    "C4": "盘点差异",
    "C5": "不可售禁促销",
    "C6": "调拨不重置计龄",
    "C7": "未质检不计可售",
    "C8": "未审批执行拦截",
    "C9": "LLM 降级",
    "C10": "时间旅行",
    "C11": "证据溯源",
    "C12": "运行回放",
    "C13": "利润归因精确性",
    "C14": "销量诊断边界",
}


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _pad(text: str, size: int) -> str:
    return text + " " * max(size - _width(text), 0)


def _clean_db() -> None:
    VERIFY_DB.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(VERIFY_DB) + suffix)
        if target.exists():
            target.unlink()


def main() -> int:
    _clean_db()

    from fastapi.testclient import TestClient

    from apps.api.main import app

    failures: list[str] = []
    rows: list[tuple[str, str, str, str]] = []

    with TestClient(app) as client:
        scenarios = runner.load_all()
        if len(scenarios) < len(EXPECTED_CASES):
            failures.append(f"场景数量不足：{len(scenarios)}/{len(EXPECTED_CASES)}")

        for scenario in scenarios:
            result = runner.run(scenario, client)
            passed = result["passed"]
            covered = str(result.get("case", ""))
            checks = f"{sum(1 for c in result['checks'] if c['passed'])}/{len(result['checks'])}"
            rows.append((result["id"], covered, "PASS" if passed else "FAIL", checks))
            if not passed:
                failures.append(f"{result['id']}：{result['failure']}")

        admin = {"X-Actor-Id": "verify", "X-Role": "admin"}
        inv_response = client.post("/api/v1/mock/invariants/check", headers=admin).json()
        inv_results = (inv_response.get("data") or {}).get("results", [])
        stats = client.get("/api/v1/audit/stats", headers=admin).json().get("data") or {}

    with get_session() as session:
        inv_results = inv_results or invariants.check_all(session)
    bad_invariants = [item for item in inv_results if not item["ok"]]
    for item in bad_invariants:
        failures.append(f"不变量 {item.get('code')} 失败：{item.get('detail')}")

    # ---------------- 报告 ----------------
    name_size = max(_width(row[0]) for row in rows) + 2
    case_size = max(_width(row[1]) for row in rows) + 2
    print()
    print("=" * 72)
    print("跨境 ERP —— AI Agent DoD 验收")
    print("=" * 72)
    for scenario_id, case, status, checks in rows:
        print(f"  {_pad(scenario_id, name_size)}{_pad(case, case_size)}{status:<6}{checks} 断言")
    print("-" * 72)

    covered_cases = set()
    for scenario in runner.load_all():
        for token in str(scenario.get("case", "")).replace("/", " ").split():
            if token.startswith("C") and token[1:].isdigit():
                covered_cases.add(token)
    missing = sorted(set(EXPECTED_CASES) - covered_cases)
    if missing:
        failures.append("未覆盖用例：" + ",".join(missing))

    print(f"  用例覆盖：{len(covered_cases)}/{len(EXPECTED_CASES)}" + (f"（缺 {','.join(missing)}）" if missing else ""))
    print(f"  不变量：{len(inv_results) - len(bad_invariants)}/{len(inv_results)} 通过")
    print(f"  审计统计：运行 {stats.get('runs', 0)} 次 | 工具调用 {stats.get('tool_calls', 0)} 次 | "
          f"失败率 {stats.get('tool_failure_rate', 0)} | 待审批 {stats.get('approvals_pending', 0)}")
    print()

    if failures:
        print("结果：FAIL")
        for item in failures:
            print(f"  ✗ {item}")
        print()
        return 1

    print(f"结果：PASS —— {len(scenarios)} 个场景 + 全部不变量通过，可交付")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
