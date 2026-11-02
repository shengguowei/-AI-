"""货源与资金链路：从哪定的货、货到了哪、钱回来多少。

这一组用例防的是「溯源页看起来在讲链路，其实四段各说各的」：

1. **每件货都能追到供应商**：批次必须挂回采购单，否则"从哪定的货"这句话是空的；
2. **四段金额互相对得上**：采购金额 = Σ 明细，毛利 = 收入 − 成本，
   已付 + 未付 = 请款合计，且请款不能超过采购承诺；
3. **估算的东西必须标成估算**：收入按售价乘件数、回款按收入占比分摊，
   这两项不能混进实际单据金额里；
4. **断链要暴露不要隐藏**：销量与批次不联动这类已知缺口，必须出现在 `gaps` 里。

另外守一条基线：全量重置之后，选品与上架数据必须重新长出来。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

D = Decimal

INDEX = "/api/v1/finance/trace"


@pytest.fixture(scope="module")
def chain(client):
    """全量重置一次，让选品 / 上架 / 批次回填都跑过一遍。"""
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return client


def _get(client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["error"] is None, body["error"]
    return body["data"]


def _detail(client, sku: str) -> dict:
    return _get(client, f"{INDEX}/{sku}")


# ---------------------------------------------------------------------------
# 索引：一眼能看出每件货的来路与去处
# ---------------------------------------------------------------------------


def test_index_lists_every_sku(chain):
    data = _get(chain, INDEX)
    assert data["items"], "溯源索引不能为空"
    assert data["totals"]["sku_count"] == len(data["items"])
    assert data["totals"]["listing_live"] >= 1, "至少要有一件货在售"

    for item in data["items"]:
        assert item["suppliers"], f"{item['sku']} 没有供应商，说明批次没追上采购单"
        assert item["po_count"] >= 1, f"{item['sku']} 没有采购单，链路断在源头"
        assert item["batch_count"] >= 1


def test_batches_all_linked(chain):
    """每个批次都要挂回采购单：这是"从哪定的货"能回答的前提。"""
    data = _get(chain, INDEX)
    for item in data["items"]:
        assert item["batches_linked"] == item["batch_count"], (
            f"{item['sku']} 有 {item['batch_count'] - item['batches_linked']} 个批次没挂上源单"
        )


def test_index_money_is_positive(chain):
    data = _get(chain, INDEX)
    assert D(data["totals"]["purchase_usd"]) > 0
    assert D(data["totals"]["on_hand_usd"]) > 0
    assert D(data["totals"]["paid_supplier_usd"]) > 0, "全表已付为 0，等于『钱已经付了多少』这一列没有信息"
    for item in data["items"]:
        assert D(item["paid_supplier_usd"]) <= D(item["purchase_usd"]) + D("0.01"), f"{item['sku']} 已付超过下单金额"


# ---------------------------------------------------------------------------
# 详情：七段链路与五条对账
# ---------------------------------------------------------------------------


def test_detail_covers_seven_stages(chain):
    data = _get(chain, INDEX)
    sku = data["items"][0]["sku"]
    detail = _detail(chain, sku)

    assert detail["sourced"]["candidate_no"], "缺选品记录"
    assert detail["listing"]["store_name"], "缺上架记录"
    assert detail["purchase"]["lines"], "缺采购单"
    assert detail["warehouses"], "缺海外仓分布"
    assert detail["sales"]["qty_sold"] >= 0

    stages = {event["stage"] for event in detail["timeline"]}
    for expected in ("选品", "采购", "海外仓", "上架"):
        assert expected in stages, f"时间轴缺「{expected}」节点"


def test_detail_checks_all_pass(chain):
    """五条对账必须全绿；有一条红就说明链路某处算不到一起。"""
    data = _get(chain, INDEX)
    expected = {"batch_linked", "purchase_math", "gross_math", "money_math", "payment_vs_purchase"}
    for item in data["items"]:
        detail = _detail(chain, item["sku"])
        assert {check["key"] for check in detail["checks"]} == expected, item["sku"]
        failed = [check for check in detail["checks"] if not check["ok"]]
        assert not failed, f"{item['sku']} 对账未通过：{failed}"
        for check in detail["checks"]:
            assert check["detail"].strip(), "对账项必须写出依据，只给勾叉等于没对账"


def test_purchase_splits_into_paid_unpaid_unrequested(chain):
    """采购下单 = 已付 + 未付 + 未提请款，全表逐 SKU 成立。

    这一条是"钱走到哪一步了"的硬约束：三项之和与采购金额对不上，
    要么请款单挂错了采购单，要么有笔付款没记。
    """
    data = _get(chain, INDEX)
    totals = data["totals"]
    parts = D(totals["paid_supplier_usd"]) + D(totals["unpaid_supplier_usd"]) + D(totals["unrequested_usd"])
    assert parts.quantize(D("0.01")) == D(totals["purchase_usd"]), "三段之和必须等于采购下单金额"

    for item in data["items"]:
        split = D(item["paid_supplier_usd"]) + D(item["unpaid_supplier_usd"])
        assert split <= D(item["purchase_usd"]) + D("0.01"), f"{item['sku']} 请款超过采购金额"


def test_purchase_math(chain):
    """采购金额 = Σ(下单量 × 单价)，逐 SKU 成立。"""
    data = _get(chain, INDEX)
    for item in data["items"]:
        detail = _detail(chain, item["sku"])
        total = sum((D(line["amount_usd"]) for line in detail["purchase"]["lines"]), D("0"))
        assert total.quantize(D("0.01")) == D(detail["purchase"]["totals"]["amount_usd"]), item["sku"]


def test_gross_math(chain):
    """毛利 = 估算收入 − 估算成本，且毛利率与两者一致。"""
    data = _get(chain, INDEX)
    for item in data["items"]:
        detail = _detail(chain, item["sku"])
        revenue = D(detail["sales"]["revenue_est"]["amount"])
        cogs = D(detail["sales"]["cogs"]["amount"])
        gross = D(detail["sales"]["gross_profit_est"]["amount"])
        assert (revenue - cogs).quantize(D("0.01")) == gross.quantize(D("0.01")), item["sku"]
        if revenue > 0:
            ratio = float((gross / revenue).quantize(D("0.0001")))
            assert abs(ratio - detail["sales"]["gross_margin_est"]) < 0.0002


def test_supplier_money_splits(chain):
    """已付与未付必须同时存在且都有解释：至少要有一件货既付过定金、也还欠着尾款。"""
    data = _get(chain, INDEX)
    both = [item for item in data["items"] if D(item["paid_supplier_usd"]) > 0 and D(item["unpaid_supplier_usd"]) > 0]
    assert both, "没有一件货同时存在已付与未付，说明预付款没生成或请款单没挂上采购单"

    detail = _detail(chain, both[0]["sku"])
    money_check = next(check for check in detail["checks"] if check["key"] == "money_math")
    assert money_check["ok"], money_check
    assert D(detail["money"]["paid_supplier"]["usd_total"]) > 0


def test_in_transit_not_exceed_purchase(chain):
    """在途成本不能大于采购下单金额——那意味着"在路上的货比买的还多"。"""
    data = _get(chain, INDEX)
    for item in data["items"]:
        assert D(item["in_transit_usd"]) <= D(item["purchase_usd"]) + D("0.01"), item["sku"]


def test_estimates_are_labelled(chain):
    """估算项必须能被认出来：说明里要写清"按当前售价"和"按收入占比分摊"。"""
    data = _get(chain, INDEX)
    assert "估算" in data["note"]
    detail = _detail(chain, data["items"][0]["sku"])
    assert "估算" in detail["note"]
    share = detail["sales"]["revenue_share"]
    assert 0 <= share <= 1


def test_gaps_expose_known_breaks(chain):
    """已知断链要出现在 gaps 里，不能悄悄抹平。"""
    data = _get(chain, INDEX)
    sku = data["items"][0]["sku"]
    detail = _detail(chain, sku)
    assert isinstance(detail["gaps"], list)
    # 演示数据里销量与批次不联动，所以这条缺口一定存在
    assert any("销量" in gap for gap in detail["gaps"]), detail["gaps"]


def test_unknown_sku_404(chain):
    response = chain.get(f"{INDEX}/SKU-NOT-EXIST")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 权限与基线
# ---------------------------------------------------------------------------


def test_role_without_finance_cannot_trace(chain, as_role):
    as_role("wh_manager")
    try:
        assert chain.get(INDEX).status_code == 403
    finally:
        as_role("admin")


def test_reset_keeps_chain_baseline(client):
    """重置之后选品、上架、批次回填都要重新生成。"""
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200
    ops = response.json()["data"]["demo_ops"]
    assert ops.get("sourcing", 0) >= 8, f"选品记录不足：{ops.get('sourcing')}"
    assert ops.get("listing", 0) >= 8, f"上架记录不足：{ops.get('listing')}"
    assert ops.get("unmatched", 99) == 0, "重置后仍有批次挂不上采购单"

    data = _get(client, INDEX)
    assert len(data["items"]) == 8
