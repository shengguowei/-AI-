"""A5 利润归因：计算契约、只读约束、期间可比性。

这个文件最想守住的三件事：

1. **归因是精确的。** 六项影响之和必须等于净利变化，残差恒为 0。
   这不是数值精度问题，是"公式必须是纯加性"的结构保证——一旦有人把某项改成
   `收入 × 费率` 这种乘法形式，残差会立刻非 0。
2. **它真的不改账。** 不是靠"我们没写"，而是跑完之后逐表比对金额与行数。
3. **当期没过完时不能装没事。** 金额在跌、日均在涨，是每个月三分之二时间都存在的
   状态，结论里必须把这件事说出来，并且结论方向要跟着日均走。
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from core.calc.profit import ProfitBook, attribute, channel_contribution, rate_bridge

Z = Decimal("0")


@pytest.fixture(scope="module")
def fin(client):
    """全量重置：财务单据只挂在 `dataset="all"` 这一支上。

    单数据集重置是给用例调试用的，不该顺手塞一堆单据进去——这条约定
    在 test_finance_ops.py 里已经定过，这里沿用同一语义。踩过一次：
    用 `reset()` 跑归因，库里的渠道日汇总全是 0，Agent 直接报"两期均无记录"。
    """
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return client


def _book(period: str, *, gross=0, refund=0, cost=0, fee=0, ad=0, expense=0) -> ProfitBook:
    return ProfitBook(
        period=period,
        gross=Decimal(str(gross)),
        refund=Decimal(str(refund)),
        cost=Decimal(str(cost)),
        fee=Decimal(str(fee)),
        ad=Decimal(str(ad)),
        expense=Decimal(str(expense)),
    )


# ---------------------------------------------------------------------------
# 计算契约
# ---------------------------------------------------------------------------


def test_six_factors_sum_to_net_change():
    """六项影响之和 = 净利变化，残差为 0。给一组有正有负的数，确保抵消也算对。"""
    current = _book("2026-10", gross=39640.04, refund=1984.78, cost=21654.34, fee=4525.04, ad=3164.82, expense=4875.72)
    baseline = _book("2026-09", gross=205035.15, refund=10268.32, cost=112008.07, fee=23406.48, ad=16376.29, expense=25547.37)
    result = attribute(current, baseline)

    assert result.residual == Z
    total = sum((item.impact for item in result.factors), Z)
    assert total == result.net_change
    assert result.net_change == current.net_profit - baseline.net_profit


def test_factor_signs_follow_the_pnl_formula():
    """退款、成本、费用增加都会让净利变少——符号写反了，归因会给出完全相反的结论。"""
    current = _book("2026-10", gross=100, refund=10, cost=40, fee=10, ad=5, expense=5)
    baseline = _book("2026-09", gross=100, refund=5, cost=40, fee=10, ad=5, expense=5)
    result = attribute(current, baseline)
    refund = next(item for item in result.factors if item.code == "refund")
    assert refund.delta == Decimal("5")
    assert refund.impact == Decimal("-5")  # 退款多了 5，净利少 5


def test_share_can_exceed_100_but_movement_share_cannot():
    """单项影响远大于净变化时，share 会超过 1；share_of_movement 必须仍在 0–1。

    这正是演示库里 9→10 月的情形：成交额掉 16.5 万、成本费用又省回 15 万，
    净利只掉 1.4 万。直接念"成交额解释了 1182% 的下跌"没人听得懂。
    """
    current = _book("2026-10", gross=39640, refund=1984, cost=21654, fee=4525, ad=3164, expense=4875)
    baseline = _book("2026-09", gross=205035, refund=10268, cost=112008, fee=23406, ad=16376, expense=25547)
    result = attribute(current, baseline)

    top = result.factors[0]
    assert abs(top.share) > 1
    for item in result.factors:
        assert 0 <= item.share_of_movement <= 1
    assert sum(item.share_of_movement for item in result.factors) == 1.0


def test_gross_movement_and_offset_are_reported():
    """总变动幅度与被抵消金额要单独给出，否则"净利只掉了 1.4 万"会被误读成"这个月还算稳"。"""
    current = _book("2026-10", gross=39640, cost=21654, fee=4525, ad=3164, expense=4875)
    baseline = _book("2026-09", gross=205035, cost=112008, fee=23406, ad=16376, expense=25547)
    result = attribute(current, baseline)

    assert result.gross_movement > abs(result.net_change)
    assert result.offset_amount == result.gross_movement - abs(result.net_change)


def test_zero_change_gives_no_share():
    """两期完全一样时，占比没有意义，返回 None 而不是 0 或 100%。"""
    book = _book("2026-10", gross=100, refund=1, cost=40, fee=10, ad=5, expense=5)
    result = attribute(book, book)
    assert result.net_change == Z
    assert all(item.share is None for item in result.factors)


def test_refund_rate_uses_gross_as_denominator():
    """退款率的分母是成交额，不是收入。用收入当分母会得到一个"越高越糟"的怪数。"""
    current = _book("2026-10", gross=200, refund=10, cost=100, fee=10, ad=10, expense=10)
    baseline = _book("2026-09", gross=100, refund=5, cost=50, fee=5, ad=5, expense=5)
    result = rate_bridge(current, baseline)
    refund = next(row for row in result.rows if row.code == "refund")
    assert refund.denominator == "成交额"
    assert refund.rate_current == 0.05  # 10 / 200


def test_rate_bridge_handles_empty_revenue():
    """收入为 0 时不能除零，也不能给 0——那会被读成"费率是 0"，与"无法计算"是两回事。"""
    result = rate_bridge(_book("2026-10"), _book("2026-09", gross=100, cost=50))
    cost = next(row for row in result.rows if row.code == "cost")
    assert cost.rate_current is None


def test_channel_contribution_marks_new_and_dropped():
    current = {"Amazon": _book("2026-10", gross=100, cost=50), "TikTok": _book("2026-10", gross=50, cost=20)}
    baseline = {"Amazon": _book("2026-09", gross=80, cost=40), "Shopify": _book("2026-09", gross=30, cost=10)}
    result = channel_contribution(current, baseline)
    assert result.new_channels == ["TikTok"]
    assert result.dropped_channels == ["Shopify"]
    assert sum(row.net_change for row in result.channels) == result.net_change


# ---------------------------------------------------------------------------
# Agent 端到端
# ---------------------------------------------------------------------------


def _finance_fingerprint(client) -> tuple[str, int]:
    """财务面的指纹：利润报表原文 + 总账流水条数。跑 Agent 前后必须一致。"""
    profit = client.get("/api/v1/finance/reports/profit", params={"months": 4}).json()["data"]
    ledger = client.get("/api/v1/finance/ledger").json()["data"]
    return json.dumps(profit, sort_keys=True, ensure_ascii=False), len(ledger.get("items", []))


def test_agent_returns_full_output_and_is_read_only(fin, run_agent, client):
    before = _finance_fingerprint(client)

    payload = run_agent("profit_attribution", {})
    data = payload["data"]

    assert data["status"] in ("succeeded", "degraded")
    assert data["conclusion"]
    assert data["evidence"], "归因必须带证据"
    assert data["hypotheses"], "归因必须带可反证的假设"
    # 每条假设都必须能被执行——没有反证条件的假设等于结论
    for item in data["hypotheses"]:
        assert item["falsify_if"].strip()
        assert 0 <= item["confidence"] <= 1
    assert data["extra"]["residual"] == "0.0000"

    after = _finance_fingerprint(client)
    assert before == after, "归因改变了财务数据，违反只读约束"


def test_agent_tools_are_all_read_only():
    """白名单里不能出现 action 类工具。

    这不是形式检查：只要有一个写工具，这个 Agent 的每一次幻觉都可能落到账上。
    """
    from core.tools.registry import TOOLS
    from modules.profit_attribution import META

    for name in META.allowed_tools:
        spec = TOOLS[name]
        assert spec.type in ("query", "calc"), f"{name} 不是只读工具"
        assert spec.read_only is True


def test_partial_period_is_flagged_in_risks(fin, run_agent, client):
    """当期没过完时必须登记口径风险。默认期间会跳过未完整月，这里显式指定当月。"""
    profit = client.get("/api/v1/finance/reports/profit", params={"months": 4}).json()["data"]
    periods = [item["period"] for item in profit["items"]]
    assert len(periods) >= 2
    current, baseline = periods[-1], periods[-2]

    data = run_agent(
        "profit_attribution", {"current_period": current, "baseline_period": baseline}
    )["data"]

    types = {item["type"] for item in data["risks_and_gaps"]}
    if data["extra"]["daily_view"].get("complete", {}).get("current") is False:
        assert "caliber" in types, "当期未过完却没有登记口径风险"


def test_agent_reports_period_notes_when_it_skips_incomplete_month(fin, run_agent):
    """默认跳过未完整月这件事必须被说出来，否则用户会以为系统在比较当月。"""
    data = run_agent("profit_attribution", {})["data"]
    notes = data["extra"]["notes"]
    daily = data["extra"]["daily_view"]
    assert daily, "归因应同时给出日均口径"
    if daily["complete"]["current"] is False:
        assert any("未过完" in note for note in notes)


def test_evidence_source_row_is_resolvable(fin, run_agent, client):
    """证据的 source_pk 必须能在源表里查到东西，否则"可反查"是句空话。"""
    data = run_agent("profit_attribution", {})["data"]
    resolved = 0
    for item in data["evidence"]:
        response = client.get(f"/api/v1/evidence/{item['id']}")
        assert response.status_code == 200, response.text
        source = response.json()["data"]["source"]
        assert source["row"], f"证据 {item['id']} 的源行查不到（{source['table']}/{source['pk']}）"
        if source["table"].startswith("fin_"):
            resolved += 1
    assert resolved >= 3, "财务证据至少要有三条能落到财务表"


def test_expense_total_excludes_advertising(fin, run_agent):
    """费用合计不含广告费：渠道明细里的广告额才是投放额，两处都算会多出一截。"""
    data = run_agent("profit_attribution", {})["data"]
    expense_rows = [row for row in data["extra"]["expenses"] if row["category"] == "advertising"]
    assert not expense_rows, "费用构成里不应出现广告费科目"


def test_flat_rate_does_not_become_a_hypothesis(fin, run_agent):
    """费率没动就不该出现"费率上升"的假设。

    这条是踩出来的：费率类假设的支撑原来是无条件返回一句"成本率 X 对 X"，
    于是四个费率假设全部通过了"有命中或有证据"的过滤——报告里列着
    「商品成本率上升」，同一份费率表写着两期完全一致。
    支撑必须只在费率真的往上走时才给。
    """
    data = run_agent("profit_attribution", {})["data"]
    rates = {row["code"]: row for row in data["extra"]["rates"]}
    flat = {code for code, row in rates.items() if row.get("delta_pp") in (0, 0.0, "0", "0.0", None)}

    statements = " ".join(item["statement"] for item in data["hypotheses"])
    labels = {"refund": "退款率", "cost": "成本率", "platform_fee": "平台费率", "ad_fee": "广告费率"}
    for code in flat:
        label = labels.get(code)
        if label and label in statements:
            raise AssertionError(f"{label} 两期无变化，却出现在了假设里：{statements}")


def test_exec_can_read_report_but_cannot_run(fin, as_role, client):
    """管理层能看利润报表，但不能跑归因。

    `finance:run` 与 `finance:read` 是两个权限点：跑一次要花一次模型调用并写一条运行记录，
    读报表不该带这个成本。前端按钮对没有 run 的角色置灰，接口这一层也必须真的拦住——
    否则置灰只是装饰，手写一个请求就绕过去了。
    """
    as_role("exec")
    assert client.get("/api/v1/finance/reports/profit").status_code == 200
    response = client.post("/api/v1/agents/profit_attribution/run", json={"input": {}})
    assert response.status_code == 403


def test_non_finance_role_cannot_run_it(fin, as_role, client):
    """客服不能跑财务归因。菜单藏起来不算隔离，接口也得拦住。"""
    as_role("cs_agent")
    response = client.post("/api/v1/agents/profit_attribution/run", json={"input": {}})
    assert response.status_code == 403


def test_finance_role_can_run_it(fin, as_role, client):
    as_role("fin_analyst")
    response = client.post("/api/v1/agents/profit_attribution/run", json={"input": {}})
    assert response.status_code == 200, response.text
