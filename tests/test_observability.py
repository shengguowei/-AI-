"""可观测性与生产化加固的测试。

分两层：
- 容器层（限流、鉴权解析）用纯单元测试，跑得快、边界清楚；
- 接口层用真实 HTTP，验证「跑一次 Agent 之后能看到它自己的链路」。
"""

from __future__ import annotations

import pytest

from core.config import Settings
from core.errors import ApiError
from core.obs.ratelimit import RateLimiter
from tests.conftest import ADMIN

# ---------------------------------------------------------------- 限流


def test_token_bucket_allows_then_blocks():
    limiter = RateLimiter(per_minute=60)  # 1 token/s
    allowed = sum(1 for _ in range(limiter.burst) if limiter.allow("a", now=0)[0])
    assert allowed == limiter.burst
    ok, retry_after = limiter.allow("a", now=0)
    assert ok is False
    assert retry_after >= 1


def test_token_bucket_refills_over_time():
    limiter = RateLimiter(per_minute=60)
    for _ in range(limiter.burst):
        limiter.allow("a", now=0)
    assert limiter.allow("a", now=0)[0] is False
    # 过了 2 秒应当回补 2 个令牌
    assert limiter.allow("a", now=2)[0] is True


def test_token_bucket_is_per_actor():
    limiter = RateLimiter(per_minute=60)
    for _ in range(limiter.burst):
        limiter.allow("a", now=0)
    assert limiter.allow("a", now=0)[0] is False
    assert limiter.allow("b", now=0)[0] is True


# ---------------------------------------------------------------- 鉴权


def _settings(**kwargs) -> Settings:
    base = Settings()
    return Settings(**{**base.__dict__, **kwargs})


def test_dev_mode_trusts_role_header():
    from apps.api.deps import _resolve_identity

    actor, role = _resolve_identity(_settings(auth_mode="dev"), None, "approver", "zhang")
    assert (actor, role) == ("zhang", "approver")


def test_dev_mode_rejects_unknown_role():
    from apps.api.deps import _resolve_identity

    with pytest.raises(ApiError) as exc:
        _resolve_identity(_settings(auth_mode="dev"), None, "superuser", "x")
    assert exc.value.status_code == 401


def test_token_mode_requires_bearer():
    from apps.api.deps import _resolve_identity

    settings = _settings(auth_mode="token", api_tokens=(("s3cret", "approver", "svc-approver"),))
    with pytest.raises(ApiError) as exc:
        _resolve_identity(settings, None, "admin", "x")
    assert exc.value.status_code == 401
    assert "Bearer" in exc.value.message


def test_token_mode_maps_token_to_role():
    from apps.api.deps import _resolve_identity

    settings = _settings(auth_mode="token", api_tokens=(("s3cret", "approver", "svc-approver"),))
    actor, role = _resolve_identity(settings, "Bearer s3cret", None, None)
    assert (actor, role) == ("svc-approver", "approver")


def test_token_mode_rejects_wrong_token_even_with_role_header():
    """带错 token 却带 X-Role: admin 是最常见的绕过尝试，必须 401。"""
    from apps.api.deps import _resolve_identity

    settings = _settings(auth_mode="token", api_tokens=(("s3cret", "approver", "svc-approver"),))
    with pytest.raises(ApiError) as exc:
        _resolve_identity(settings, "Bearer wrong", "admin", "attacker")
    assert exc.value.status_code == 401


def test_settings_validate_catches_misconfiguration():
    with pytest.raises(ValueError):
        _settings(auth_mode="token", api_tokens=()).validate()
    # jwt 模式密钥过短：HS256 的签名可被离线枚举，等同于没有签名
    with pytest.raises(ValueError) as short_secret:
        _settings(auth_mode="jwt", auth_secret="short").validate()
    assert "AUTH_SECRET" in str(short_secret.value)


def test_dev_mode_requires_explicit_optin(monkeypatch):
    """dev 模式等于"谁都能自封管理员"，必须显式开开关才能启动。

    这个用例守的是一条部署纪律：把"用 dev 模式上线"从一次疏忽变成两次主动操作。
    """
    monkeypatch.delenv("WH_ALLOW_DEV_AUTH", raising=False)
    with pytest.raises(ValueError) as exc:
        _settings(auth_mode="dev").validate()
    assert "WH_ALLOW_DEV_AUTH" in str(exc.value)


# ---------------------------------------------------------------- 接口


