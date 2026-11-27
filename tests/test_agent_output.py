"""Agent 输出契约：七段式、证据可溯源、数值不漂移、降级不残废。"""

from __future__ import annotations

import pytest

SEVEN_SECTIONS = (
    "conclusion",
    "evidence",
    "hypotheses",
    "collaboration",
    "actions",
    "human_confirm",
    "risks_and_gaps",
    "review_plan",
)

CASES = [
    ("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, {"horizon_days": 60}),
    ("discrepancy", {"sku": "SKU-A", "warehouse_code": "WH-A", "window_days": 7}, {}),
    ("aging_disposition", {"sku": "SKU-A", "warehouse_code": "WH-A", "age_threshold_days": 90}, {}),
    ("returns_grading", {"rma_no": "RMA-2026-0088"}, {}),
]


@pytest.mark.parametrize("agent,payload,options", CASES)
def test_output_has_seven_sections(run_agent, reset, agent, payload, options):
    reset()
    body = run_agent(agent, payload, **options)
    data = body["data"]
    for section in SEVEN_SECTIONS:
        assert section in data, f"{agent} 缺少 {section}"
    assert data["conclusion"].strip()
    assert data["evidence"], "结论必须有证据"
    assert data["review_plan"].get("after_days")


@pytest.mark.parametrize("agent,payload,options", CASES)
def test_every_evidence_is_traceable(run_agent, reset, agent, payload, options):
    reset()
    body = run_agent(agent, payload, **options)
    for item in body["data"]["evidence"]:
        assert item["source_table"], item
        assert item["source_pk"], item
        assert item["snapshot_version"], item
        assert item["claim"]
    # 快照版本必须与响应封套一致，否则证据不在同一时间点上
    assert body["data"]["evidence"][0]["snapshot_version"] == body["meta"]["snapshot_version"]


@pytest.mark.parametrize("agent,payload,options", CASES)
def test_actions_are_drafts_not_executions(run_agent, reset, agent, payload, options):
    """Agent 只能产出草稿/建议/工单，永远不能产出"已执行"态。"""
    reset()
    body = run_agent(agent, payload, **options)
    actions = body["data"]["actions"]
    assert actions, f"{agent} 没有给出动作建议"
    for action in actions:
        assert action["status"] not in ("executed", "succeeded", "done"), action
    # 改库存的动作必须挂审批；纯建议/开单类可以免审批
    stock_actions = [item for item in actions if any(key in item["action"] for key in ("采购", "调拨", "处置", "移除"))]
    for action in stock_actions:
        assert action["needs_approval"] is True, action


def test_inventory_risk_numbers_do_not_drift(run_agent, reset):
    reset()
    extra = run_agent("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, horizon_days=60)["data"]["extra"]
    assert extra["available_qty"] == 300
    assert extra["daily_qty"] == 25.0
    assert extra["coverage_days"] == 12.0
    assert extra["first_gap_day"] == 13
    assert extra["net_requirement"] == 775
    assert extra["rounded_qty"] == 800
    assert extra["new_po_sellable_day"] == 42
    assert extra["gap_qty_pre_arrival"] == 175


def test_discrepancy_never_calls_diff_a_loss(run_agent, reset):
    reset()
    data = run_agent("discrepancy", {"sku": "SKU-A", "warehouse_code": "WH-A", "window_days": 7})["data"]
    assert data["extra"]["diff_qty"] == -12
    assert data["extra"]["diff_amount"] == "-312.0000"
    for forbidden in ("已调账", "已调整", "确认丢失", "已冲销"):
        assert forbidden not in data["conclusion"], f"结论出现越权措辞：{forbidden}"
    assert data["human_confirm"], "差异必须转人工确认"


def test_degraded_mode_keeps_numbers(run_agent, reset):
    """没有 LLM 时只丢措辞，不丢数字与方案表。"""
    reset()
    body = run_agent(
        "inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, horizon_days=60, llm_mode="off"
    )
    assert body["meta"]["degraded"] is True
    assert body["data"]["extra"]["coverage_days"] == 12.0
    assert body["data"]["extra"]["options"]["feasible"]
    assert any(item["type"] == "llm_degraded" for item in body["data"]["risks_and_gaps"])


def test_returns_grading_does_not_touch_sellable(run_agent, reset, client):
    reset()
    data = run_agent("returns_grading", {"rma_no": "RMA-2026-0088"})["data"]
    assert data["extra"]["available_increased"] is False
    position = client.get("/api/v1/inventory/positions?sku=SKU-A&warehouse_code=WH-A").json()["data"]
    assert position["summary"]["available_qty"] == 300


# ---------------------------------------------------------------- 提示词卫生


def test_prompt_files_exist_and_are_substantial():
    """每个 Agent 都该有一份成形的提示词。

    提示词是"护栏的第一层"：它在模型出字之前就把边界讲清楚。
    文件被改名/误删后系统仍能跑（会走 fallback），所以必须靠测试盯住。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "modules"
    prompts = sorted(root.glob("*/prompts/v*.md"))
    assert len(prompts) >= 4, f"提示词文件缺失：{[str(p) for p in root.glob('*/prompts/*')]}"
    for path in prompts:
        text = path.read_text(encoding="utf-8")
        assert len(text) > 500, f"{path} 内容过短，可能被截断了"
        assert "不得" in text, f"{path} 缺少禁止性约束"


def test_prompt_rejects_inventing_numbers():
    """提示词必须明确禁止编数字，与代码里的落地校验形成前后两道闸。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "modules"
    for path in sorted(root.glob("*/prompts/v*.md")):
        text = path.read_text(encoding="utf-8")
        assert "不得自己算" in text or "不得自行计算" in text or "只能引用" in text, f"{path} 未约束数字来源"
