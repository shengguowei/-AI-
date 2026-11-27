"""提示词灰度：分桶必须稳定，显式指定必须优先，配置错误必须在入口就被拦。

最容易做错的两件事：
1. 用 random 分流——同一 trace 的重试拿到不同提示词，对比报告失去意义；
2. 权重合计不校验——配成 9999 时最后 0.01% 的请求悄悄走默认版，
   报告里却写着"全量切到 v2"。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from core.agents.prompt_gray import BUCKETS, bucket_of, decide, load_state, save_state


@pytest.fixture()
def gray_file(tmp_path):
    """每条测试一份隔离的灰度配置，绝不写默认 data/prompt_gray.json。"""
    from core.config import get_settings

    path = tmp_path / "prompt_gray.json"
    settings = replace(get_settings(), prompt_gray_state_file=str(path))
    return path, settings


@pytest.fixture()
def isolated_gray_settings(tmp_path):
    """把进程级配置临时指向测试目录，结束自动还原。"""
    from core.config import get_settings, override_settings

    original = get_settings()
    patched = replace(original, prompt_gray_state_file=str(tmp_path / "api-gray.json"))
    override_settings(patched)
    yield patched
    override_settings(original)


def test_bucket_is_stable_and_spread(gray_file):
    _, settings = gray_file
    a = bucket_of("salt", "inventory_risk", "01JTRACE000000000000000001")
    b = bucket_of("salt", "inventory_risk", "01JTRACE000000000000000001")
    assert a == b, "同一 trace 两次分桶不同，重试会拿到另一版提示词"

    buckets = {bucket_of("salt", "inventory_risk", f"trace-{i}") for i in range(2000)}
    assert len(buckets) > 1500, f"分桶过于集中：{len(buckets)}/2000"

    assert bucket_of("salt", "inventory_risk", "x") != bucket_of("salt", "sales_diagnosis", "x")


def test_gray_uses_saved_rule(gray_file):
    _, settings = gray_file
    save_state({"inventory_risk": {"versions": {"v1": BUCKETS // 2, "v2": BUCKETS - BUCKETS // 2}}}, settings=settings)
    results = {
        decide("inventory_risk", trace_key=f"t{i}", available_versions={"v1", "v2"}, settings=settings).version
        for i in range(300)
    }
    assert results == {"v1", "v2"}, "50% 灰度跑 300 次竟只命中一个版本"

    assert load_state(settings)["updated_at"], "配置变更时间没落盘"


def test_explicit_version_wins(gray_file):
    _, settings = gray_file
    save_state({"inventory_risk": {"versions": {"v2": BUCKETS}}}, settings=settings)
    d = decide(
        "inventory_risk", explicit_version="v1", trace_key="t1", available_versions={"v1", "v2"}, settings=settings
    )
    assert d.version == "v1"
    assert d.source == "explicit"


def test_missing_target_version_falls_back_with_reason(gray_file):
    _, settings = gray_file
    save_state({"inventory_risk": {"versions": {"v9": BUCKETS}}}, settings=settings)
    d = decide("inventory_risk", trace_key="t1", available_versions={"v1"}, settings=settings)
    assert d.version is None
    assert d.source == "missing-version"
    assert "v9" in d.reason


def test_bad_weights_rejected(gray_file):
    _, settings = gray_file
    with pytest.raises(ValueError, match="必须等于"):
        save_state({"inventory_risk": {"versions": {"v1": 5000, "v2": 4999}}}, settings=settings)
    with pytest.raises(ValueError, match="0..10000"):
        save_state({"inventory_risk": {"versions": {"v1": 10001}}}, settings=settings)


def test_corrupt_state_degrades_to_empty(gray_file):
    path, settings = gray_file
    path.write_bytes(b"not json")
    assert load_state(settings)["rules"] == {}
    assert decide("inventory_risk", trace_key="t", settings=settings).source == "default"


def test_api_gray_roundtrip(client, reset, isolated_gray_settings):
    """端点：先读为空，写一条 100% v1，再读回来，未知版本返回 400。"""
    reset("all")
    r = client.get("/api/v1/ai/prompts/gray")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["rules"] == {}

    r = client.put(
        "/api/v1/ai/prompts/gray",
        json={"rules": [{"agent": "inventory_risk", "versions": {"v1": 10000}, "note": "先全量 v1"}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["rules"]["inventory_risk"]["versions"]["v1"] == 10000

    r = client.get("/api/v1/ai/prompts/gray")
    assert r.json()["data"]["updated_at"]

    bad = client.put(
        "/api/v1/ai/prompts/gray",
        json={"rules": [{"agent": "inventory_risk", "versions": {"v9": 10000}}]},
    )
    assert bad.status_code == 400, bad.text
    assert "v9" in bad.json()["error"]["message"]


def test_gray_changes_actual_run_prompt_version(client, reset, isolated_gray_settings):
    """端到端：灰度配置写 100% v1 后，运行列表里的版本与理由要能对上。"""
    save_state({"inventory_risk": {"versions": {"v1": BUCKETS}}}, settings=isolated_gray_settings)
    reset("all")
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "options": {"horizon_days": 60}},
    )
    assert response.status_code == 200, response.text

    runs = client.get("/api/v1/runs?agent=inventory_risk&limit=5").json()["data"]
    assert runs, "没有运行记录"
    target = runs[0]
    assert target["prompt_version"] == "v1", target
    assert "灰度" in (target["routing_reason"] or ""), target["routing_reason"]
