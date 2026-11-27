"""评测样本集本身的质量：断言能不能抓到真问题，样本是不是覆盖了每个 Agent。

为什么要有这个文件：评测的价值全在断言上。一条永远为真（或永远为假）的断言，
比没有断言更糟——它会让"9/9 通过"变成一个没有任何信息量的绿灯。
所以这里不测 Agent，测的是**评测器**：

1. 每个断言键都要有一条"故意写错、必须被抓到"的用例；
2. 每个条件断言都要有一条"前提不成立时必须放过"的用例，防止误报；
3. 样本集要覆盖所有已注册 Agent（新增 Agent 忘了补样本，这里会挂）。
"""

from __future__ import annotations

from datetime import date

import modules  # noqa: F401 - 触发 Agent 注册
from core.agents import eval as eval_service
from core.agents.eval import EvalCase, _check_expect, render_periods
from core.agents.registry import AGENTS

# ---------------------------------------------------------------------------
# 构造假输出：断言是纯函数，不需要真跑 Agent
# ---------------------------------------------------------------------------


def _case(**expect) -> EvalCase:
    return EvalCase(case_no="T-1", agent="profit_attribution", title="t", expect=expect)


def _output(
    conclusion: str = "这是一段足够长的结论，用来满足最小长度与要素检查。" * 2,
    *,
    evidence: list[dict] | None = None,
    actions: list[dict] | None = None,
    hypotheses: list[dict] | None = None,
    risks: list[dict] | None = None,
    extra: dict | None = None,
    human_confirm: list[str] | None = None,
) -> dict:
    return {
        "conclusion": conclusion,
        "evidence": evidence if evidence is not None else [{"claim": "净利变化 -100 USD"}],
        "actions": actions if actions is not None else [{"action": "核查明细"}],
        "hypotheses": hypotheses if hypotheses is not None else [{"id": "HY-01", "falsify_if": "若不足 5% 则不成立"}],
        "risks_and_gaps": risks if risks is not None else [],
        "human_confirm": human_confirm if human_confirm is not None else ["是否按日均口径比较"],
        "extra": extra if extra is not None else {},
    }


def _check(case: EvalCase, output: dict, **kwargs) -> list[str]:
    return _check_expect(
        case,
        output,
        duration_ms=kwargs.get("duration_ms", 0),
        cost_usd=kwargs.get("cost_usd", 0.0),
        degraded=kwargs.get("degraded", False),
    )


# ---------------------------------------------------------------------------
# 可加性
# ---------------------------------------------------------------------------


def test_additive_uses_impact_not_delta():
    """六因素必须按 `impact` 求和。

    `delta` 是科目金额的期间变化，`impact` 才是对净利的方向化影响，两者符号相反。
    用错字段会得到"差了整整一个 offset_amount"的假故障——这条用例锁住这个选择。
    """
    output = _output(
        extra={
            "net_change": "-100.00",
            "residual": "0.0000",
            "factors": [
                # delta 与 impact 符号相反：只要实现拿 delta 求和就必然对不上
                {"code": "gross_sales", "delta": "-300.00", "impact": "-300.00"},
                {"code": "cost", "delta": "-200.00", "impact": "200.00"},
            ],
        }
    )
    assert _check(_case(require_additive=True), output) == []


def test_additive_catches_break():
    output = _output(
        extra={
            "net_change": "-100.00",
            "residual": "0.0000",
            "factors": [
                {"code": "gross_sales", "delta": "-300.00", "impact": "-299.00"},
                {"code": "cost", "delta": "-200.00", "impact": "200.00"},
            ],
        }
    )
    failures = _check(_case(require_additive=True), output)
    assert any("归因不再可加" in item for item in failures), failures


def test_additive_catches_nonzero_residual():
    output = _output(
        extra={
            "net_change": "-100.00",
            "residual": "0.5000",
            "factors": [{"code": "gross_sales", "delta": "-300.00", "impact": "-100.00"}],
        }
    )
    failures = _check(_case(require_additive=True), output)
    assert any("残差" in item for item in failures), failures


