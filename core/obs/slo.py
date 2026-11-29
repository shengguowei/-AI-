"""SLO 与错误预算。

`summary()` 回答"现在什么样"，这一层回答"这算不算好"。两者混在一起，就会出现
"指标很漂亮，但没人说得清 99.2% 是不是事故"。

三个 SLI，故意只选三个——多一个就多一个没人看的图：

  availability  成功 run / (成功 + 失败)。**degraded 计入成功**：它是"能力受损但可用"，
                算成失败会让成功率长期难看，最后所有人都不再看这个数字，那才是真正的危险。
  latency_p95   run 时长 P95。平均值会被大量秒级 run 拉平，把长尾藏起来。
  tool_success  工具调用成功率。它比 run 成功率更早暴露上游平台的问题。

预算是 28 天**滚动**窗口，不是自然月：跨月重置会让"月初故障"和"月末故障"对值班的人
变成两件完全不同的事，而它们其实一样严重。

数值是初值，不是承诺。PRODUCTION.md 3.5 C 写的是"上线后按真实流量定基线"。
样本不足时 `calibrating` 为 true，此时这些百分比不具备统计意义，不要拿它做发布决策。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from core.obs import metrics

# 初值：可用性 99.5%（约每月 3.4 小时预算）、P95 8 秒、工具成功率 99%。
# 改这三个数之前先看 SLO.md 里的校准说明——它们是承诺，不是调参。
TARGETS: dict[str, float] = {
    "availability": 0.995,
    "latency_p95_ms": 8_000,
    "tool_success": 0.99,
}

WINDOW_DAYS = 28
# 少于这个事件数，"96.3%" 和 "100%" 之间的差别只是随机性。
MIN_EVENTS = 50
# burn-rate 阈值：1 小时烧掉 14.4 份预算 ≈ 两天烧光；6 小时 6 份 ≈ 四天烧光。
BURN_FAST = 14.4
BURN_SLOW = 6.0


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _availability(block: dict[str, Any]) -> tuple[float | None, int]:
    """成功 / (成功 + 失败)。cancelled 两边都不算——用户自己取消不是系统故障。"""
    runs = block["runs"]
    events = int(runs["succeeded"]) + int(runs["failed"])
    return _ratio(int(runs["succeeded"]), events), events


def burn_rate(failure_ratio: float | None, target: float) -> float | None:
    """烧穿速度 = 实际失败率 ÷ 预算允许的失败率。

    1.0 表示"正好按预算速度烧"，28 天后刚好用完；14.4 表示按这个速度两天就用光。
    用比率而不是绝对数，是因为绝对错误数会随流量变，阈值就得跟着调，永远调不完。
    """
    if failure_ratio is None:
        return None
    allowance = 1 - target
    if allowance <= 0:
        return None
    return round(failure_ratio / allowance, 2)


def evaluate(session: Session, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    month = metrics.summary(session, window_minutes=WINDOW_DAYS * 24 * 60)
    hour = metrics.summary(session, window_minutes=60)
    six_hours = metrics.summary(session, window_minutes=360)

    availability, events = _availability(month)
    target = TARGETS["availability"]
    failed = int(month["runs"]["failed"])

    allowed_failures = round((1 - target) * events, 1)
    remaining = round(max(allowed_failures - failed, 0), 1)

    hour_failure, _ = _availability(hour)
    hour_ratio = None if hour_failure is None else round(1 - hour_failure, 4)
    six_failure, _ = _availability(six_hours)
    six_ratio = None if six_failure is None else round(1 - six_failure, 4)

    latency_p95 = month["runs"]["p95_ms"] or 0
    tool_success = None
    if month["tools"]["fail_rate"] is not None:
        tool_success = round(1 - float(month["tools"]["fail_rate"]), 4)

    calibrating = events < MIN_EVENTS

    return {
        "as_of": now.isoformat(),
        "window_days": WINDOW_DAYS,
        "calibrating": calibrating,
        "calibration_note": (
            f"样本仅 {events} 次运行（<{MIN_EVENTS}），百分比还不具备统计意义；"
            "按 PRODUCTION.md 3.5 C 的做法，先用真实流量校准再当承诺"
            if calibrating
            else None
        ),
        "sli": {
            "availability": {
                "value": availability,
                "target": target,
                "ok": None if availability is None else availability >= target,
                "events": events,
            },
            "latency_p95_ms": {
                "value": latency_p95,
                "target": TARGETS["latency_p95_ms"],
                "ok": None if not events else latency_p95 <= TARGETS["latency_p95_ms"],
            },
            "tool_success": {
                "value": tool_success,
                "target": TARGETS["tool_success"],
                "ok": None if tool_success is None else tool_success >= TARGETS["tool_success"],
            },
        },
        "error_budget": {
            "allowed_failures": allowed_failures,
            "consumed": failed,
            "remaining": remaining,
            "remaining_ratio": round(remaining / allowed_failures, 4) if allowed_failures else None,
            "exhausted": bool(allowed_failures) and failed >= allowed_failures,
        },
        "burn_rate": {
            "1h": burn_rate(hour_ratio, target),
            "6h": burn_rate(six_ratio, target),
            "fast_burn": bool(hour_ratio is not None and (hour_ratio / (1 - target)) >= BURN_FAST),
            "slow_burn": bool(six_ratio is not None and (six_ratio / (1 - target)) >= BURN_SLOW),
        },
        "thresholds": {"fast": BURN_FAST, "slow": BURN_SLOW},
    }