def test_summary_reflects_a_real_run(client, reset):
    reset()
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    assert response.status_code == 200
    run_meta = response.json()["meta"]
    assert run_meta["trace_id"], "运行必须带回 trace_id，否则前端无法下钻"

    summary = client.get("/api/v1/observability/summary?window_minutes=60").json()["data"]
    assert summary["runs"]["total"] >= 1
    assert summary["tools"]["total"] >= 5
    assert summary["spans"]["total"] >= 5
    assert "server" in summary["spans"]["by_kind"]
    assert "tool" in summary["spans"]["by_kind"]


def test_trace_contains_server_agent_and_tool_spans(client, reset):
    reset()
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    trace_id = response.json()["meta"]["trace_id"]

    trace = client.get(f"/api/v1/observability/trace/{trace_id}").json()["data"]
    kinds = {span["kind"] for span in trace["spans"]}
    assert {"server", "agent", "tool"} <= kinds
    assert trace["tree"], "必须能还原成树，否则前端画不出瀑布图"
    assert trace["summary"]["total_duration_ms"] > 0


def test_timeline_links_run_tool_evidence_and_actions(client, reset):
    reset()
    run_id = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    ).json()["meta"]["run_id"]

    timeline = client.get(f"/api/v1/observability/runs/{run_id}/timeline").json()["data"]
    kinds = {event["kind"] for event in timeline["events"]}
    assert {"span", "tool", "evidence"}.issubset(kinds)
    assert timeline["events"] == sorted(timeline["events"], key=lambda item: item["at"])


def test_alerts_are_raised_and_deduped(client, reset):
    """同一 Agent 连续降级只该留一条告警——刷屏等于没有告警。"""
    reset()
    before = len(
        [item for item in client.get("/api/v1/observability/alerts?limit=200").json()["data"]["items"] if item["code"] == "RUN_DEGRADED"]
    )
    for _ in range(3):
        client.post(
            "/api/v1/agents/inventory_risk/run",
            json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
        )
    items = client.get("/api/v1/observability/alerts?limit=200").json()["data"]["items"]
    codes = {item["code"] for item in items}
    assert "RUN_DEGRADED" in codes
    after = len([item for item in items if item["code"] == "RUN_DEGRADED"])
    assert after - before <= 1, f"三次降级应被去重，实际新增 {after - before} 条"


def test_ack_requires_meaningful_note(client, reset):
    reset()
    client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    alert = client.get("/api/v1/observability/alerts?status=open").json()["data"]["items"][0]

    short = client.post(f"/api/v1/observability/alerts/{alert['alert_no']}/ack", json={"note": "ok"})
    assert short.status_code == 400

    ok = client.post(
        f"/api/v1/observability/alerts/{alert['alert_no']}/ack",
        json={"note": "已确认降级为预期行为，LLM 尚未接入"},
    )
    assert ok.status_code == 200
    assert ok.json()["data"]["status"] == "ack"

    close = client.post(f"/api/v1/observability/alerts/{alert['alert_no']}/close", json={"note": "处理完毕"})
    assert close.status_code == 200
    assert close.json()["data"]["status"] == "closed"


def test_close_without_ack_is_rejected(client, reset):
    reset()
    client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    alert = client.get("/api/v1/observability/alerts?status=open").json()["data"]["items"][0]
    response = client.post(f"/api/v1/observability/alerts/{alert['alert_no']}/close", json={"note": "直接关"})
    assert response.status_code == 409


def test_health_ready_reports_every_dependency(client):
    data = client.get("/api/v1/observability/health/ready").json()["data"]
    names = {item["name"] for item in data["checks"]}
    assert {"database", "disk", "llm", "adapters"} <= names
    assert isinstance(data["ready"], bool)
    live = client.get("/api/v1/observability/health/live").json()["data"]
    assert live["status"] == "alive"


def test_scan_triggers_overdue_approval_alert(client, reset):
    reset()
    client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    # 把当前时间推到 24 小时之后，审批必然过期
    client.put("/api/v1/mock/clock", json={"target": "2026-10-21T09:00:00Z", "mode": "jump"})
    result = client.post("/api/v1/observability/alerts/scan").json()["data"]
    assert result["overdue_approvals"] >= 1
    codes = {item["code"] for item in client.get("/api/v1/observability/alerts?limit=50").json()["data"]["items"]}
    assert "APPROVAL_OVERDUE" in codes


