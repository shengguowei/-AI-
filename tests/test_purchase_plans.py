"""采购计划与订单信息（purchasing 扩展）的验收。

这一组守住三件事：

1. **计划是计划，采购单是采购单**——计划转单必须真的生成采购单草稿，
   且转出来的草稿仍要走审批（转单不是绕过审批的捷径）；
2. **订单明细一张表读完**——商品、数量、计划时间、状态、发货方、目的仓、
   各阶段费用、经手人，缺哪一块采购员就得去第二个页面找，那就不是对齐
   领星类 ERP 的订单列表；
3. **到货预定区分"确定"与"意向"**——采购单的行是已下单的预定，
   计划是意向预定，混在一起又不标来源，看板会把意向当承诺。
"""

from __future__ import annotations

BASE = "/api/v1/purchasing"


def _get(client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _plan(client, plan_no: str) -> dict:
    items = _get(client, f"{BASE}/plans")["items"]
    return next(item for item in items if item["plan_no"] == plan_no)


# ---------------------------------------------------------------------------
# 采购计划
# ---------------------------------------------------------------------------


def test_baseline_demo_plans_have_three_statuses(client, reset):
    """全量重置后的基线：计划中 / 已取消 / 已转单各一条，页面打开就有结构。"""
    reset("all")
    data = _get(client, f"{BASE}/plans")
    statuses = {item["status"] for item in data["items"]}
    assert {"planned", "cancelled", "converted"} <= statuses
    converted = next(item for item in data["items"] if item["status"] == "converted")
    assert converted["converted_po_no"], "已转单的计划必须带采购单号"
    cancelled = next(item for item in data["items"] if item["status"] == "cancelled")
    assert cancelled["cancel_reason"], "取消的计划必须带原因"


def test_create_plan_with_derived_arrival(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    response = client.post(
        f"{BASE}/plans",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 600, "note": "旺季备货"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["plan_no"].startswith("PP-")
    assert data["status"] == "planned"
    # 到仓日没给就按交期均值推——让填计划的人手填一个日期，十有八九填"今天"。
    assert data["planned_arrival_date"]


def test_create_plan_unknown_sku_rejected(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    response = client.post(
        f"{BASE}/plans",
        json={"sku": "SKU-NOT-BUILT", "warehouse_code": "WH-A", "qty": 100},
    )
    assert response.status_code == 400
    assert "商品档案" in response.text


def test_plan_convert_creates_draft_po(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    created = client.post(
        f"{BASE}/plans",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 600},
    ).json()["data"]
    response = client.post(f"{BASE}/plans/{created['plan_no']}/convert", json={})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["po_status"] == "draft", "转出来的必须是草稿，仍要提交审批"
    assert data["cost_source"], "计价来源必须留痕"
    row = _plan(client, created["plan_no"])
    assert row["status"] == "converted"
    assert row["converted_po_no"] == data["po_no"]
    # 订单明细里能查到这张转出来的单
    lines = _get(client, f"{BASE}/order-lines?po_no={data['po_no']}")["items"]
    assert len(lines) == 1
    assert lines[0]["qty_ordered"] == 600
    assert float(lines[0]["fees"]["goods"]["amount"]) > 0


def test_convert_twice_is_conflict(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    created = client.post(
        f"{BASE}/plans",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 600},
    ).json()["data"]
    assert client.post(f"{BASE}/plans/{created['plan_no']}/convert", json={}).status_code == 200
    again = client.post(f"{BASE}/plans/{created['plan_no']}/convert", json={})
    assert again.status_code == 409


def test_cancelled_plan_cannot_convert(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    created = client.post(
        f"{BASE}/plans",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 600},
    ).json()["data"]
    cancelled = client.post(
        f"{BASE}/plans/{created['plan_no']}/cancel",
        json={"reason": "需求方撤单，本季不再补"},
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "cancelled"
    response = client.post(f"{BASE}/plans/{created['plan_no']}/convert", json={})
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# 订单信息（行级明细）
# ---------------------------------------------------------------------------


def test_order_lines_carry_full_row_context(client, reset):
    reset()
    items = _get(client, f"{BASE}/order-lines")["items"]
    assert items, "演示基线里应有采购单行"
    row = items[0]
    for key in (
        "po_no",
        "sku",
        "product_title",
        "qty_ordered",
        "qty_shipped",
        "qty_received",
        "qty_open",
        "ordered_at",
        "expected_arrival_date",
        "line_status_label",
        "order_status_label",
        "supplier",
        "warehouse",
        "fees",
        "handlers",
    ):
        assert key in row, f"订单明细缺少 {key}——采购员就要去别的页面补齐这块信息"
    assert row["supplier"]["name"], "发货方（供应商）必须给名字而不是空对象"
    assert row["warehouse"]["name"], "发到哪（目的仓）必须给名字而不是只有编码"
    assert float(row["fees"]["goods"]["amount"]) > 0 or row["qty_ordered"] == 0


def test_order_lines_fee_blocks_are_normalized(client, reset):
    """各阶段费用块必须带币种与美元折算口径，混币种时不许静默相加。

    实际请款与货款必须分列：请款（category=purchase）塞进货款里冒充一致，
    "下了单没请款"与"请款超订单"这两类财务问题就再也看不见了。
    """
    reset()
    items = _get(client, f"{BASE}/order-lines")["items"]
    row = items[0]
    for stage in ("requested", "freight", "other"):
        block = row["fees"][stage]
        assert block is not None
        assert "usd_total" in block
        assert "by_currency" in block
    # 基线里挂单请款金额应进入 requested 而不是 other（否则请款被当成杂费）
    goods = float(row["fees"]["goods"]["amount"])
    requested = float(row["fees"]["requested"]["usd_total"])
    other = float(row["fees"]["other"]["usd_total"])
    assert not (goods > 0 and other == goods and requested == 0), "请款金额被归进杂费桶"


def test_order_lines_filter_by_po(client, reset):
    reset()
    items = _get(client, f"{BASE}/order-lines")["items"]
    target = items[0]["po_no"]
    filtered = _get(client, f"{BASE}/order-lines?po_no={target}")["items"]
    assert filtered and all(row["po_no"] == target for row in filtered)


# ---------------------------------------------------------------------------
# 到货预定
# ---------------------------------------------------------------------------


def test_arrivals_separate_po_and_plan(client, reset):
    reset("all")
    data = _get(client, f"{BASE}/arrivals")
    sources = {row["source"] for row in data["items"]}
    assert "po" in sources, "已下单未到的货必须出现在预定排期里"
    assert "plan" in sources, "计划中的意向预定也要可见"
    kinds = {row["source"]: row["kind"] for row in data["items"]}
    assert kinds["plan"] == "采购计划（意向）"
    for row in data["items"]:
        if row["delay_days"] > 0:
            assert row["expected_date"], "延误天数必须有预定日期作参照"
    assert data["summary"]["total_rows"] == len(data["items"])
