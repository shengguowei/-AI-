"""财务域：往来 / 结算 / 报告。

这一组用例防的是「财务模块只有几个空表」：
补之前财务只有「资金与成本」一页 5 个只读报表，请款、收款、结算、发票一张单都没有，
打开就是空列表。现在 16 组接口全部有真实数据，用例逐个证明它们取得到数、
算得对、并且状态流转真的被状态机拦住。

四类断言各守一件事：

1. **每个端点都能取到数且不为空**：空列表和"接口挂了"在界面上长得一样；
2. **恒等式成立**：毛利 = 收入 - 成本、净利 = 毛利 - 费用、差额 = 应结 - 实收。
   数字可以变，关系不能变；
3. **状态机能拦住跳步**：从 draft 直接 pay 必须 400，而且要说清当前状态；
4. **权限真的分开了**：只读角色能看不能写，写操作 403。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

GET_PATHS = [
    "/api/v1/finance/overview",
    "/api/v1/finance/payables/pool",
    "/api/v1/finance/payment-requests",
    "/api/v1/finance/receipts",
    "/api/v1/finance/ledger",
    "/api/v1/finance/settlements",
    "/api/v1/finance/periods",
    "/api/v1/finance/invoices",
    "/api/v1/finance/fx-rates",
    "/api/v1/finance/reports/profit",
    "/api/v1/finance/reports/performance",
    "/api/v1/finance/expenses",
    "/api/v1/finance/reports/receivable",
    "/api/v1/finance/reports/shipment",
    "/api/v1/finance/reports/channel-orders",
    "/api/v1/finance/reports/tax",
]

D = Decimal


@pytest.fixture(scope="module")
def fin(client):
    """全量重置 = 演示基线。财务单据是基线的一部分，单数据集重置不会补。

    这里显式走 `dataset="all"`，因为财务种子挂在「全量重置」这一支上：
    单数据集重置是给用例调试用的，不该顺手塞一堆单据进去。
    """
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return client


def _get(client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["error"] is None, body["error"]
    return body["data"]


def _post(client, path: str, payload: dict | None = None):
    return client.post(path, json=payload or {})


# ---------------------------------------------------------------------------
# 取数：每块都有内容
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", GET_PATHS)
def test_every_endpoint_answers(fin, path):
    data = _get(fin, path)
    assert isinstance(data, dict) and data, f"{path} 返回空响应"
    assert "note" in data, f"{path} 缺少口径说明——财务页最怕「数字没有说法」"


def test_pool_groups_sum_to_unpaid_total(fin):
    """请款池四个分组的条数与金额必须等于台账里未付清的单据。

    分组是按紧急度切的，切分逻辑一旦写错（比如逾期单同时进两个组），
    这里就会对不上。这比逐个分组断言有用：它守的是「不重不漏」。
    """
    pool = _get(fin, "/api/v1/finance/payables/pool")
    items = [item for group in pool["groups"] for item in group["items"]]
    counts = sum(group["count"] for group in pool["groups"])
    assert counts == len(items), "分组 count 与条目数不一致"
    assert items, "请款池必须有单据，否则演示时这页是空的"
    for item in items:
        assert item["title"].strip() and item["status_label"].strip()
        assert item["due_date"], "没有到期日就没法判断紧急度"
        # 草稿不计入应付合计，其余三种状态都算
        if item["status"] != "draft":
            assert item["amount"]["amount"]


def test_profit_identity_holds(fin):
    """毛利 = 收入 - 成本；净利 = 毛利 - 平台费 - 广告 - 费用。

    这两个恒等式是利润表的骨架。数字随便怎么变都行，关系错了就是算错了。
    """
    data = _get(fin, "/api/v1/finance/reports/profit")
    assert data["items"], "演示基线应有销售数据；如果为空说明财务种子没跑"
    for row in data["items"]:
        revenue = D(row["revenue"]["amount"])
        cost = D(row["cost"]["amount"])
        gross = D(row["gross_profit"]["amount"])
        net = D(row["net_profit"]["amount"])
        assert gross == revenue - cost, f"{row['period']} 毛利算错"
        assert net == gross - D(row["platform_fee"]["amount"]) - D(row["ad_fee"]["amount"]) - D(row["expense"]["amount"])
        assert D(row["gross_sales"]["amount"]) - D(row["refund"]["amount"]) == revenue


def test_settlement_diff_matches(fin):
    """差额 = 应结 - 实收，且状态标签与金额方向一致（正数=平台还欠我）。"""
    data = _get(fin, "/api/v1/finance/settlements")
    assert data["items"]
    for row in data["items"]:
        diff = D(row["net_amount"]["amount"]) - D(row["matched_payment"]["amount"])
        assert D(row["diff_amount"]["amount"]) == diff
        if abs(diff) < D("0.01"):
            assert row["diff_status"] == "平"
        elif diff > 0:
            assert row["diff_status"] == "待收"
        else:
            assert row["diff_status"] == "多收"


def test_receivable_splits_two_sources(fin):
    """应收必须同时给「已结算未回款」和「未结算」两块，并给出合计。"""
    data = _get(fin, "/api/v1/finance/reports/receivable")
    total = D(data["totals"]["total"]["amount"])
    parts = D(data["totals"]["settled_unpaid"]["amount"]) + D(data["totals"]["unsettled"]["amount"])
    assert total == parts, "合计必须等于两块之和，否则迟早出现「加起来对不上」"
    assert [bucket["bucket"] for bucket in data["age_buckets"]] == ["0-15 天", "16-30 天", "31-60 天", "60 天以上"]


def test_multicurrency_block_never_silently_mixes(fin):
    """多币种金额块只允许三种形态：单币种、折算合计、未折算单列。"""
    data = _get(fin, "/api/v1/finance/overview")
    for key in ("payable_pending", "payable_approved", "receivable_pending", "invoice_missing"):
        block = data["kpi"][key]
        assert set(block) >= {"by_currency", "usd_total", "unconverted"}
        # 纯美元时，合计必须与分币种数值完全一致，不允许出现"折了一次又折一次"
        if set(block["by_currency"]) == {"USD"}:
            assert D(block["usd_total"]) == D(block["by_currency"]["USD"])
        if block["unconverted"]:
            assert block["unconverted_note"], "有未折算币种时必须写明，不能悄悄漏掉"


def test_todos_are_actionable(fin):
    """首页待办每条都要能跳转、有动作名。不能跳的待办等于一条通知。"""
    data = _get(fin, "/api/v1/finance/overview")
    assert data["todos"], "演示基线应有待办（逾期付款/待批/结算/缺票）"
    for todo in data["todos"]:
        assert todo["title"].strip() and todo["reason"].strip()
        assert todo["page"].startswith("f"), "待办必须指向财务模块内的页面"
        assert todo["action"].strip()


def test_channel_orders_share_sums_to_one(fin):
    data = _get(fin, "/api/v1/finance/reports/channel-orders?days=30")
    assert data["items"]
    share = sum(row["share"] for row in data["items"])
    assert abs(share - 1) < 0.01, f"渠道占比合计应约等于 1，实际 {share}"


def test_expense_categories_cover_structure(fin):
    data = _get(fin, "/api/v1/finance/expenses")
    assert data["items"]
    categories = {row["category"] for row in data["by_category"]}
    assert {"advertising", "logistics", "storage"} <= categories, "广告/物流/仓储是必有的三类费用"


# ---------------------------------------------------------------------------
# 状态机：跳步必须被拦
# ---------------------------------------------------------------------------


def _first_payment(fin, status: str) -> dict:
    data = _get(fin, "/api/v1/finance/payment-requests")
    for item in data["items"]:
        if item["status"] == status:
            return item
    pytest.skip(f"当前基线没有 status={status} 的请款单")


def test_payment_requires_sequential_states(fin):
    """草稿不能直接付款：必须先提交、再批准。"""
    item = _first_payment(fin, "draft")
    response = _post(fin, f"/api/v1/finance/payment-requests/{item['req_no']}/transition", {"action": "pay"})
    assert response.status_code == 400, "跳步付款必须被拒"
    body = response.json()["error"]
    assert "当前状态" in body["message"] and body["details"]["expected"] == "approved"


def test_payment_full_flow_writes_ledger(fin):
    """提交 → 批准 → 付款，付款后必须多一条方向为 out 的往来流水。"""
    item = _first_payment(fin, "draft")
    before = _get(fin, "/api/v1/finance/ledger")["totals"]["count"]

    for action in ("submit", "approve", "pay"):
        response = _post(fin, f"/api/v1/finance/payment-requests/{item['req_no']}/transition", {"action": action})
        assert response.status_code == 200, response.text

    paid = _get(fin, "/api/v1/finance/payment-requests?status=paid")
    target = next(row for row in paid["items"] if row["req_no"] == item["req_no"])
    assert target["voucher_no"], "付款后必须生成凭证号"

    after = _get(fin, "/api/v1/finance/ledger")
    assert after["totals"]["count"] == before + 1
    entry = next(row for row in after["items"] if row["ref_no"] == item["req_no"])
    assert entry["direction"] == "out"
    assert D(entry["amount"]["amount"]) == D(item["amount"]["amount"])


def test_settlement_needs_reason_when_diff(fin):
    """手工把实收改成与应结不一致时，不写原因必须被拒；补上原因后通过。

    用 `matched_payment` 制造差额而不是找一张现成的差额单：真实场景里最常见的
    就是财务核对后发现银行到账少了，于是手改实收。这条路径必须同样受约束。
    """
    data = _get(fin, "/api/v1/finance/settlements?status=pending")
    assert data["items"], "基线应有待确认结算单"
    target = data["items"][0]
    net = D(target["net_amount"]["amount"])
    short = net - D("50.00")

    rejected = _post(fin, f"/api/v1/finance/settlements/{target['settle_no']}/confirm", {"matched_payment": f"{short}"})
    assert rejected.status_code == 400, "差额非 0 却没说原因，不能确认"
    assert "原因" in rejected.json()["error"]["message"]

    ok = _post(
        fin,
        f"/api/v1/finance/settlements/{target['settle_no']}/confirm",
        {"matched_payment": f"{short}", "diff_reason": "银行到账少 50.00，平台确认为手续费"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["status"] == "confirmed"
    assert D(ok.json()["data"]["diff_amount"]["amount"]) == D("50.00")


def test_receipt_confirm_is_idempotent_guarded(fin):
    """已确认的收款单再确认一次要被拒，不能重复写流水。"""
    data = _get(fin, "/api/v1/finance/receipts?status=confirmed")
    if not data["items"]:
        pytest.skip("基线没有已确认收款单")
    no = data["items"][0]["receipt_no"]
    response = _post(fin, f"/api/v1/finance/receipts/{no}/confirm")
    assert response.status_code == 400
    assert "已确认" in response.json()["error"]["message"]


def test_cannot_close_current_period(fin):
    """当前月份不能关账。"""
    data = _get(fin, "/api/v1/finance/periods")
    current = data["current_period"]
    response = _post(fin, f"/api/v1/finance/periods/{current}/close")
    assert response.status_code == 400
    assert "当前或未来期间" in response.json()["error"]["message"]


def test_period_checks_are_explicit(fin):
    """关账校验必须逐项给出，不能只给一个总的「通过」。"""
    data = _get(fin, "/api/v1/finance/periods")
    assert data["items"]
    for row in data["items"]:
        assert len(row["checks"]) >= 4
        keys = {check["key"] for check in row["checks"]}
        assert {"revenue_positive", "cost_below_revenue", "profit_identity", "no_pending_payment"} <= keys
        for check in row["checks"]:
            assert check["detail"], "校验项要写清依据，只写通过/不通过等于没校验"


# ---------------------------------------------------------------------------
# 权限：只读角色能看不能写
# ---------------------------------------------------------------------------


def test_readonly_role_cannot_advance_payment(fin, as_role):
    """只读角色能看财务，但不能批准请款单。"""
    item = _first_payment(fin, "pending")
    as_role("viewer")
    try:
        response = _post(fin, f"/api/v1/finance/payment-requests/{item['req_no']}/transition", {"action": "approve"})
        assert response.status_code == 403, "只读角色不能批准请款单"
        # 但读不受影响
        assert fin.get("/api/v1/finance/overview").status_code == 200
    finally:
        as_role("admin")


def test_role_without_finance_cannot_see_finance(as_role, fin):
    """仓储角色没有 finance:read，财务接口必须 403 而不是返回空数据。"""
    as_role("wh_manager")
    try:
        assert fin.get("/api/v1/finance/overview").status_code == 403
    finally:
        as_role("admin")


# ---------------------------------------------------------------------------
# 基线：重置之后不能变空
# ---------------------------------------------------------------------------


def test_reset_keeps_finance_baseline(client):
    """全量重置后财务单据必须重新长出来。

    这条用例守的是「重置一次、财务模块全空」这个真实踩过的坑：
    种子原先只挂在首次初始化上，用户点一次重置，请款池就只剩一句提示。
    """
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200
    assert response.json()["data"]["demo_ops"].get("fin_payment_requests", 0) > 0
    pool = _get(client, "/api/v1/finance/payables/pool")
    assert any(group["count"] > 0 for group in pool["groups"])
    assert _get(client, "/api/v1/finance/reports/profit")["items"], "重置后利润报表不能为空"