def test_stats_endpoint_reports_data_volume(client, reset):
    reset()
    data = client.get("/api/v1/observability/stats").json()["data"]
    for key in ("runs", "spans", "evidence", "actions", "approvals", "alerts", "revisions"):
        assert key in data
    assert data["retention_days"] > 0


def test_viewer_cannot_ack_alert(client, reset):
    reset()
    client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    alert = client.get("/api/v1/observability/alerts?status=open").json()["data"]["items"][0]
    response = client.post(
        f"/api/v1/observability/alerts/{alert['alert_no']}/ack",
        json={"note": "只读角色尝试确认告警"},
        headers={**ADMIN, "X-Role": "viewer"},
    )
    assert response.status_code == 403


def test_degraded_span_is_not_counted_as_failed(client, reset):
    """降级不是失败。

    NullLLM 下每次运行都会产生一条 status=degraded 的 agent span。如果把它算进
    failed_count，链路上永远有一条红线，运维就会习惯性无视它——这才是真正的危险。
    """
    reset()
    run = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    ).json()["data"]
    trace = client.get(f"/api/v1/observability/trace/{run['run_id']}").json()["data"]
    summary = trace["summary"]
    assert summary["failed_count"] == 0
    assert summary["degraded_count"] >= 1
    assert {span["status"] for span in trace["spans"]} <= {"ok", "degraded", "warn", "error"}


def test_revision_shows_up_in_metrics_immediately(client, reset):
    """人工修订必须立刻出现在黄金指标里。

    修订的 created_at 记的是业务时钟（审计要看"业务时间哪一刻被改"），
    指标窗口用的是墙钟。两者混用会让 P8 的"人工修订"永远显示 0。
    """
    reset()
    run = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    ).json()["data"]
    before = client.get("/api/v1/observability/summary?window_minutes=60").json()["data"]["revisions"]
    client.post(
        f"/api/v1/runs/{run['run_id']}/revisions",
        json={
            "expected_revision": 0,
            "reason": "现场盘点确认数量无误，人工补充核实结论",
            "ops": [{"op": "set_conclusion", "value": {"conclusion": "现场复核后可售 300 件属实，风险降为观察。"}}],
        },
        headers=ADMIN,
    )
    after = client.get("/api/v1/observability/summary?window_minutes=60").json()["data"]["revisions"]
    assert after == before + 1


def test_span_timeline_uses_one_clock(client, reset):
    """同一棵链路里所有 span 必须用同一套时间轴。

    踩过的坑：agent span 用业务时钟、tool span 用墙钟，时间旅行后父节点会
    和它自己的子节点排到不同年份，瀑布图直接错乱。
    """
    from datetime import datetime

    reset()
    # 先把业务时钟拨到 20 天后，制造"业务时间 ≠ 真实时间"的场面
    client.put("/api/v1/mock/clock", json={"target": "2026-10-24T09:00:00Z", "mode": "jump"})
    run = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    ).json()["data"]
    trace = client.get(f"/api/v1/observability/trace/{run['run_id']}").json()["data"]
    times = [datetime.fromisoformat(span["started_at"]) for span in trace["spans"]]
    spread = (max(times) - min(times)).total_seconds()
    # 实际耗时是毫秒级；用业务时钟混进来会差 20 天
    assert spread < 60, f"span 时间轴不一致，跨度 {spread}s"


def test_reset_clears_observability_data(client, reset):
    """重置必须把监控数据一起清掉。

    否则重置完打开 P8，会看到一批「点进去啥也没有」的运行——它们指向的 run
    已经被删了。孤儿数据比没有数据更误导人。
    """
    reset()
    client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    before = client.get("/api/v1/observability/stats").json()["data"]
    assert before["runs"] > 0 and before["spans"] > 0

    # 重置是「干净重置」：不重放演示业务单，所以审计也必须清零。
    # （首次初始化 bootstrap 才会补待审批/工单/促销/质检这批演示单——两者语义不同，
    # 前者给测试和调试一个确定起点，后者给新装的系统一个有内容的首屏。）
    reset()

    after = client.get("/api/v1/observability/stats").json()["data"]
    for key in ("runs", "evidence", "actions", "approvals", "alerts", "revisions"):
        assert after[key] == 0, f"重置后 {key} 仍有残留：{after[key]}"
    # 重置请求自身的 server span 允许留 1 条，但不能有指向已删运行的孤儿 span
    assert after["orphan_spans"] == 0
    assert after["spans"] <= 1
