"""AI 治理：Prompt 版本、模型留痕与成本、离线评测与回归门禁。

对应技术路线里的三件事：
- 阶段 1：任意一次结果都能还原「提示词版本 + 模型 + 成本」；
- 阶段 4：改模型或提示词之前有基线，改之后有对比；
- 9.3：模型回退不能只记"成功"，尝试顺序与失败原因必须可见。
"""

from __future__ import annotations

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _post(client, path: str, payload: dict | None = None) -> dict:
    response = client.post(f"{BASE}{path}", json=payload or {})
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ---------------------------------------------------------------------------
# Prompt 治理
# ---------------------------------------------------------------------------


def test_prompt_catalog_lists_versions_and_digest(client, reset):
    """每个 Agent 都要有版本登记，且带内容指纹——版本号不变、内容改了必须能发现。"""
    reset()
    data = _get(client, "/ai/prompts")
    agents = {item["agent"]: item for item in data["items"]}
    for name in ("inventory_risk", "discrepancy", "aging_disposition", "returns_grading"):
        assert name in agents, data["items"]
        item = agents[name]
        assert item["current"] == "v2"
        assert len(item["digest"]) == 12
        assert item["changelog"], "没有变更记录等于不可治理"


def test_has_meta_reflects_real_meta_file(tmp_path, monkeypatch):
    """没有 vN.meta.json 时必须报 has_meta=False。

    这条以前是坏的：无元数据时 changelog 会用正文一级标题兜一条，
    于是 `has_meta = bool(models or changelog)` 恒真、`missing_meta` 永远为空。
    一个永远报不出来的自检，比没有自检更糟——它会让人以为治理已经齐了。
    """
    from core.agents import prompts as prompt_mod

    agent_dir = tmp_path / "demo_agent" / "prompts"
    agent_dir.mkdir(parents=True)
    (agent_dir / "v1.md").write_text("# 演示提示词 v1\n\n只做演示。\n", encoding="utf-8")

    monkeypatch.setattr(prompt_mod, "MODULES_DIR", tmp_path)
    prompt_mod.invalidate_cache()
    try:
        items = prompt_mod.catalog()
        assert [item["agent"] for item in items] == ["demo_agent"]
        assert items[0]["has_meta"] is False
        # 没元数据也要有变更记录（用标题兜底），否则 catalog 里会出现空白的版本
        assert items[0]["changelog"]

        (agent_dir / "v1.meta.json").write_text(
            '{"changelog": [{"version": "v1", "date": "2026-11-26", "note": "补元数据"}]}',
            encoding="utf-8",
        )
        prompt_mod.invalidate_cache()
        assert prompt_mod.catalog()[0]["has_meta"] is True
    finally:
        # 缓存是模块级的，不清会把 tmp 目录的模板留给后面的用例
        prompt_mod.invalidate_cache()


def test_every_agent_has_prompt_meta(client, reset):
    """新增 Agent 时必须同时交 vN.meta.json，否则治理页会点名，这条用例直接红。"""
    reset()
    data = _get(client, "/ai/prompts")
    assert data["summary"]["agents"] == 6
    assert data["summary"]["with_meta"] == data["summary"]["agents"]
    assert data["summary"]["missing_meta"] == []


def test_run_records_real_prompt_version_not_hardcoded(client, reset, run_agent):
    """运行记录里的 prompt 版本必须来自真实模板，不能是写死的 v1。"""
    reset()
    data = run_agent("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, horizon_days=60)
    assert data["meta"]["provenance"]["prompt_version"] == "v2"
    assert data["meta"]["provenance"]["prompt_digest"]

    runs = _get(client, "/runs?limit=5")
    row = next(item for item in runs if item["run_id"] == data["meta"]["run_id"])
    assert row["prompt_version"] == "v2"
    assert row["prompt_digest"] == data["meta"]["provenance"]["prompt_digest"]


def test_action_log_prompt_version_is_not_placeholder(client, reset, run_agent):
    """审计日志里的 prompt_version 以前写死 'v1'，改了提示词也查不出来。"""
    reset()
    data = run_agent("returns_grading", {"rma_no": "RMA-2026-0088"})
    logs = _get(client, "/audit/action-logs?limit=50")
    items = [item for item in logs if item.get("run_id") == data["meta"]["run_id"]]
    assert items, logs
    assert items[0]["prompt_version"] == "v2"


# ---------------------------------------------------------------------------
# 模型留痕与成本
# ---------------------------------------------------------------------------


def test_run_records_model_provider_and_attempts(client, reset, run_agent):
    """降级运行也要留下"是谁（没）写的"：null 模型 + skipped 尝试。"""
    reset()
    data = run_agent("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"})
    provenance = data["meta"]["provenance"]
    assert provenance["model"] == "null"
    assert provenance["model_provider"] in ("none", "custom")
    assert provenance["attempts"], "没有尝试链就无法回答'这次为什么是这个模型写的'"
    assert provenance["attempts"][0]["status"] in ("skipped", "ok", "error")
    assert "cost_source" in provenance


