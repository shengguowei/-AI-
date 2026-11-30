"""SLO 基线报告：把"上线后补真实分布"变成一条命令。

`SLO.md` 里的三个目标值是**初值**，定的时候没有真实流量。这个脚本解决的是那一天：
有了两周数据，怎么把"我们觉得"换成"实测是这样"，并且顺手给出建议目标。

为什么不是直接改 `/observability/slo` 的接口：那个接口只给一个聚合值。
校准要看到**分布**——日均值会被一次长尾故障拉偏，逐日拆开才能判断"99.6% 是稳态
还是某天崩了之后又恢复"。所以这里出逐日表。

建议值的口径（与 SLO.md §5 一致，不在这里重新发明）：

  可用性      实测值往下留 0.4 个百分点。目标是承诺，不能顶在基线上——
              那等于宣布"我们永远达标"，预算永远用不完，也就永远不用复盘。
  延迟 P95    实测 P95 × 1.3，向上取整到 500ms。留的是"业务在长"的余量。
  工具成功率  同可用性口径。上游平台的波动比我们自己大，宁宽一点。

用法：

    python scripts/slo_baseline.py                 # 默认 14 天
    python scripts/slo_baseline.py --days 28       # 想按整个预算窗口看
    python scripts/slo_baseline.py --json          # 只出 JSON，便于存档或比对

样本不足（< MIN_EVENTS）时脚本仍然出数，但会明确写"别拿这个定目标"：
两周只有 30 次 run 的时候，99% 和 96% 的差别只是随机性。

注意：**只对生产库跑**。本机演示库里含 `tests/test_fault_injection.py` 留下的
人为失败，跑出来的可用性会明显偏低，那不是基线。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from core.db.models import AgentRun, ToolCall  # noqa: E402
from core.db.session import get_session  # noqa: E402
from core.obs import slo  # noqa: E402

# 可用性留多少余量（百分点的小数形式）。SLO.md §5 写的是 0.3–0.5，取中间。
AVAILABILITY_MARGIN = 0.004
# 延迟余量倍数。1.3 是经验值：低于 1.15 等于把 p95 当红线，一次长尾就烧预算。
LATENCY_FACTOR = 1.3
# 不建议把目标定得比这更低，那等于承认"我们有一成的请求会坏"。
AVAILABILITY_FLOOR = 0.95


def _pct(values: list[float], ratio: float) -> float:
    """与 core.obs.metrics 同口径的最近秩分位，独立实现以免依赖私有函数。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(round((len(ordered) - 1) * ratio)), len(ordered) - 1)
    return round(ordered[index], 1)


def suggest_availability(measured: float | None) -> float | None:
    if measured is None:
        return None
    return max(round(measured - AVAILABILITY_MARGIN, 4), AVAILABILITY_FLOOR)


