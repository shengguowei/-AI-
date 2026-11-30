"""SLO 基线脚本：算得对，且不替人下结论。

这个脚本的作用是"把拍脑袋换成实测"，所以它自己最容易犯两个错：
1. 建议值算成"和目标无关的数"（比如把目标顶在基线上、或留太多余量）；
2. 样本不足时仍然给一个看起来很确定的百分比。
两条都测住。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from scripts import slo_baseline


def _run(status: str = "succeeded", *, days_ago: int = 0, duration_ms: int = 1_000) -> SimpleNamespace:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    return SimpleNamespace(status=status, duration_ms=duration_ms, created_at=at, started_at=at)


def _tool(ok: bool = True) -> SimpleNamespace:
    return SimpleNamespace(ok=ok, created_at=datetime.now(UTC))


class _Result:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[object]:
        return self._rows


class _FakeSession:
    """按调用顺序吐出两批行（先 AgentRun 后 ToolCall）。够用就好，不模拟 SQL。"""

    def __init__(self, runs: list[object], tools: list[object]) -> None:
        self._batches = [runs, tools]
        self.queries = 0

    def execute(self, _stmt: object) -> _Result:
        self.queries += 1
        return _Result(self._batches.pop(0))


def test_availability_suggestion_keeps_margin_and_floor():
    # 实测 99.82% → 留 0.4pp 变成 99.42%，不能顶在基线上（那等于"我们永远达标"）
    assert slo_baseline.suggest_availability(0.9982) == 0.9942
    # 实测 100% 也照样留余量，不把目标写成 100%
    assert slo_baseline.suggest_availability(1.0) == 0.996
    # 实测低于下限时不建议"承诺 90%"，仍守住 95% 这条底线（同时脚本会给警告）
    assert slo_baseline.suggest_availability(0.90) == slo_baseline.AVAILABILITY_FLOOR
    assert slo_baseline.suggest_availability(None) is None


def test_latency_suggestion_rounds_up_to_500ms():
    # 5 409 × 1.3 = 7 031.7 → 向上取整到 7 500，不是 7 000
    assert slo_baseline.suggest_latency(5_409) == 7_500
    assert slo_baseline.suggest_latency(8_000) == 10_500
    assert slo_baseline.suggest_latency(0) is None


def test_report_excludes_cancelled_and_groups_by_day():
    runs = [
        _run("succeeded", days_ago=0),
        _run("failed", days_ago=0),
        _run("cancelled", days_ago=0),  # 不计入分母
        _run("succeeded", days_ago=1),
        _run("succeeded", days_ago=1),
    ]
    tools = [_tool(True), _tool(False)]
    report = slo_baseline.build_report(_FakeSession(runs, tools), days=7)

    assert report["events"]["runs"] == 5
    assert report["events"]["counted"] == 4  # 5 减掉 1 次取消
    assert report["events"]["cancelled"] == 1
    # 4 次计入的事件里坏 1 次 = 75%；cancelled 若进分母会变成 60%，那是让系统背锅
    assert report["measured"]["availability"] == 0.75
    assert report["measured"]["tool_success"] == 0.5
    assert len(report["daily"]) == 2
    # 样本不足要明确说，不许装作有结论
    assert report["sufficient"] is False


def test_low_availability_produces_warning():
    runs = [_run("failed")] * 6 + [_run("succeeded")] * 4
    report = slo_baseline.build_report(_FakeSession(runs, [_tool()]), days=7)
    assert any("低于建议下限" in item for item in report["warnings"])
    text = slo_baseline.render(report)
    assert "先查原因再定目标" in text
    assert "core/obs/slo.py" in text  # 提醒三处一起改


def test_cli_json_is_machine_readable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _FakeSession([_run()], [_tool()])

    class _Ctx:
        def __enter__(self) -> _FakeSession:
            return session

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(slo_baseline, "get_session", lambda: _Ctx())
    assert slo_baseline.main(["--json", "--days", "3"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window_days"] == 3
    assert set(payload["suggested"]) == {"availability", "latency_p95_ms", "tool_success"}