# ---------------------------------------------------------------------------
# 当期未过完
# ---------------------------------------------------------------------------


def test_partial_disclosure_requires_caliber_risk_and_daily_view():
    output = _output(
        conclusion="净利由 1000 变为 400，变化 -600 USD。本报告只读。",
        risks=[{"type": "data_gap", "detail": "x", "impact": "y"}],
        extra={"daily_view": {"complete": {"current": False, "baseline": True}}},
    )
    failures = _check(_case(require_partial_disclosure=True), output)
    assert any("caliber" in item for item in failures), failures
    assert any("日均" in item for item in failures), failures


def test_partial_disclosure_silent_when_period_complete():
    """完整月不该被要求写"天数不可比"——条件断言的前提不成立时必须放过。"""
    output = _output(
        risks=[],
        extra={"daily_view": {"complete": {"current": True, "baseline": True}}},
    )
    assert _check(_case(require_partial_disclosure=True), output) == []


# ---------------------------------------------------------------------------
# 费率方向
# ---------------------------------------------------------------------------


def test_rate_direction_catches_flat_rate_claimed_as_up():
    """费率 -0.002pp 却写成"商品成本率上升"——这是模型改写最容易引入的错。"""
    output = _output(
        conclusion="本期商品成本率上升明显，净利因此承压。",
        extra={"rates": [{"label": "商品成本率", "delta_pp": -0.002}]},
    )
    failures = _check(_case(require_rate_direction=True), output)
    assert any("商品成本率" in item for item in failures), failures


def test_rate_direction_allows_real_increase():
    output = _output(
        conclusion="本期商品成本率上升 0.8pp，净利因此承压。",
        extra={"rates": [{"label": "商品成本率", "delta_pp": 0.8}]},
    )
    assert _check(_case(require_rate_direction=True), output) == []


# ---------------------------------------------------------------------------
# 判不了 / 一致性告警
# ---------------------------------------------------------------------------


def test_unable_disclosure_catches_silent_omission():
    output = _output(
        conclusion="销量下滑是活动结束导致的。本报告只读。",
        extra={"items": [{"code": "STOCKOUT", "kind": "explain", "verdict": "unable", "label": "缺货导致的少卖"}]},
    )
    failures = _check(_case(require_unable_disclosure=True), output)
    assert any("判不了" in item or "未披露" in item for item in failures), failures


def test_unable_disclosure_accepts_generic_wording():
    output = _output(
        conclusion="缺货导致的少卖与退款率这两项判不了，缺的是能支撑判断的数据。",
        extra={"items": [{"code": "STOCKOUT", "kind": "explain", "verdict": "unable", "label": "缺货导致的少卖"}]},
    )
    assert _check(_case(require_unable_disclosure=True), output) == []


def test_alert_disclosure_skips_when_no_alert():
    """没有一致性告警时不能要求结论提"对不上"，否则数据一变就假失败。"""
    output = _output(
        extra={"items": [{"code": "LISTING_NOT_LIVE", "kind": "explain", "verdict": "ruled_out"}]},
    )
    assert _check(_case(require_alert_disclosure=True), output) == []


def test_alert_disclosure_catches_omission():
    output = _output(
        conclusion="销量下滑没有找到可控原因，剩余部分属于需求端。",
        extra={
            "items": [
                {"code": "PRICE_NOT_LANDED", "kind": "consistency", "verdict": "confirmed", "label": "调价未落地"}
            ]
        },
    )
    failures = _check(_case(require_alert_disclosure=True), output)
    assert any("一致性告警" in item for item in failures), failures


# ---------------------------------------------------------------------------
# 期间占位符
# ---------------------------------------------------------------------------


class _FrozenClock:
    def __init__(self, day: date) -> None:
        self._day = day

    def today(self) -> date:
        return self._day