def test_cost_is_zero_when_llm_disabled(client, reset, run_agent):
    """没配模型时成本必须是 0，而不是按默认价凭空算出一笔钱。"""
    reset()
    data = run_agent("discrepancy", {"sku": "SKU-A", "warehouse_code": "WH-A", "window_days": 7})
    assert float(data["meta"]["provenance"]["cost_usd"]) == 0.0


def test_model_view_groups_cost_by_model(client, reset, run_agent):
    reset()
    run_agent("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"})
    data = _get(client, "/ai/models")
    assert data["items"], data
    assert data["budget"]["enabled"] is False, "未配置预算时要明确说没设限，不能显示成 0 美元预算"
    assert any(item["model"] == "null" for item in data["items"])
    # 定价表必须标来源：估算价与账单价不是一个可信度
    assert {row["source"] for row in data["pricing"]} & {"table", "default", "override"}


def test_pricing_estimates_cost_for_known_model():
    """成本估算的量级必须对：10 万 token 输入 + 2 千输出，gpt-4o-mini 约 0.016 USD。"""
    from core.agents.pricing import estimate_cost

    result = estimate_cost("gpt-4o-mini", 100_000, 2_000)
    assert result["cost_source"] == "table"
    assert 0.01 < float(result["cost_usd"]) < 0.05


# ---------------------------------------------------------------------------
# 离线评测
# ---------------------------------------------------------------------------


def test_eval_cases_are_declared(client, reset):
    reset()
    items = _get(client, "/ai/eval/cases")["items"]
    assert len(items) >= 5
    kinds = {item["kind"] for item in items}
    assert kinds == {"run", "static"}


def test_eval_run_produces_report_with_failure_detail(client, reset):
    """跑一遍样本集：必须有明细，失败项要能说出哪条没达标。"""
    reset()
    report = _post(client, "/ai/eval/run")
    assert report["case_total"] == report["case_passed"] + report["case_failed"]
    assert report["run_no"].startswith("EV-")
    assert report["verdict"] in ("pass", "warn", "block")
    for item in report["items"]:
        if not item["ok"]:
            assert item["failures"], "失败却不给原因，等于要人重跑一遍才能排查"
    # 未配 LLM 时全部降级运行：门禁应该是 warn 而不是 block（降级不是质量回归）
    if report["degraded_count"] == len([i for i in report["items"] if i["kind"] == "run"]):
        assert report["verdict"] == "warn"


def test_eval_run_is_persisted_and_readable(client, reset):
    reset()
    report = _post(client, "/ai/eval/run")
    detail = _get(client, f"/ai/eval/runs/{report['run_no']}")
    assert detail["case_total"] == report["case_total"]
    assert len(detail["items"]) == report["case_total"]
    assert _get(client, "/ai/eval/runs")["items"][0]["run_no"] == report["run_no"]


def test_eval_compare_gives_gate_verdict(client, reset):
    """两次评测对比要能给出上线门禁：新增失败要拦。"""
    reset()
    first = _post(client, "/ai/eval/run")
    second = _post(client, "/ai/eval/run")
    data = _post(client, "/ai/eval/compare", {"base_run_no": first["run_no"], "candidate_run_no": second["run_no"]})
    assert data["verdict"] in ("pass", "warn", "block")
    assert data["reasons"]
    assert "cost" in data and "duration" in data


def test_eval_compare_unknown_run_is_explicit(client, reset):
    reset()
    first = _post(client, "/ai/eval/run")
    data = _post(client, "/ai/eval/compare", {"base_run_no": first["run_no"], "candidate_run_no": "EV-999999"})
    assert data["verdict"] == "unknown"
    assert "EV-999999" in data["reason"]


def test_eval_rejects_unknown_case(client, reset):
    reset()
    response = client.post(f"{BASE}/ai/eval/run", json={"case_nos": ["NOT-A-CASE"]})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-EVAL_CASE_UNKNOWN"


def test_eval_runs_are_cleared_on_reset(client, reset):
    """重置数据集后旧评测报告必须一起清：它们指向已经不存在的快照。"""
    reset()
    _post(client, "/ai/eval/run")
    assert _get(client, "/ai/eval/runs")["items"]
    reset()
    assert _get(client, "/ai/eval/runs")["items"] == []


def test_ai_governance_requires_permission(client, reset, as_role):
    """治理接口不是所有人可见：换到没有 ai:govern 的角色必须 403。"""
    reset()
    as_role("cs_agent")
    response = client.get(f"{BASE}/ai/prompts")
    assert response.status_code == 403
