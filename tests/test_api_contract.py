"""接口契约：统一封套、错误码、权限、可观测字段。"""

from __future__ import annotations


def test_health_shape(client):
    body = client.get("/api/v1/health").json()
    assert body["data"]["status"] == "ok"
    assert body["data"]["mock_mode"] == "mock"
    assert "snapshot_version" in body["data"]


def test_envelope_always_has_three_keys(client):
    for path in ("/api/v1/health", "/api/v1/runs", "/api/v1/approvals"):
        body = client.get(path).json()
        assert set(body) == {"data", "meta", "error"}
        assert body["meta"]["trace_id"]
        assert "snapshot_version" in body["meta"]
        assert "degraded" in body["meta"]


def test_unknown_resource_is_404_with_code(client):
    body = client.get("/api/v1/runs/NOT-EXIST").json()
    assert body["error"]["code"] == "WH-404-NOT_FOUND"
    assert body["error"]["retryable"] is False


def test_invalid_body_is_400_not_500(client):
    response = client.post("/api/v1/agents/inventory_risk/run", json={"input": "not-an-object"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


def test_unknown_agent_is_404(client):
    body = client.post("/api/v1/agents/nope/run", json={"input": {}}).json()
    assert body["error"]["code"] == "WH-404-NOT_FOUND"


def test_viewer_cannot_run_agent(client):
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}},
        headers={"X-Actor-Id": "viewer-1", "X-Role": "viewer"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["details"]["capability"] == "run_agent"
    # 查看者只读是硬规则，不是前端隐藏按钮


def test_trace_header_is_echoed(client):
    response = client.get("/api/v1/health", headers={"X-Trace-Id": "trace-abc"})
    assert response.headers["X-Trace-Id"] == "trace-abc"


def test_meta_exposes_agents_tools_and_formulas(client):
    data = client.get("/api/v1/meta/agents").json()["data"]
    enabled = [item for item in data["agents"] if item["enabled"]]
    # 数量是契约的一部分：多一个就说明有人没走注册流程，少一个说明注册被漏掉了。
    # 新增 Agent 时这里要同步改，改动本身就是一次"确认这是有意的"。
    assert len(enabled) == 6
    assert len(data["tools"]) >= 30
    ids = {item["formula_id"] for item in data["formulas"]}
    assert {"coverage_days", "net_requirement", "daily_balance", "aging_buckets", "diff_matrix"} <= ids
    # 财务域的公式也必须出现在元数据里，否则前端与验收脚本都发现不了它
    assert {"profit_attribution", "profit_rate_bridge", "profit_channel_contribution"} <= ids
    # 运营域的销量诊断公式同样进元数据：窗口对比 / uplift / 排除表
    assert {"sales_window_compare", "promotion_uplift", "sales_exclusion_table"} <= ids