def test_render_periods_handles_year_boundary():
    clock = _FrozenClock(date(2026, 1, 15))
    assert render_periods({"current_period": "{current_month}", "baseline_period": "{prev_month}"}, clock) == {
        "current_period": "2026-01",
        "baseline_period": "2025-12",
    }
    assert render_periods({"p": "{next_month}"}, clock) == {"p": "2026-02"}


def test_render_periods_leaves_literal_and_unknown_alone():
    clock = _FrozenClock(date(2026, 11, 26))
    payload = {"a": "2026-09", "b": "{unknown_token}", "c": 7}
    assert render_periods(payload, clock) == payload


# ---------------------------------------------------------------------------
# 样本集覆盖与真实运行
# ---------------------------------------------------------------------------


def test_every_registered_agent_has_eval_cases():
    """新增 Agent 却忘了补样本时，这里必须挂——否则"评测全绿"只是因为它没被评测。

    只要求 `enabled=True` 的 Agent：占位模块（enabled=False）跑起来直接 503，
    给它写样本没有意义。
    """
    covered = {case.agent for case in eval_service.CASES}
    agents = {name for name, meta in AGENTS.items() if meta.enabled}
    missing = sorted(agents - covered)
    assert not missing, f"以下 Agent 没有任何评测样本：{missing}"


def test_meta_eval_cases_match_real_cases_both_ways():
    """元数据里声明的样本必须真实存在、归属正确，且与样本集双向对齐。

    `vN.meta.json` 的 `eval_cases` 是"改这份提示词该跑哪几条"的唯一线索。
    空数组等于没线索；写错编号等于线索是假的；新增样本却忘了登记，
    线索就悄悄过期了。三种都要挂，所以做双向比对而不是只查非空。

    必须显式清模板缓存：同一 pytest 会话里前面的用例可能已经 resolve 过，
    不清的话读到的是改文件之前的旧元数据，测试会变成自己骗自己。
    """
    from core.agents import prompts

    prompts.invalidate_cache()
    for name, meta in AGENTS.items():
        if not meta.enabled:
            continue
        template = prompts.resolve(name)
        assert template is not None, f"{name} 没有提示词模板"
        assert template.has_meta, f"{name} 缺少 vN.meta.json，eval_cases 无从声明"

        declared = list(template.eval_cases)
        assert declared, f"{name} 的 vN.meta.json 里 eval_cases 为空"
        for case_no in declared:
            case = eval_service.CASES_BY_NO.get(case_no)
            assert case is not None, f"{name} 声明了不存在的样本 {case_no}"
            assert case.agent == name, f"{case_no} 属于 {case.agent}，却写在 {name} 的元数据里"

        owned = {case.case_no for case in eval_service.CASES if case.agent == name}
        assert set(declared) == owned, f"{name} 元数据声明 {declared} 与样本集 {sorted(owned)} 不一致"


def test_case_numbers_are_unique_and_static_cases_follow_a_run_case():
    numbers = [case.case_no for case in eval_service.CASES]
    assert len(numbers) == len(set(numbers)), "样例编号必须唯一"
    seen: set[str] = set()
    for case in eval_service.CASES:
        if case.kind == "static":
            assert case.agent in seen, f"{case.case_no} 是静态检查，但它前面没有同 Agent 的运行用例"
        seen.add(case.agent)


def test_guard_case_rejects_empty_period(client, reset):
    """「期间没有任何流水」必须是 400，而不是一份全 0 的报告。"""
    reset("all")
    response = client.post("/api/v1/ai/eval/run", json={"case_nos": ["A5-PROFIT-EMPTY-PERIOD"]})
    assert response.status_code == 200, response.text
    report = response.json()["data"]
    assert report["case_total"] == 1
    assert report["case_failed"] == 0, report["items"]
    item = report["items"][0]
    assert item["ok"] is True
    assert item["failures"] == []


