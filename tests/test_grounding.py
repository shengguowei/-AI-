"""数字落地校验（grounding）：模型不能编数字。

这套护栏的意义在于把「数值不由模型产出」从**字段层**推到**文字层**：
字段里的数字本来就来自计算，但一段结论里冒出来的数字没人管，而人最信的就是那句话。
"""

from __future__ import annotations

from dataclasses import dataclass

from core.agents.base import BaseAgent
from core.agents.grounding import GroundingReport, allowed_numbers, audit_output_texts, audit_text
from core.agents.llm import LLMResult
from core.agents.output import ActionItem, AgentOutput, Evidence, RiskGap

PAYLOAD = {
    "sku": "SKU-A",
    "available_qty": 300,
    "daily_qty": 25,
    "coverage_days": 12.0,
    "first_gap_day": 13,
    "net_qty": 775,
    "ratio": 0.25,
    "as_of": "2026-10-04T08:00:00+00:00",
    "rma_no": "RMA-2026-0088",
    "action_no": "ACT-0001",
}

# ---------------------------------------------------------------- 提取与核对


def test_numbers_present_in_payload_pass():
    report = audit_text("SKU-A 可售 300 件，日均 25 件，覆盖 12 天，第 13 天断货。", PAYLOAD)
    assert report.ok
    assert report.checked == 4


def test_invented_number_is_flagged():
    report = audit_text("建议下单 640 件，可在第 9 天前到货。", PAYLOAD)
    assert report.unsupported == ["640", "9"]


def test_dates_and_codes_are_skipped():
    """日期与单号里的数字不是业务数字，不该被当成"编的"。"""
    report = audit_text("数据截至 2026-10-04，退货单 RMA-2026-0088 已登记，动作 ACT-0001 待审批。", PAYLOAD)
    assert report.ok


def test_percent_form_is_accepted():
    """payload 里给的是 0.25，文字里写 25% 应视为同一件事。"""
    report = audit_text("按 25% 折价测算。", PAYLOAD)
    assert report.ok


def test_thousand_separator_is_normalised():
    payload = {"amount": 1200}
    assert audit_text("涉及金额 1,200 USD。", payload).ok


def test_negative_fact_can_be_quoted_without_sign():
    """净回收为负时 payload 存 -292.8000，文字里写「成本 292.8」不该判成编造。

    符号是方向不是新数值：模型说「移除净回收 -292.8」和「移除成本 292.8」
    引的是同一个已经算出来的数，回落模板只会让读者以为模型算错了。
    """
    payload = {"net_recovery": "-292.8000", "cost": "620.4000"}
    assert audit_text("移除至海外仓净回收 -292.8 USD，成本 620.4 USD。", payload).ok
    assert audit_text("移除方案成本 292.8 USD。", payload).ok
    # Unicode 减号（U+2212）也常见于模型输出，同样要放行
    assert audit_text("移除方案净回收 −292.8 USD。", payload).ok
    # 但真正没出现过的数字仍然要拦
    assert audit_text("移除方案净回收 888.8 USD。", payload).unsupported == ["888.8"]


def test_allowed_numbers_collects_nested_values():
    allowed = allowed_numbers({"a": [1, {"b": "13 天"}], "c": 2.5})
    assert {str(v) for v in allowed} >= {"1", "13", "2.5"}


def test_audit_output_texts_covers_multiple_sections():
    output = AgentOutput(
        run_id="r1",
        agent="a1",
        agent_version="1.0.0",
        conclusion="可售 300 件。",
        actions=[ActionItem(action="补 999 件", qty=999)],
        evidence=[
            Evidence(
                id="EV-0001",
                claim="日均 25 件",
                value=25,
                source_table="t",
                source_pk="p",
                snapshot_version="S1",
            )
        ],
    )
    report = audit_output_texts(output, PAYLOAD)
    assert "999" in report.unsupported


# ---------------------------------------------------------------- explain 路径


@dataclass
class StubLLM:
    text: str
    degraded: bool = False
    name: str = "stub"

    def complete(self, system: str, user: str, fallback: str) -> LLMResult:
        if self.degraded:
            return LLMResult(text=fallback, model=self.name, degraded=True, error="stub_down")
        return LLMResult(text=self.text, model=self.name, tokens_in=10, tokens_out=20)


class _Agent(BaseAgent):
    name = "probe"

    def run(self, ctx, tools, request):  # pragma: no cover - 只测 explain
        raise NotImplementedError


