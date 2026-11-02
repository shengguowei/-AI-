"""商品建档与选品（catalog）的验收。

这一组要守住的是三件事，每一件都对应一个"不这么做就会出事"的场景：

1. **建档必须带首笔报价**——否则新 SKU 在采购侧下不了单，错误被推迟到下单那一刻；
2. **立项必须绑定已建档的 SKU**——否则候选停在"要做"却推不动；
3. **放弃必须写原因**——否则半年后没人说得清这个品为什么没做。
"""

from __future__ import annotations

import pytest

BASE = "/api/v1/catalog"


def _get(client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _product(client, sku: str) -> dict:
    items = _get(client, f"{BASE}/products")["items"]
    return next(item for item in items if item["sku"] == sku)


def _new_product(client, sku: str = "SKU-NEW01", **overrides) -> dict:
    body = {
        "sku": sku,
        "title_cn": "折叠宠物窝（新品）",
        "marketplace": "US",
        "warehouse_code": "WH-A",
        "supplier_code": "SUP-01",
        "unit_price": "18.60",
        "leadtime_days": 28,
        "box_qty": 40,
    }
    body.update(overrides)
    return body


def test_products_list_marks_purchasable_only_when_quoted(client, reset):
    reset()
    items = _get(client, f"{BASE}/products")["items"]
    assert items, "演示基线里应有商品档案"
    row = next(item for item in items if item["sku"] == "SKU-A")
    assert row["purchasable"] is True
    assert row["quote_no"], "有报价的 SKU 必须带回报价单号"


def test_create_product_with_first_quote_makes_it_purchasable(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    response = client.post(f"{BASE}/products", json=_new_product(client))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["sku"] == "SKU-NEW01"
    assert data["purchasable"] is True, "建档必须同时落首笔报价"
    assert data["quote_no"].startswith("Q-")
    assert data["supplier"]["code"] == "SUP-01"
    assert float(data["unit_price"]) == pytest.approx(18.60)


def test_new_product_can_be_ordered_immediately(client, reset):
    """建档的真正含义是「从今天起可以被采购」——这条断言就是那句话。"""
    reset()
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
    response = client.post(
        "/api/v1/purchasing/orders",
        json={"sku": "SKU-NEW01", "warehouse_code": "WH-A", "qty": 2000, "manual": True},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["manual"] is True
    assert float(data["unit_cost"]) == pytest.approx(18.60, abs=0.01), "应优先用首笔报价计价"


def test_order_unknown_sku_is_rejected(client, reset):
    """对照断言：没建档的 SKU 连供应商都找不到，必须 400 而不是凭空下单。"""
    reset()
    response = client.post(
        "/api/v1/purchasing/orders",
        json={"sku": "SKU-NOT-BUILT", "warehouse_code": "WH-A", "qty": 100},
    )
    assert response.status_code == 400
    assert "商品档案" in response.text, "未建档的 SKU 不该被下单，错误要指向建档"


def test_duplicate_product_is_rejected(client, reset):
    reset()
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
    again = client.post(f"{BASE}/products", json=_new_product(client))
    # 409 而不是 400：这是"与现有档案冲突"，不是"参数写错了"。
    assert again.status_code == 409
    assert "已建档" in again.text


def test_unknown_supplier_is_rejected(client, reset):
    reset()
    response = client.post(f"{BASE}/products", json=_new_product(client, supplier_code="SUP-NONE"))
    assert response.status_code == 400
    assert "供应商不存在" in response.text


def test_sourcing_candidate_is_created_in_research(client, reset, as_role):
    reset()
    as_role("pur_buyer", "chenhao")
    response = client.post(
        f"{BASE}/sourcing",
        json={"title_cn": "折叠宠物窝", "category": "宠物", "target_price": "39.90", "est_cost": "18.60", "supplier_code": "SUP-01"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "research"
    assert data["candidate_no"].startswith("SRC-")
    assert data["est_margin"], "预估毛利率必须由后端算好，前端不再算第二遍"


def test_approve_requires_built_sku(client, reset):
    reset()
    created = client.post(f"{BASE}/sourcing", json={"title_cn": "折叠宠物窝", "category": "宠物"}).json()["data"]
    # ① 不给 SKU：直接拒绝，并要求先建档
    missing = client.patch(f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "approved"})
    assert missing.status_code == 400
    assert "建档" in missing.text
    # ② 给了 SKU 但没建档：同样拒绝，因为立项后的下一步一定是下单
    unbuilt = client.patch(
        f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "approved", "sku": "SKU-NOT-BUILT"}
    )
    assert unbuilt.status_code == 400
    assert "商品档案" in unbuilt.text


def test_approve_after_building_links_sku(client, reset):
    reset()
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
    created = client.post(
        f"{BASE}/sourcing", json={"title_cn": "折叠宠物窝", "category": "宠物", "supplier_code": "SUP-01"}
    ).json()["data"]
    approved = client.patch(
        f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "approved", "sku": "SKU-NEW01"}
    )
    assert approved.status_code == 200, approved.text
    data = approved.json()["data"]
    assert data["status"] == "approved"
    assert data["sku_ready"] is True
    assert data["decided_by"], "立项必须记下是谁拍的板"


def test_drop_requires_reason(client, reset):
    reset()
    created = client.post(f"{BASE}/sourcing", json={"title_cn": "折叠宠物窝", "category": "宠物"}).json()["data"]
    too_short = client.patch(
        f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "dropped", "decision_reason": "不做了"}
    )
    assert too_short.status_code == 400
    assert "原因" in too_short.text
    ok = client.patch(
        f"{BASE}/sourcing/{created['candidate_no']}",
        json={"status": "dropped", "decision_reason": "竞品已有 2000+ 评论，价格战打不动，放弃"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["decision_reason"].startswith("竞品")


def test_approved_candidate_cannot_go_back(client, reset):
    reset()
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
    created = client.post(
        f"{BASE}/sourcing", json={"title_cn": "折叠宠物窝", "category": "宠物", "supplier_code": "SUP-01"}
    ).json()["data"]
    assert (
        client.patch(
            f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "approved", "sku": "SKU-NEW01"}
        ).status_code
        == 200
    )
    back = client.patch(f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "research"})
    assert back.status_code == 409
    assert "不能直接变成" in back.text


def test_catalog_actions_are_audited(client, reset):
    reset()
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
    created = client.post(
        f"{BASE}/sourcing", json={"title_cn": "折叠宠物窝", "category": "宠物", "supplier_code": "SUP-01"}
    ).json()["data"]
    client.patch(f"{BASE}/sourcing/{created['candidate_no']}", json={"status": "sampling", "sample_status": "requested"})

    assert _get(client, "/api/v1/audit/action-logs?decision=product_created")
    assert _get(client, "/api/v1/audit/action-logs?decision=sourcing_created")
    logs = _get(client, "/api/v1/audit/action-logs?decision=sourcing_decided")
    assert logs, "选品决策必须留痕"
    # 列表只带摘要，改前改后要读详情——这也是审计页点开那一行的同一份数据。
    detail = _get(client, f"/api/v1/audit/action-logs/{logs[0]['log_id']}")
    assert detail["evidence"]["after"] == "sampling"
    assert detail["evidence"]["before"] == "research"


def test_catalog_write_is_restricted_to_purchasing(client, reset, as_role):
    """运营看得到商品档案（要做促销），但不能改采购主数据。"""
    reset()
    as_role("ops_specialist", "zhaomin")
    assert client.get(f"{BASE}/products").status_code == 200
    denied = client.post(f"{BASE}/products", json=_new_product(client))
    assert denied.status_code == 403

    as_role("pur_buyer", "chenhao")
    assert client.post(f"{BASE}/products", json=_new_product(client)).status_code == 200