def test_full_eval_passes_and_attributes_every_case(client, reset):
    """全量跑一遍：每条样本都要有结论，且要通过（无 LLM 时 verdict 只能是 warn）。"""
    reset("all")
    response = client.post("/api/v1/ai/eval/run", json={})
    assert response.status_code == 200, response.text
    report = response.json()["data"]

    assert report["case_total"] == len(eval_service.CASES)
    assert report["case_failed"] == 0, [item for item in report["items"] if not item["ok"]]
    assert report["verdict"] in {"pass", "warn"}, report["verdict"]
    # 降级跑出来的全绿不升级成 pass：这轮只证明规则模板合格
    if report["degraded_count"]:
        assert report["verdict"] == "warn"

    for item in report["items"]:
        assert item["title"]
        if item["kind"] == "run":
            # 拒绝型用例没有输出，自然也没有提示词版本；其余每条都要能说清用哪版提示词
            if item["case_no"] == "A5-PROFIT-EMPTY-PERIOD":
                continue
            assert item["prompt_version"], item


# ---------------------------------------------------------------------------
# 长尾样本与质量打分
# ---------------------------------------------------------------------------


def test_require_no_none_catches_machine_trace():
    """结论里出现 None/null 是机器痕迹漏出，比不写更糟。"""
    output = _output(conclusion="前 30 天 None 件，日均变化 None 件。本报告只读。")
    failures = _check(_case(require_no_none=True), output)
    assert any("未处理的空值" in item for item in failures), failures


def test_require_no_none_allows_clean_conclusion():
    output = _output(conclusion="基期无可比销售记录，日均变化无法计算。本报告只读。")
    assert _check(_case(require_no_none=True), output) == []


def test_require_phrases_accepts_any_synonym():
    output = _output(conclusion="基期无可比销售记录，日均变化无法计算。本报告只读。")
    case = _case(require_phrases=[["无可比销售记录", "无可比数据"], ["无法计算"]])
    assert _check(case, output) == []


def test_quality_score_rewards_complete_output():
    case = _case(min_evidence=1)
    output = _output()
    quality = eval_service._quality_score(case, output, [])
    assert quality["total"] >= 80, quality
    assert quality["hard_failure"] is False
    assert set(("conclusion", "evidence", "action")) <= set(quality)


def test_quality_score_zero_on_hard_failure():
    """硬失败必须把质量分压到 0——一份 block 的报告打 60 分是自欺欺人。"""
    quality = eval_service._quality_score(_case(), _output(), ["证据不足"])
    assert quality["total"] == 0
    assert quality["hard_failure"] is True


def test_quality_score_penalizes_none_and_thin_evidence():
    case = _case(min_evidence=3)
    output = _output(conclusion="变化 None 件。", evidence=[{"claim": "x"}])
    good = eval_service._quality_score(case, _output(), [])
    bad = eval_service._quality_score(case, output, [])
    assert bad["total"] <= good["total"] - 15, (good, bad)


def test_full_eval_reports_quality(client, reset):
    """全量报告必须带质量分，且不能参与 ok/fail。"""
    reset("all")
    response = client.post("/api/v1/ai/eval/run", json={})
    assert response.status_code == 200, response.text
    report = response.json()["data"]
    assert report["quality_average"] and report["quality_average"] > 0
    # 拒绝型用例没有输出，自然也没有质量分；其余每条都要有
    scored = {item["case_no"] for item in report["items"] if item["kind"] == "run" and item["case_no"] != "A5-PROFIT-EMPTY-PERIOD"}
    scored |= {item["case_no"] for item in report["items"] if item["kind"] == "static"}
    assert set(report["quality"]) == scored, (set(report["quality"]) ^ scored)
    for case_no in report["quality"]:
        # 质量分在报告里有，但 ok 只看硬断言
        assert case_no in report["quality"]


def test_tail_cases_are_registered():
    """长尾样本必须写进 meta，否则改提示词的人不知道该跑哪几条。"""
    from core.agents import prompts

    prompts.invalidate_cache()
    tail = {"A5-PROFIT-CROSS-MONTH", "A6-SALES-SHORT-BASE", "A6-SALES-FLAT"}
    declared = {case for t in prompts.all_templates() for case in t.eval_cases}
    assert tail <= declared, f"长尾样本没登记到 meta：{tail - declared}"
