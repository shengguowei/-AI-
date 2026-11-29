"""自动评测的服务层：跑一次 → 选基线 → 对比 → 给门禁结论。

CI 与定时器共用这一份，避免"CI 说 block、定时说 pass"这种判定漂移。
两者唯一差别是 trigger 与 actor，参数化传进来即可。

边界：
- 基线取**最近一次 verdict != block 的评测**。拿 block 当基线会让
  "上次已经坏了"变成"这次也坏了所以正常"，门禁从此失效；
- 第一次评测没有基线时，不假装对比成功：直接给 verdict 与 reason，
  让调用方决定是"建立基线"还是"阻断发布"；
- 对比失败（记录不存在）返回 unknown，不抛异常——脚本要能把它写进报告。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from core.agents.eval import compare_runs, list_runs, run_eval
from core.db.models import AiEvalRun


def choose_baseline(session, *, exclude_run_no: str | None = None) -> str | None:
    """最近一次可当基线的评测号。block 的记录不能当基线。"""
    stmt = select(AiEvalRun).order_by(AiEvalRun.created_at.desc(), AiEvalRun.id.desc()).limit(50)
    for row in session.execute(stmt).scalars():
        if row.run_no == exclude_run_no:
            continue
        if row.verdict in ("pass", "warn"):
            return row.run_no
    return None


def run_gate_eval(
    session,
    clock,
    settings,
    *,
    trigger: str = "ci",
    actor: str = "system:eval",
    case_nos: list[str] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """跑评测并与基线对比，返回可直接被 CI/定时器消费的结果。"""
    if trigger not in ("ci", "schedule"):
        raise ValueError(f"自动评测 trigger 只能是 ci / schedule，当前 {trigger}")

    report = run_eval(session, clock, settings, case_nos=case_nos, actor=actor, trigger=trigger)
    if note:
        report["note"] = note

    baseline = choose_baseline(session, exclude_run_no=report["run_no"])
    comparison = (
        compare_runs(session, baseline, report["run_no"])
        if baseline
        else {
            "verdict": "unknown",
            "reason": "没有可用基线（首次评测或历史全为 block）",
            "regressions": [],
            "recovered": [],
        }
    )

    # 单次 verdict=block 直接拦；否则看对比是否新增回归。
    single = report["verdict"]
    compared = comparison.get("verdict", "unknown")
    if single == "block" or compared == "block":
        verdict = "block"
    elif compared == "unknown":
        verdict = "warn"  # 首次建基线不是失败，但不能冒充通过
    elif single == "warn" or compared == "warn":
        verdict = "warn"
    else:
        verdict = "pass"

    return {
        "run_no": report["run_no"],
        "baseline_run_no": baseline,
        "trigger": trigger,
        "actor": actor,
        "single_verdict": single,
        "comparison_verdict": compared,
        "verdict": verdict,
        "case_total": report["case_total"],
        "case_passed": report["case_passed"],
        "case_failed": report["case_failed"],
        "degraded_count": report["degraded_count"],
        "reasons": comparison.get("reasons", []),
        "regressions": comparison.get("regressions", []),
        "recent_runs": list_runs(session, limit=5),
    }
