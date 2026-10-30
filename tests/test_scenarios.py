"""12 个业务场景端到端：与 `scripts/verify.py` 共用同一份 YAML，避免两套断言漂移。"""

from __future__ import annotations

import pytest

from mock.scenarios import runner

SCENARIOS = runner.load_all()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[item["id"] for item in SCENARIOS])
def test_scenario(client, scenario):
    result = runner.run(scenario, client)
    assert result["passed"], result["failure"]


# ---------------------------------------------------------------- 执行器诊断


class _StubResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload


class _StubClient:
    """返回固定错误封套，模拟"某一步被限流/拒绝"。"""

    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self.payload = payload
        self.calls = 0

    def _respond(self, *args, **kwargs) -> _StubResponse:
        self.calls += 1
        return _StubResponse(self.status_code, self.payload)

    post = _respond
    get = _respond

    def put(self, *args, **kwargs):
        return self._respond()

    def patch(self, *args, **kwargs):
        return self._respond()


def test_rate_limited_step_reports_actionable_error():
    """步骤被限流时，报错要能看出是 429，而不是"某字段为 None"。"""
    scenario = {
        "id": "S99_stub",
        "name": "限流",
        "case": "Cx",
        "steps": [
            {"op": "run_agent", "agent": "inventory_risk", "input": {"sku": "SKU-A"}, "save_as": "risk"},
            {"op": "get", "path": "/api/v1/audit/runs/{risk.meta.run_id}/replay", "expect": [{"path": "replay.ok", "eq": True}]},
        ],
    }
    client = _StubClient(429, {"data": None, "meta": {}, "error": {"code": "WH-429-RATE_LIMITED", "message": "太快"}})
    result = runner.run(scenario, client)
    assert result["passed"] is False
    assert "WH-429-RATE_LIMITED" in result["failure"]
    assert "占位符未解析" in result["failure"]
    assert client.calls == 1  # 第二步不该发出去


def test_5xx_is_immediately_fatal():
    scenario = {
        "id": "S98_stub",
        "name": "500",
        "case": "Cx",
        "steps": [{"op": "reset", "dataset": "sku_a_v1"}],
    }
    client = _StubClient(500, {"error": {"code": "WH-500-INTERNAL", "message": "炸了"}})
    result = runner.run(scenario, client)
    assert result["passed"] is False
    assert "500" in result["failure"]


def test_expected_4xx_is_not_fatal():
    """反例场景用 4xx 证明闸门生效，执行器不能把它当失败。"""
    scenario = {
        "id": "S97_stub",
        "name": "预期拦截",
        "case": "Cx",
        "steps": [
            {
                "op": "post",
                "path": "/api/v1/actions/x/execute",
                "json": {},
                "save_as": "exec",
            }
        ],
        "expect": [{"path": "exec.error.code", "eq": "WH-409-NOT_APPROVED"}],
    }
    client = _StubClient(409, {"data": None, "error": {"code": "WH-409-NOT_APPROVED", "message": "未审批"}})
    result = runner.run(scenario, client)
    assert result["passed"] is True
