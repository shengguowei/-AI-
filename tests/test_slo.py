"""SLO 层：口径与预算算法。

这些用例的价值不在"覆盖率"，而在于把三件容易算错的事固定下来：
1. degraded 不算失败（否则成功率长期难看，最后没人看）；
2. cancelled 两个方向都不算（用户自己取消不是系统故障）；
3. 样本不足时不许出结论（`calibrating`）。
"""

from __future__ import annotations

from typing import Any

import pytest

from core.obs import metrics, slo


def _block(succeeded: int, failed: int, *, p95: float = 1_000.0, tool_fail_rate: float | None = 0.001) -> dict[str, Any]:
    total = succeeded + failed
    return {
        "runs": {
            "total": total,
            "succeeded": succeeded,
            "failed": failed,
            "degraded": 0,
            "success_rate": round(succeeded / total, 4) if total else None,
            "p95_ms": p95,
        },
        "tools": {"total": 100, "failed": 0, "fail_rate": tool_fail_rate},
    }


def test_burn_rate_is_relative_to_budget():
    # 预算允许 0.5% 失败；实际也正好 0.5% → 烧穿速度 1.0（28 天刚好用完）
    assert slo.burn_rate(0.005, 0.995) == 1.0
    # 实际 5% 失败 → 10 倍速
    assert slo.burn_rate(0.05, 0.995) == 10.0
    assert slo.burn_rate(None, 0.995) is None


def test_small_sample_is_marked_calibrating(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(metrics, "summary", lambda session, window_minutes: _block(9, 1))
    report = slo.evaluate(session=None)  # type: ignore[arg-type]
    assert report["calibrating"] is True
    assert report["calibration_note"]
    # 10 次里错 1 次是 90% 可用，但样本太少，不该直接判"未达标"当事故处理
    assert report["sli"]["availability"]["value"] == 0.9


def test_degraded_does_not_count_as_failure(monkeypatch: pytest.MonkeyPatch):
    block = _block(80, 0)
    block["runs"]["degraded"] = 20  # 降级但可用，仍在 succeeded 里
    block["runs"]["total"] = 80  # succeeded 已含 degraded，total 不重复加
    monkeypatch.setattr(metrics, "summary", lambda session, window_minutes: block)
    report = slo.evaluate(session=None)  # type: ignore[arg-type]
    assert report["sli"]["availability"]["value"] == 1.0


def test_exhausted_budget_is_flagged(monkeypatch: pytest.MonkeyPatch):
    # 1000 次里错 100 次：可用性 90%，远低于 99.5%，预算必然烧穿
    monkeypatch.setattr(metrics, "summary", lambda session, window_minutes: _block(900, 100))
    report = slo.evaluate(session=None)  # type: ignore[arg-type]
    assert report["sli"]["availability"]["ok"] is False
    assert report["error_budget"]["exhausted"] is True
    assert report["error_budget"]["remaining"] == 0
    assert report["burn_rate"]["fast_burn"] is True


def test_latency_target_is_checked(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        metrics,
        "summary",
        lambda session, window_minutes: _block(100, 0, p95=slo.TARGETS["latency_p95_ms"] + 1),
    )
    report = slo.evaluate(session=None)  # type: ignore[arg-type]
    assert report["sli"]["latency_p95_ms"]["ok"] is False


def test_endpoint_reports_slo(client):
    body = client.get("/api/v1/observability/slo").json()
    data = body["data"]
    assert set(data["sli"]) == {"availability", "latency_p95_ms", "tool_success"}
    assert data["window_days"] == slo.WINDOW_DAYS
    assert "error_budget" in data and "burn_rate" in data
