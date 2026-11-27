"""定时评测：跑一遍样本集并留痕，block 时发一条告警。

用法：
    python scripts/eval_schedule.py              # 由 cron / 调度器每天调用一次
    python scripts/eval_schedule.py --quiet      # 只在 block 时输出

为什么不用 API：定时器通常和 API 同机部署，直连库少一层网络依赖；
trigger=schedule 落库后，治理页能把它和人工评测分开看。

退出码恒为 0：定时任务是"持续观察"，不是发布门禁，不该让 cron 因为一次
模型抖动反复报警。真正的阻断在 eval_gate.py（CI）与 /ai/releases（发布）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from _bootstrap import boot  # noqa: E402

from core.agents.eval_schedule import run_gate_eval  # noqa: E402
from core.clock import DbClock  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.db.session import session_scope  # noqa: E402
from core.obs.alerts import raise_alert  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="定时评测")
    parser.add_argument("--quiet", action="store_true", help="只在 block 时打印")
    parser.add_argument("--json", dest="json_out", help="把报告写到 JSON 文件")
    parser.add_argument(
        "--loop",
        type=int,
        default=0,
        metavar="SECONDS",
        help="每 SECONDS 秒跑一次；0 表示只跑一次（cron 场景）",
    )
    args = parser.parse_args()

    settings = get_settings()
    # 与 eval_gate.py 同理：脱离 API 进程时必须自己注册 Agent 与适配器。
    boot()

    if args.loop > 0:
        # 容器里跑常驻循环，避免依赖宿主机 crontab。每次循环都重新取时钟，
        # 长时间运行不缓存配置。
        while True:
            _run_once(settings, quiet=args.quiet, json_out=args.json_out)
            time.sleep(args.loop)
        return 0

    _run_once(settings, quiet=args.quiet, json_out=args.json_out)
    return 0


def _run_once(settings, *, quiet: bool, json_out: str | None) -> None:
    with session_scope() as session:
        report = run_gate_eval(
            session,
            DbClock(session),
            settings,
            trigger="schedule",
            actor="system:schedule",
            note="定时评测",
        )
        if report["verdict"] == "block":
            raise_alert(
                session,
                code="EVAL_SCHEDULE_BLOCK",
                detail=(
                    f"定时评测 {report['run_no']} 判定 block："
                    f"{report['case_failed']} 条失败、回归 {len(report['regressions'])} 条"
                ),
                ref_type="eval",
                ref_id=report["run_no"],
                dedup_key=f"EVAL_SCHEDULE_BLOCK:{report['run_no']}",
            )

    if not quiet or report["verdict"] == "block":
        print(
            json.dumps(
                {
                    "run_no": report["run_no"],
                    "baseline_run_no": report["baseline_run_no"],
                    "verdict": report["verdict"],
                    "case_passed": report["case_passed"],
                    "case_total": report["case_total"],
                    "regressions": [item["case_no"] for item in report["regressions"]],
                },
                ensure_ascii=False,
            )
        )
    if json_out:
        Path(json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
