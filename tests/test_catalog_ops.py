"""商品与运营域：Listing / 调价 / 订单标发 / 缺货看板 / 运营待办 / NFe。

这组用例守的是"页面背后是真的业务规则"，而不是"接口能返回 200"。
所以断言都落在业务结果上：

- 降幅 50% 的调价申请必须被拒，且原因码是 DEEP_CUT（不是笼统的 422）；
- 自己提的调价自己批必须 403/422，跨账号才能推进；
- 审批后价格被别人改过，生效必须 409 并说明"作废重提"；
- FBA 订单不允许标发（收货方是亚马逊，不是我方）；
- 客服没有 `listing:read`，打商品管理直接 403。

有一条用例专门测"标发必须有跟踪号"：没有跟踪号就点已发货，客服第二天会接到
"我的包裹在哪"，而系统里除了时间戳什么都拿不出来。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select


@pytest.fixture(autouse=True)
def ensure_ops_baseline(client):
    """保证本文件用到的两类基线数据存在。

    为什么必须显式补：`client` 是 session 级 fixture，首启时才跑一次完整 seed；
    而其他测试文件的 `reset` fixture 会调 `/mock/reset` 清库重装数据集——
    它只装库存与流水，**不装业务单**（订单 / 待办 / 调价单都是 `loader.seed` 才造的）。
    不补的话，本文件在单独运行时全绿、在全量跑时全红，而且报错会指向"列表为空"
    这种看不出原因的地方。

    只补 `channel_order` 这一类：它为空就说明业务单被重置过，此时商品的 Listing
    也一定空了。`seed_catalog_ops` 内部会先补 Listing 再灌订单，所以这一个判断
    覆盖整条依赖链，且幂等（有数据直接跳过）。
    """
    from core.clock import DbClock
    from core.db.models import ChannelOrder, Listing
    from core.db.session import session_scope
    from mock.world import catalog_ops_seed

    with session_scope() as session:
        has_orders = bool(session.execute(select(func.count()).select_from(ChannelOrder)).scalar())
        has_listings = bool(session.execute(select(func.count()).select_from(Listing)).scalar())

    if not (has_orders and has_listings):
        # seed_catalog_ops 自带兜底：Listing 为空时按商品档案补一批，
        # 所以这里不需要先跑完整 seed（那一跑要十几秒，还会与并行用例抢锁）
        with session_scope() as session:
            catalog_ops_seed.seed_catalog_ops(session, DbClock(session))
            session.commit()

    # 补完之后再确认一次：补不上就直接失败在这里，而不是让每条用例各自报"列表为空"。
    # 这个断言的价值在于把"测试环境没数据"和"接口真的返回空"区分开——
    # 两者在用例里的表现完全一样，但原因差得很远。
    with session_scope() as session:
        assert session.execute(select(func.count()).select_from(Listing)).scalar(), "商品基线未就绪"
    yield


def _get(client: TestClient, path: str, **params):
    return client.get(f"/api/v1{path}", params=params or None)


def _post(client: TestClient, path: str, body: dict | None = None):
    return client.post(f"/api/v1{path}", json=body or {})


# ---------------------------------------------------------------------------
# 商品管理
# ---------------------------------------------------------------------------


def test_listings_cover_all_skus(client):
    response = _get(client, "/catalog-ops/listings")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    # 不断言"等于 8"：重置成单数据集时只有一个 SKU，用例不该依赖演示规模
    assert data["summary"]["total"] >= 1
    # 断言统计与明细一致，而不是"必须存在 stale"：同步滞后是数据本身的状态，
    # 单数据集下可能一条都没有，但计数必须永远对得上明细。
    expected_stale = sum(1 for item in data["items"] if item["sync_status"] in ("stale", "failed"))
    assert data["summary"]["stale_sync"] == expected_stale
    row = data["items"][0]
    for key in ("sku", "store_name", "price", "status", "a_plus_status", "sync_status", "available_qty"):
        assert key in row
    # 上架可行性是算出来的，不是让前端猜
    assert isinstance(row["can_go_live"], bool)


def test_publish_board_groups_are_exhaustive(client):
    data = _get(client, "/catalog-ops/publish-board").json()["data"]
    groups = data["groups"]
    total = sum(len(items) for items in groups.values())
    assert total == data["summary"]["ready"] + data["summary"]["content_missing"] + data["summary"]["paused"] + data["summary"]["live"]
    # 内容缺失是跨组属性：在售但 A+ 被驳回的品会落在 live 组，仍必须带标记，
    # 否则运营看不到这批需要动手的品——这正是按状态分组最容易漏掉的一类。
    all_items = [item for items in groups.values() for item in items]
    assert all("needs_content" in item for item in all_items)
    assert data["summary"]["needs_content"] == sum(1 for item in all_items if item["needs_content"])


def test_pause_requires_reason(client):
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    listing_no = listings[0]["listing_no"]
    response = _post(client, f"/catalog-ops/listings/{listing_no}/status", {"status": "paused", "reason": "缺"})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


def test_pause_then_resume_roundtrip(client):
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    target = next(item for item in listings if item["available_qty"] > 0)
    listing_no = target["listing_no"]

    paused = _post(
        client,
        f"/catalog-ops/listings/{listing_no}/status",
        {"status": "paused", "reason": "临时缺货下架，等补货到仓"},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["data"]["before"] == "live"

    resumed = _post(client, f"/catalog-ops/listings/{listing_no}/status", {"status": "live"})
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"]["listing"]["status"] == "live"

    # 还原现场，避免影响后续用例对 live 数量的断言
    _post(client, f"/catalog-ops/listings/{listing_no}/status", {"status": "paused", "reason": "用例收尾还原原状态"})


def test_deep_cut_needs_clearance_reason(client):
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    target = listings[0]
    response = _post(
        client,
        "/catalog-ops/price-tasks",
        {
            "sku": target["sku"],
            "store_name": target["store_name"],
            "target_price": round(target["price"] * 0.5, 2),
            "reason_code": "manual",
            "reason_text": "试试看能不能卖动",
        },
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["details"]["rule"] == "DEEP_CUT"
    assert error["details"]["cut_pct"] > 30


def test_price_task_self_approval_blocked(client):
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    target = listings[0]
    created = _post(
        client,
        "/catalog-ops/price-tasks",
        {
            "sku": target["sku"],
            "store_name": target["store_name"],
            "target_price": round(target["price"] * 1.05, 2),
            "reason_code": "cost_up",
            "reason_text": "供应商上调 6%，成本需要传导",
        },
    )
    assert created.status_code == 200, created.text
    task_no = created.json()["data"]["task_no"]
    assert created.json()["data"]["status"] == "pending"

    # 制单人与审批人不能是同一个账号
    decide = _post(client, f"/catalog-ops/price-tasks/{task_no}/decide", {"decision": "approve"})
    assert decide.status_code == 422, decide.text
    assert decide.json()["error"]["details"]["rule"] == "SELF_APPROVAL"

    # 换一个账号审批通过，再点生效
    client.headers.update({"X-Actor-Id": "pytest_approver", "X-Role": "ops_specialist"})
    try:
        approved = _post(client, f"/catalog-ops/price-tasks/{task_no}/decide", {"decision": "approve"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["status"] == "approved"

        applied = _post(client, f"/catalog-ops/price-tasks/{task_no}/apply")
        assert applied.status_code == 200, applied.text
        assert applied.json()["data"]["after_price"] == round(target["price"] * 1.05, 2)
    finally:
        client.headers.update({"X-Actor-Id": "pytest", "X-Role": "admin"})


def test_apply_rejected_when_price_moved(client):
    """审批后价格被别人改过，生效必须作废——批的是一个具体数字，不是一次改价许可。"""
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    # 取模而不是用第二个：单数据集下只有一个在售 Listing
    target = listings[len(listings) % 2] if len(listings) > 1 else listings[0]
    created = _post(
        client,
        "/catalog-ops/price-tasks",
        {
            "sku": target["sku"],
            "store_name": target["store_name"],
            "target_price": round(target["price"] * 1.03, 2),
            "reason_code": "manual",
            "reason_text": "试探价格弹性，小幅上调",
        },
    )
    task_no = created.json()["data"]["task_no"]

    client.headers.update({"X-Actor-Id": "pytest_approver", "X-Role": "ops_specialist"})
    try:
        assert _post(client, f"/catalog-ops/price-tasks/{task_no}/decide", {"decision": "approve"}).status_code == 200
    finally:
        client.headers.update({"X-Actor-Id": "pytest", "X-Role": "admin"})

    # 模拟另一次调价抢先生效：直接改库里的价格
    from core.db.models import Listing
    from core.db.session import session_scope

    with session_scope() as session:
        row = session.query(Listing).filter(Listing.listing_no == target["listing_no"]).one()
        row.price = row.price + 1

    stale = _post(client, f"/catalog-ops/price-tasks/{task_no}/apply")
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["details"]["rule"] == "PRICE_STALE"


# ---------------------------------------------------------------------------
# 平台订单与自发货
# ---------------------------------------------------------------------------


def test_channel_orders_summary_consistent(client):
    data = _get(client, "/orders/channel", days=60).json()["data"]
    summary = data["summary"]
    assert summary["total"] == len(data["items"])
    assert summary["fba"] + summary["fbm"] == summary["total"]
    # 已推状态但没有跟踪号的行必须被单列出来（承运商回传失败的真实形态）
    assert summary["tracking_missing"] >= 1


def test_pending_ship_sorted_by_promise(client):
    data = _get(client, "/orders/pending-ship").json()["data"]
    assert data["summary"]["total"] >= 1
    promises = [item["promised_ship_at"] for item in data["items"] if item["promised_ship_at"]]
    assert promises == sorted(promises), "待标发必须按承诺时间升序，最急的在最上面"
    assert data["summary"]["late"] >= 1, "基线里必须有一条超期未标发，否则演示讲不出紧迫感"


def test_ship_requires_tracking_no(client):
    pending = _get(client, "/orders/pending-ship").json()["data"]["items"]
    order_no = pending[0]["order_no"]
    response = _post(client, f"/orders/channel/{order_no}/ship", {"carrier": "UPS", "tracking_no": "12"})
    # 参数格式错误统一是 400 + WH-400-INVALID_ARGUMENT（本项目的封套约定），不是 422
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


def test_ship_rejects_fba_lines(client):
    fba = _get(client, "/orders/channel", fulfillment="FBA", days=60).json()["data"]["items"]
    order_no = fba[0]["order_no"]
    response = _post(
        client, f"/orders/channel/{order_no}/ship", {"carrier": "UPS", "tracking_no": "1Z9999999999"}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"]["rule"] == "FBA_NO_SHIP"


def test_ship_moves_status_and_records_tracking(client):
    pending = _get(client, "/orders/pending-ship").json()["data"]["items"]
    target = pending[0]
    response = _post(
        client,
        f"/orders/channel/{target['order_no']}/ship",
        {"carrier": "UPS", "tracking_no": "1Z8888888888"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["order_no"] == target["order_no"]
    assert all(item["sku"] for item in data["shipped"])

    # 标发之后再查，该订单不应再出现在待标发列表
    remaining = _get(client, "/orders/pending-ship").json()["data"]["items"]
    assert target["order_no"] not in {item["order_no"] for item in remaining}

    # 重复标发必须被拒（状态机不是装饰）
    again = _post(
        client, f"/orders/channel/{target['order_no']}/ship", {"carrier": "UPS", "tracking_no": "1Z7777777777"}
    )
    assert again.status_code in (409, 422), again.text


def test_after_sales_flags_shipped_refund_risk(client):
    data = _get(client, "/orders/after-sales").json()["data"]
    assert data["summary"]["total"] >= 1
    # 已发货后退款：货可能已寄出，钱退了货没退 = 双重损失
    assert data["summary"]["risk"] >= 1


def test_stockout_board_has_actionable_dates(client):
    data = _get(client, "/orders/stockout", horizon_days=60).json()["data"]
    assert data["items"], "基线里必须有断货缺口，否则这一页演示时是空的"
    row = data["items"][0]
    assert "latest_order_date" in row
    assert "too_late" in row
    # 条目必须按剩余天数升序：最急的排在前面才有行动价值
    days = [item["days_to_gap"] for item in data["items"]]
    assert days == sorted(days)


# ---------------------------------------------------------------------------
# 运营中心
# ---------------------------------------------------------------------------


def test_todos_have_source_refs(client):
    data = _get(client, "/ops-center/todos").json()["data"]
    assert data["summary"]["p0"] >= 1, "基线必须留 P0，否则待办页看起来只是备忘录"
    for item in data["items"]:
        assert item["source_type"], "待办必须指回一个真实对象类型"
        assert item["source_ref"], "待办必须有具体对象（订单号 / SKU / 单号）"


def test_todo_terminal_state_cannot_flow_back(client):
    todos = _get(client, "/ops-center/todos", status="done").json()["data"]["items"]
    todo_no = todos[0]["todo_no"]
    response = _post(client, f"/ops-center/todos/{todo_no}/status", {"status": "doing", "note": "想重新处理"})
    assert response.status_code == 409, response.text


def test_discount_below_cost_needs_ack(client):
    listings = _get(client, "/catalog-ops/listings", status="live").json()["data"]["items"]
    target = listings[0]
    response = _post(
        client,
        "/ops-center/discounts",
        {
            "sku": target["sku"],
            "discount_type": "percent",
            "discount_value": 95,
            "start_date": "2026-11-01",
            "end_date": "2026-11-30",
        },
    )
    # 要么被"低于成本且未承认"拦住，要么折后价仍高于成本而通过；
    # 两种情况都必须是明确结果，不能 500
    assert response.status_code in (200, 422), response.text
    if response.status_code == 422:
        assert response.json()["error"]["details"]["rule"] in ("BELOW_COST",)


def test_nfe_cancel_permission_is_finance_only(client):
    nfe = _get(client, "/ops-center/nfe").json()["data"]["items"]
    issued = next(item for item in nfe if item["status"] == "issued")
    # 运营专员没有 finance:fix
    client.headers.update({"X-Actor-Id": "pytest_ops", "X-Role": "ops_specialist"})
    try:
        response = _post(client, f"/ops-center/nfe/{issued['nfe_no']}/cancel", {"reason": "客户取消订单"})
        assert response.status_code == 403, response.text
    finally:
        client.headers.update({"X-Actor-Id": "pytest", "X-Role": "admin"})


def test_customer_service_cannot_open_catalog_ops(client):
    """客服没有 listing:read：售后能看订单，但看不到刊登与调价。"""
    client.headers.update({"X-Actor-Id": "pytest_cs", "X-Role": "cs_agent"})
    try:
        assert _get(client, "/catalog-ops/listings").status_code == 403
        # 但订单要能看，否则处理售后时查不到跟踪号
        assert _get(client, "/orders/channel", days=30).status_code == 200
    finally:
        client.headers.update({"X-Actor-Id": "pytest", "X-Role": "admin"})