def suggest_latency(p95_ms: float | None) -> int | None:
    """p95 × 1.3 向上取整到 500ms。向上取整是刻意的：宁可宽一点，也不要刚上线就常年飘红。"""
    if not p95_ms:
        return None
    raw = p95_ms * LATENCY_FACTOR
    return int(-(-raw // 500) * 500)


def suggest_tool_success(measured: float | None) -> float | None:
    if measured is None:
        return None
    return max(round(measured - AVAILABILITY_MARGIN, 4), AVAILABILITY_FLOOR)


def _daily(rows: list[AgentRun]) -> list[dict[str, object]]:
    """逐日拆开：只看总均值会把"某天挂了半天"摊平成一个还行的数字。"""
    grouped: dict[date, list[AgentRun]] = {}
    for run in rows:
        clock = run.created_at or run.started_at
        if clock is None:
            continue
        grouped.setdefault(clock.astimezone(UTC).date(), []).append(run)

    out: list[dict[str, object]] = []
    for day in sorted(grouped):
        runs = grouped[day]
        failed = [run for run in runs if run.status == "failed"]
        counted = [run for run in runs if run.status not in ("failed", "cancelled")]
        events = len(counted) + len(failed)
        out.append(
            {
                "date": day.isoformat(),
                "runs": len(runs),
                "events": events,
                "failed": len(failed),
                "availability": round(len(counted) / events, 4) if events else None,
                "p95_ms": _pct([float(run.duration_ms or 0) for run in runs], 0.95),
            }
        )
    return out


def build_report(session, days: int) -> dict[str, object]:
    now = datetime.now(UTC)
    since = now - timedelta(days=days)

    wall_clock = AgentRun.created_at
    rows = session.execute(select(AgentRun).where(wall_clock >= since)).scalars().all()
    tools = session.execute(select(ToolCall).where(ToolCall.created_at >= since)).scalars().all()

    durations = [float(run.duration_ms or 0) for run in rows]
    failed = [run for run in rows if run.status == "failed"]
    # 与 SLO 口径一致：degraded 算成功，cancelled 两边都不算。
    counted = [run for run in rows if run.status not in ("failed", "cancelled")]
    events = len(counted) + len(failed)
    availability = round(len(counted) / events, 4) if events else None

    tool_failed = [item for item in tools if not item.ok]
    tool_success = round(1 - len(tool_failed) / len(tools), 4) if tools else None
    cancelled = [run for run in rows if run.status == "cancelled"]

    sufficient = events >= slo.MIN_EVENTS and len(tools) >= slo.MIN_EVENTS
    warnings: list[str] = []
    if availability is not None and availability < AVAILABILITY_FLOOR:
        warnings.append(
            f"实测可用性 {availability * 100:.2f}% 低于建议下限 {AVAILABILITY_FLOOR * 100:.0f}%："
            "这段窗口里有真实故障，先查原因再定目标，别把故障期当基线。"
        )
    return {
        "warnings": warnings,
        "as_of": now.isoformat(),
        "window_days": days,
        "window_start": since.isoformat(),
        "sufficient": sufficient,
        "min_events": slo.MIN_EVENTS,
        "events": {"runs": len(rows), "counted": events, "cancelled": len(cancelled), "tool_calls": len(tools)},
        "measured": {
            "availability": availability,
            "p50_ms": _pct(durations, 0.5),
            "p95_ms": _pct(durations, 0.95),
            "p99_ms": _pct(durations, 0.99),
            "max_ms": max(durations) if durations else 0,
            "tool_success": tool_success,
        },
        "suggested": {
            "availability": suggest_availability(availability),
            "latency_p95_ms": suggest_latency(_pct(durations, 0.95)),
            "tool_success": suggest_tool_success(tool_success),
        },
        "current_targets": dict(slo.TARGETS),
        "daily": _daily(rows),
    }


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def _fmt_ms(value: float | None) -> str:
    return "—" if value is None else f"{int(value):,} ms"


def render(report: dict[str, object]) -> str:
    measured = report["measured"]
    suggested = report["suggested"]
    current = report["current_targets"]
    events = report["events"]
    lines: list[str] = []

    lines.append(
        f"SLO 基线  {str(report['as_of'])[:16]}  窗口 {report['window_days']} 天"
        f"（自 {str(report['window_start'])[:10]}）"
    )
    lines.append(
        f"事件数    run {events['counted']} 次（其中取消 {events['cancelled']} 次，不计入分母）"
        f"，工具调用 {events['tool_calls']} 次"
    )
    if not report["sufficient"]:
        lines.append("")
        lines.append(
            f"[!] 样本不足 {report['min_events']} 次，下面的百分比还不具备统计意义。"
            "先攒够流量再定目标，别拿这个数去承诺。"
        )
    for warning in report.get("warnings") or []:
        lines.append("")
        lines.append(f"[!] {warning}")
    lines.append("")
    lines.append("实测分布")
    lines.append(
        f"  可用性        {_fmt_pct(measured['availability'])}"
        f"（P50 {_fmt_ms(measured['p50_ms'])} / P95 {_fmt_ms(measured['p95_ms'])}"
        f" / P99 {_fmt_ms(measured['p99_ms'])} / 最长 {_fmt_ms(measured['max_ms'])}）"
    )
    lines.append(f"  工具成功率    {_fmt_pct(measured['tool_success'])}")
    lines.append("")
    lines.append("目标对照                                       当前      建议")
    lines.append(
        f"  可用性                                     {_fmt_pct(current['availability'])}"
        f"   {_fmt_pct(suggested['availability'])}"
    )
    lines.append(
        f"  延迟 P95                                   {_fmt_ms(current['latency_p95_ms'])}"
        f"    {_fmt_ms(suggested['latency_p95_ms'])}"
    )
    lines.append(
        f"  工具成功率                                 {_fmt_pct(current['tool_success'])}"
        f"   {_fmt_pct(suggested['tool_success'])}"
    )
    lines.append("")
    lines.append("逐日（看的是稳态，不是均值）")
    lines.append("  日期          run   失败   可用性    P95")
    for day in report["daily"]:
        lines.append(
            f"  {day['date']}  {day['runs']:>4}  {day['failed']:>4}  "
            f"{_fmt_pct(day['availability']):>7}  {_fmt_ms(day['p95_ms']):>9}"
        )
    lines.append("")
    lines.append("改三处才算改完（口径别只改一处）：")
    lines.append("  core/obs/slo.py 的 TARGETS")
    lines.append("  deploy/observability/slo-rules.yaml 的阈值")
    lines.append("  SLO.md §2 的表格 + §5 的校准记录（写明基于哪段时间的数据）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按真实流量出 SLO 基线，并给出建议目标值")
    parser.add_argument("--days", type=int, default=14, help="统计窗口天数，默认 14（SLO.md §5 要求至少两周）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是可读报告")
    args = parser.parse_args(argv)

    if args.days < 1:
        parser.error("--days 必须为正整数")

    with get_session() as session:
        report = build_report(session, args.days)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    # 样本不足不当失败：这时的正确动作是"继续等流量"，不是让 CI 红。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
