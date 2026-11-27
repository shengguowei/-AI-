"""CI 门禁：跑一遍评测 + 与基线对比，block 时退出非 0。

用法：
    python scripts/eval_gate.py                    # 全量样本，trigger=ci
    python scripts/eval_gate.py --case-nos A5-PROFIT-ADDITIVE
    python scripts/eval_gate.py --json out.json    # 同时把报告写盘，便于 CI 归档

为什么不调 HTTP：流水线里 API 未必在跑，而且评测本身就是直连库的操作。
绕过 HTTP 也绕过了鉴权，所以脚本只应在受信任的 CI 环境执行。

退出码：block=1（拦住发布）；pass/warn=0（warn 会打印，但模型抖动不该每次都拦）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from _bootstrap import boot  # noqa: E402

from core.agents.eval_schedule import run_gate_eval  # noqa: E402
from core.clock import DbClock  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.db.session import session_scope  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="CI 评测门禁")
    parser.add_argument("--case-nos", nargs="*", help="只跑指定样本；不传则全量")
    parser.add_argument("--json", dest="json_out", help="把报告写到 JSON 文件")
    parser.add_argument("--actor", default="ci:gate", help="写进评测记录的发起人")
    args = parser.parse_args()

    settings = get_settings()
    # 评测要跑真实 Agent：不 boot 的话注册表是空的，报告里全是「Agent 不存在」，
    # 看起来像代码坏了其实是没 import modules。这个坑只在脱离 API 进程时出现。
    boot()
    with session_scope() as session:
        report = run_gate_eval(
            session,
            DbClock(session),
            settings,
            trigger="ci",
            actor=args.actor,
            case_nos=args.case_nos,
            note="CI 门禁自动运行",
        )

    print(f"评测单号 {report['run_no']}  基线 {report['baseline_run_no'] or '（无）'}")
    print(
        f"用例 {report['case_passed']}/{report['case_total']} 通过  "
        f"降级 {report['degraded_count']}  单次判定 {report['single_verdict']}"
    )
    print(f"对比判定 {report['comparison_verdict']}  最终判定 {report['verdict']}")
    for reason in report["reasons"] or []:
        print(f"  - {reason}")
    for item in report["regressions"] or []:
        print(f"  ! 回归 {item['case_no']}：{item['failures']}")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"报告已写入 {args.json_out}")

    return 1 if report["verdict"] == "block" else 0


if __name__ == "__main__":
    raise SystemExit(main())
