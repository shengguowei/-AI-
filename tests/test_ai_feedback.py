"""业务效果回流：建议被怎么用、用了有没有用。

对应技术路线第五阶段与 10.1「运营记录」——PDF 原话：
没有运营结果记录，评分体系永远只能依赖模型自评。

这组用例守的是三条不能退让的边界：
1. 改了必须说改了什么、为什么改（否则"建议系统性偏高"这个信号会丢）；
2. 基线必须决策当下抓（事后补的基线等于自己给自己打分）；
3. 样本不足就标不足（三条数据算出的有效率会被当结论用）。
"""

from __future__ import annotations

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _post(client, path: str, payload: dict | None = None, expect: int = 200) -> dict:
    response = client.post(f"{BASE}{path}", json=payload or {})
    assert response.status_code == expect, response.text
    return response.json()


def _run(client, agent: str, payload: dict, **options) -> dict:
    response = client.post(
        f"{BASE}/agents/{agent}/run",
        json={"input": payload, "trigger": "pytest", "options": options},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _run_inventory(client) -> str:
    data = _run(client, "inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, horizon_days=60)
    return data["meta"]["run_id"]


def test_adopt_outcome_captures_baseline_at_decision_time(client, reset):
    """照做：登记时必须抓到决策当下的指标基线，之后才有得比。"""
    reset()
    run_id = _run_inventory(client)
    data = _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_type": "sku",
            "entity_key": "SKU-A",
            "decision": "adopted",
            "entity": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )["data"]
    assert data["decision"] == "adopted"
    assert data["baseline"], "没有基线这条永远判不出效果"
    assert "days_of_supply" in data["baseline"]
    assert data["verdict"] == "pending"


def test_modified_without_changes_is_rejected(client, reset):
    """「修改后采纳」却不写改了什么，等于把最有价值的反馈丢掉。"""
    reset()
    run_id = _run_inventory(client)
    response = client.post(
        f"{BASE}/ai/outcomes",
        json={
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "modified",
            "reason": "建议量偏高，按 600 下单",
        },
    )
    assert response.status_code == 400, response.text
    assert "改了哪些字段" in response.json()["error"]["message"]


def test_reject_without_reason_is_rejected(client, reset):
    """拒绝必须给原因：没有原因的拒绝无法用于改进，只是情绪。"""
    reset()
    run_id = _run_inventory(client)
    response = client.post(
        f"{BASE}/ai/outcomes",
        json={"run_id": run_id, "agent": "inventory_risk", "entity_key": "SKU-A", "decision": "rejected"},
    )
    assert response.status_code == 400, response.text


def test_modified_keeps_before_after_values(client, reset):
    """改前值 / 改后值必须留下来——「打六折照做」是信号，不是噪声。"""
    reset()
    run_id = _run_inventory(client)
    data = _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "modified",
            "reason": "资金紧张，先按六成下单",
            "changes": [{"field": "qty", "before": 800, "after": 480}],
            "entity": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )["data"]
    assert data["changes"][0]["before"] == 800
    assert data["changes"][0]["after"] == 480
    assert data["reason"]


def test_measure_gives_verdict_with_note(client, reset):
    """复盘必须给出判定，并且说明怎么判的——只有 effective/ineffective 等于没解释。"""
    reset()
    run_id = _run_inventory(client)
    created = _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "adopted",
            "entity": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )["data"]
    measured = _post(client, f"/ai/outcomes/{created['outcome_no']}/measure")["data"]
    assert measured["verdict"] in ("effective", "ineffective", "unknown")
    assert measured["verdict_note"], "判定必须带理由"
    assert measured["actual"], "复盘要把实际指标存下来"
    assert measured["measured_at"]


def test_rejected_outcome_is_not_blamed_for_effect(client, reset):
    """没采纳的建议不该背"效果不好"这口锅——它压根没被执行过。"""
    reset()
    run_id = _run_inventory(client)
    created = _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "rejected",
            "reason": "与运营排期冲突，下月再议",
        },
    )["data"]
    measured = _post(client, f"/ai/outcomes/{created['outcome_no']}/measure")["data"]
    assert measured["verdict"] == "unknown"
    assert "不参与效果归因" in measured["verdict_note"]


def test_summary_reports_sample_size_and_enough_flag(client, reset):
    """汇总必须带样本量与"够不够"标记：三条数据的 67% 是噪声不是指标。"""
    reset()
    run_id = _run_inventory(client)
    _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "adopted",
            "entity": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )
    summary = _get(client, "/ai/outcomes/summary")
    assert summary["total"] == 1
    assert summary["adoption"]["rate"] == 1.0
    assert summary["adoption"]["enough_sample"] is False, "一条数据不能算采纳率"
    assert summary["min_sample"] >= 5
    assert summary["by_agent"][0]["agent"] == "inventory_risk"


def test_effective_rate_uses_measured_as_denominator(client, reset):
    """有效率的分母是"已复盘的"，把没复盘的算进去等于把待判定当成没效果。"""
    reset()
    run_id = _run_inventory(client)
    # 一条未复盘（pending）
    _post(
        client,
        "/ai/outcomes",
        {
            "run_id": run_id,
            "agent": "inventory_risk",
            "entity_key": "SKU-A",
            "decision": "adopted",
            "entity": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )
    summary = _get(client, "/ai/outcomes/summary")
    assert summary["effect"]["measured"] == 0
    assert summary["effect"]["rate"] is None, "没有已复盘样本就不该给出有效率"
    assert summary["effect"]["pending"] >= 1


def test_outcomes_are_filterable(client, reset):
    """按决策/判定过滤：运营要能单独看"被我否掉的那批"。"""
    reset()
    run_id = _run_inventory(client)
    _post(
        client,
        "/ai/outcomes",
        {"run_id": run_id, "agent": "inventory_risk", "entity_key": "SKU-A", "decision": "rejected", "reason": "预算已用完"},
    )
    rows = _get(client, "/ai/outcomes?decision=rejected")
    assert len(rows) == 1
    assert rows[0]["decision"] == "rejected"
    assert _get(client, "/ai/outcomes?decision=adopted") == []


def test_outcome_reset_clears_with_dataset(client, reset):
    """重置数据集时效果回流记录必须一起清：记录指向已删的 run，留着就是不可解释的历史。"""
    reset()
    run_id = _run_inventory(client)
    _post(
        client,
        "/ai/outcomes",
        {"run_id": run_id, "agent": "inventory_risk", "entity_key": "SKU-A", "decision": "adopted"},
    )
    assert _get(client, "/ai/outcomes") != []
    reset()
    assert _get(client, "/ai/outcomes") == []