def test_explain_falls_back_when_model_invents_numbers():
    agent = _Agent(StubLLM("建议一次性补 640 件，可覆盖 34 天。"))
    text, result = agent.explain("sys", PAYLOAD, fallback="模板：可售 300 件，覆盖 12 天。")
    assert text.startswith("模板")
    assert result.degraded is True
    assert "numeric_grounding" in (result.error or "")
    assert agent.last_grounding and agent.last_grounding.unsupported


def test_explain_keeps_grounded_text():
    agent = _Agent(StubLLM("可售 300 件，日均 25 件，覆盖 12 天。"))
    text, result = agent.explain("sys", PAYLOAD, fallback="模板")
    assert text.startswith("可售 300")
    assert result.degraded is False
    assert agent.last_grounding.ok


def test_explain_skips_audit_when_already_degraded():
    agent = _Agent(StubLLM("", degraded=True))
    text, result = agent.explain("sys", PAYLOAD, fallback="模板")
    assert text == "模板"
    assert result.degraded is True
    assert agent.last_grounding.checked == 0


# ---------------------------------------------------------------- 端到端


def test_run_reports_grounding_violation(client, reset, monkeypatch):
    """真的跑一次 Agent：模型编数字 → 结论回模板 + 风险清单里出现 numeric_grounding。"""
    reset()
    monkeypatch.setattr(
        "core.agents.runner.get_llm",
        lambda *args, **kwargs: StubLLM("建议下单 888 件，并把到货日压到第 3 天。"),
    )
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["degraded"] is True
    assert any(item["type"] == "numeric_grounding" for item in data["risks_and_gaps"])
    assert data["extra"]["numeric_grounding"]["ok"] is False
    # 编出来的数字不能出现在结论里
    assert "888" not in data["conclusion"]


def test_run_keeps_model_text_when_grounded(client, reset, monkeypatch):
    reset()
    # 先跑一次拿到真实事实，再让模型"只引用这些数字"
    baseline = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    ).json()["data"]
    grounded_text = "SKU-A 当前可售 300 件，按日均 25 件测算，覆盖约 12 天，第 13 天出现缺口。"

    monkeypatch.setattr("core.agents.runner.get_llm", lambda *args, **kwargs: StubLLM(grounded_text))
    response = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    data = response.json()["data"]
    assert data["conclusion"] == grounded_text
    assert data["degraded"] is False
    assert data["extra"]["numeric_grounding"]["ok"] is True
    assert baseline["conclusion"]  # 基线本身是模板，不影响断言


def test_attach_grounding_adds_risk_only_when_violated():
    from core.agents.runner import AgentRunner

    output = AgentOutput(
        run_id="r",
        agent="a",
        agent_version="1.0.0",
        conclusion="c",
        risks_and_gaps=[RiskGap(type="other", detail="d", impact="i")],
    )

    class _A:
        last_grounding = GroundingReport(checked=2, unsupported=["888"])

    AgentRunner._attach_grounding(_A(), output)
    assert [item.type for item in output.risks_and_gaps] == ["other", "numeric_grounding"]
    assert output.extra["numeric_grounding"]["unsupported"] == ["888"]

    class _OkAgent:
        last_grounding = GroundingReport(checked=3)

    ok_output = AgentOutput(run_id="r", agent="a", agent_version="1.0.0", conclusion="c")
    AgentRunner._attach_grounding(_OkAgent(), ok_output)
    assert ok_output.risks_and_gaps == []
    assert ok_output.extra["numeric_grounding"]["ok"] is True


# ---------------------------------------------------------------- 提示词前置


def test_grounding_hint_lists_allowed_numbers():
    from core.agents.grounding import grounding_hint

    hint = grounding_hint({"available_qty": 300, "ratio": 0.25})
    assert "300" in hint and "0.25" in hint
    assert "不要新造" in hint


def test_grounding_hint_falls_back_to_discipline_when_many_numbers():
    """数字太多就不列了，token 不划算，只强调纪律。"""
    from core.agents.grounding import grounding_hint

    hint = grounding_hint({f"k{i}": i for i in range(1, 60)})
    assert "不要新造" in hint
    assert hint.count("、") == 0


def test_grounding_hint_handles_empty_facts():
    from core.agents.grounding import grounding_hint

    assert "不得自行计算" in grounding_hint({})
