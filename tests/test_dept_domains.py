"""五个部门业务域：采购、物流、运营、客服、财务 + 跨部门总览。

这些用例守的是"部门业务不是摆设"这件事：
- 每个域至少有**一条完整的写链路**（下单→提交→审批生效、建单→流转、建方案→启动、改 ETA）；
- 每条写链路都有**明确的拒绝条件**（MOQ、状态机、SLA 说明、ETA 原因）；
- 跨部门总览只对 `workbench:cross` 开放，普通部门账号 403。

只测"接口返回 200"没有意义——那种测试在字段名写错、金额算成 0、状态没推进时
照样是绿的。所以这里断言的是业务结果：采购单状态真的变成了 approved、
工单时间线真的多了一条、估值总额与持有成本的基数对得上。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from core.config import Settings, get_settings, override_settings
from core.db.session import session_scope

PASSWORD = "Demo@2026"


def _login(client: TestClient, username: str, password: str = PASSWORD):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _token_of(client: TestClient, username: str) -> str:
    response = _login(client, username)
    assert response.status_code == 200, response.text
    return response.json()["data"]["token"]


@pytest.fixture()
def jwt_mode(client):
    base = get_settings()
    override_settings(Settings(**{**base.__dict__, "auth_mode": "jwt"}))
    try:
        yield get_settings()
    finally:
        override_settings(base)


@pytest.fixture()
def unlock_all(client):
    yield
    from core.db.models import AppUser

    with session_scope() as session:
        for user in session.query(AppUser).all():
            user.locked_until = None
            user.failed_attempts = 0


@pytest.fixture()
def as_role(client):
    """切换 dev 模式的 X-Role 头，结束后还原成 admin。"""
    original = {"X-Role": client.headers.get("X-Role", "admin"), "X-Actor-Id": client.headers.get("X-Actor-Id", "pytest")}

    def _switch(role: str, actor: str = "pytest"):
        client.headers.update({"X-Role": role, "X-Actor-Id": actor})

    yield _switch
    client.headers.update(original)


# ---------------------------------------------------------------------------
# 跨部门总览
# ---------------------------------------------------------------------------


def test_departments_overview_covers_all_eight(client, reset):
    reset("sku_a_v1")
    body = client.get("/api/v1/workbench/departments").json()["data"]
    codes = [item["code"] for item in body["items"]]
    assert codes == ["WH", "PUR", "OPS", "CS", "FIN", "LOG", "EXEC", "SYS"]
    for item in body["items"]:
        assert len(item["metrics"]) == 3, f"{item['code']} 应当给出三个该部门自己认的指标"
        for metric in item["metrics"]:
            assert metric["label"] and metric["key"]
        assert item["todo"] >= 0


def test_departments_overview_requires_cross_permission(client, jwt_mode, unlock_all):
    token = _token_of(client, "chenhao")  # 采购专员，没有 workbench:cross
    response = client.get("/api/v1/workbench/departments", headers=_auth(token))
    assert response.status_code == 403
    assert "workbench:cross" in response.text

    admin = _token_of(client, "admin")
    assert client.get("/api/v1/workbench/departments", headers=_auth(admin)).status_code == 200


# ---------------------------------------------------------------------------
# 采购：建议 → 草稿 → 提交 → 审批生效
# ---------------------------------------------------------------------------


def test_purchasing_suggestions_have_net_need_and_conflicts(client, reset):
    reset("sku_a_v1")
    body = client.get("/api/v1/purchasing/suggestions").json()["data"]
    assert body["target_coverage_days"] == 45
    assert body["items"], "演示数据集里应当有可计算的 SKU"
    row = body["items"][0]
    for key in ("sku", "net_need", "order_qty", "moq", "supplier", "expected_arrival", "feasible", "conflicts"):
        assert key in row
    # 建议下单量必须是 MOQ 的整数倍（MOQ 为 0 时跳过）
    for item in body["items"]:
        if item["moq"] and item["order_qty"]:
            assert item["order_qty"] % item["moq"] == 0, item


def test_purchase_order_flow_reaches_approved(client, reset, as_role):
    reset("sku_a_v1")
    suggestions = client.get("/api/v1/purchasing/suggestions").json()["data"]["items"]
    pick = next((item for item in suggestions if item["net_need"] > 0), suggestions[0])

    as_role("pur_buyer", "chenhao")
    created = client.post(
        "/api/v1/purchasing/orders",
        json={
            "sku": pick["sku"],
            "warehouse_code": pick["warehouse_code"],
            "qty": max(pick["order_qty"], 1),
            "force": True,
        },
    )
    assert created.status_code == 200, created.text
    po_no = created.json()["data"]["po_no"]

    submitted = client.post(f"/api/v1/purchasing/orders/{po_no}/submit")
    assert submitted.status_code == 200, submitted.text
    approval_no = submitted.json()["data"]["approval_no"]

    # 采购员自己批不了自己的单：能力层直接挡
    denied = client.post(
        f"/api/v1/approvals/{submitted.json()['data']['approval_id']}/decide",
        json={"decision": "approve", "reason": "自己批自己"},
    )
    assert denied.status_code == 403

    as_role("exec", "zhangwei")
    pending = client.get("/api/v1/approvals?status=pending").json()["data"]["items"]
    target = next(item for item in pending if item["approval_no"] == approval_no)
    decided = client.post(
        f"/api/v1/approvals/{target['approval_id']}/decide",
        json={"decision": "approve", "reason": "预算内，同意"},
    )
    assert decided.status_code == 200, decided.text

    as_role("pur_buyer", "chenhao")
    orders = client.get("/api/v1/purchasing/orders").json()["data"]["items"]
    row = next(item for item in orders if item["po_no"] == po_no)
    # 审批通过必须把采购单推进到 approved——只改审批单不改业务单，
    # 采购单会永远停在"待审批"，物流与财务都看不到"可以发货"的信号。
    assert row["status"] == "approved"


def test_purchase_order_rejects_below_moq_without_force(client, reset, as_role):
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    response = client.post(
        "/api/v1/purchasing/orders",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 1, "force": False},
    )
    assert response.status_code == 422
    payload = response.json()["error"]
    assert payload["details"]["rule"] == "MOQ"
    assert payload["details"]["moq"] > 1


def test_purchase_order_requires_draft_permission(client, jwt_mode, unlock_all):
    token = _token_of(client, "zhouqiang")  # 财务：读得到采购，但没有 purchase:draft
    response = client.post(
        "/api/v1/purchasing/orders",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": 2000, "force": True},
        headers=_auth(token),
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 物流
# ---------------------------------------------------------------------------


def test_logistics_shipments_expose_gap_verdict(client, reset):
    reset("sku_a_v1")
    body = client.get("/api/v1/logistics/shipments").json()["data"]
    assert "summary" in body
    for item in body["items"]:
        assert item["mode_label"]
        # 每一批都要回答"能不能接上这次缺口"，只显示在途数量是在误导
        assert isinstance(item["covers_gap"], bool)
    risk = client.get("/api/v1/logistics/eta-risk").json()["data"]
    for item in risk["items"]:
        assert item["verdict"] in {"covers", "too_late", "no_inbound", "no_gap"}


def test_eta_update_requires_reason_and_writes_audit(client, reset, as_role):
    reset("sku_a_v1")
    shipments = client.get("/api/v1/logistics/shipments").json()["data"]["items"]
    if not shipments:
        pytest.skip("当前数据集没有在途批次")
    line = shipments[0]

    as_role("log_coordinator", "wujun")
    short = client.post(
        f"/api/v1/logistics/shipments/{line['line_id']}/eta",
        json={"expected_arrival_date": "2027-01-15", "reason": "x"},
    )
    assert short.status_code == 400  # 原因少于 3 个字，校验层就挡掉

    ok = client.post(
        f"/api/v1/logistics/shipments/{line['line_id']}/eta",
        json={"expected_arrival_date": "2027-01-15", "reason": "船公司甩柜，改配次班"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["eta"] == "2027-01-15"

    from core.db.models import ActionLog

    with session_scope() as session:
        logs = session.query(ActionLog).filter(ActionLog.decision == "eta_updated").all()
        assert logs, "ETA 变更必须留痕，否则补货推演被人改了没人知道"
        assert any(log.evidence.get("reason") == "船公司甩柜，改配次班" for log in logs)


def test_eta_update_rejected_for_received_line(client, reset, as_role):
    reset("sku_a_v1")
    from core.db.models import InboundOrderLine

    with session_scope() as session:
        line = session.query(InboundOrderLine).first()
        if line is None:
            pytest.skip("没有在途批次")
        line.status = "received"
        line_id = line.id

    as_role("log_coordinator", "wujun")
    response = client.post(
        f"/api/v1/logistics/shipments/{line_id}/eta",
        json={"expected_arrival_date": "2027-01-15", "reason": "已收货还想改"},
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 运营
# ---------------------------------------------------------------------------


def test_promotion_created_as_planned_then_activated(client, reset, as_role):
    reset("sku_a_v1")
    as_role("ops_specialist", "zhaomin")
    created = client.post(
        "/api/v1/operations/promotions",
        json={"sku": "SKU-A", "start_date": "2027-02-01", "end_date": "2027-02-05", "uplift_ratio": 1.1},
    )
    assert created.status_code == 200, created.text
    plan_id = created.json()["data"]["plan_id"]
    assert created.json()["data"]["status"] == "planned"

    started = client.post(f"/api/v1/operations/promotions/{plan_id}/status", json={"status": "active"})
    assert started.status_code == 200
    assert started.json()["data"]["status"] == "active"

    # 已启动不能回到 planned
    back = client.post(f"/api/v1/operations/promotions/{plan_id}/status", json={"status": "planned"})
    assert back.status_code == 409


def test_promotion_rejects_unknown_sku_and_bad_dates(client, reset, as_role):
    reset("sku_a_v1")
    as_role("ops_specialist", "zhaomin")
    missing = client.post(
        "/api/v1/operations/promotions",
        json={"sku": "SKU-NOT-EXIST", "start_date": "2027-02-01", "end_date": "2027-02-05"},
    )
    assert missing.status_code == 404

    bad = client.post(
        "/api/v1/operations/promotions",
        json={"sku": "SKU-A", "start_date": "2027-02-10", "end_date": "2027-02-01"},
    )
    assert bad.status_code == 400


def test_listing_health_score_is_explainable(client, reset):
    reset("sku_a_v1")
    body = client.get("/api/v1/operations/listing-health").json()["data"]
    assert body["items"]
    for item in body["items"]:
        assert 0 <= item["health_score"] <= 100
        # 扣分必须有对应的问题描述，"55 分但不知道为什么"是不可接受的
        if item["health_score"] < 100:
            assert item["issues"]


# ---------------------------------------------------------------------------
# 客服
# ---------------------------------------------------------------------------


def test_service_ticket_lifecycle_and_sla(client, reset, as_role):
    reset("sku_a_v1")
    as_role("cs_agent", "sunli")
    created = client.post(
        "/api/v1/service/tickets",
        json={"summary": "客户反馈外箱压坏，要求补发", "priority": "high", "reason_code": "DAMAGED", "sku": "SKU-A"},
    )
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    ticket_id = data["ticket_id"]
    assert data["sla_hours"] == 8

    # 已解决必须写说明：空说明的"已解决"等于没解决
    blank = client.post(f"/api/v1/service/tickets/{ticket_id}/transition", json={"status": "resolved", "note": ""})
    assert blank.status_code == 400

    resolved = client.post(
        f"/api/v1/service/tickets/{ticket_id}/transition",
        json={"status": "resolved", "note": "已安排补发并致歉"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["data"]["status"] == "resolved"

    closed = client.post(f"/api/v1/service/tickets/{ticket_id}/transition", json={"status": "closed"})
    assert closed.status_code == 200

    reopen = client.post(f"/api/v1/service/tickets/{ticket_id}/transition", json={"status": "open"})
    assert reopen.status_code == 409

    tickets = client.get("/api/v1/service/tickets").json()["data"]["items"]
    row = next(item for item in tickets if item["ticket_id"] == ticket_id)
    assert any(note["note"] == "已安排补发并致歉" for note in row["notes"])

    # SLA 概览会把 due_at 与业务时钟相减：SQLite 存的是 naive 时间，
    # 少一步 tz 补齐就在这里 500，而工单列表却是好的——最容易漏测的一类。
    sla = client.get("/api/v1/service/sla")
    assert sla.status_code == 200, sla.text
    assert sum(item["total"] for item in sla.json()["data"]["by_priority"]) >= 1
    voice = client.get("/api/v1/service/voice?days=30")
    assert voice.status_code == 200


def test_service_ticket_requires_service_case_permission(client, jwt_mode, unlock_all):
    token = _token_of(client, "zhouqiang")  # 财务无 service:read，路由级就挡
    response = client.post(
        "/api/v1/service/tickets",
        json={"summary": "越权建单测试", "priority": "normal"},
        headers=_auth(token),
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 财务
# ---------------------------------------------------------------------------


def test_finance_valuation_matches_holding_cost_base(client, reset):
    reset("sku_a_v1")
    valuation = client.get("/api/v1/finance/valuation").json()["data"]
    holding = client.get("/api/v1/finance/holding-cost").json()["data"]
    total = float(valuation["totals"]["amount"]["amount"])
    base = sum(float(item["amount"]["amount"]) for item in holding["items"])
    # 两张表必须基于同一批快照行，否则"库存占用"与"持有成本基数"会互相打脸
    assert round(total, 2) == round(base, 2)
    assert valuation["totals"]["sku_count"] > 0


def test_finance_is_read_only(client, jwt_mode, unlock_all):
    token = _token_of(client, "zhouqiang")
    assert client.get("/api/v1/finance/valuation", headers=_auth(token)).status_code == 200
    # 财务没有 draft 能力，任何写接口都该被拒
    response = client.post(
        "/api/v1/operations/promotions",
        json={"sku": "SKU-A", "start_date": "2027-02-01", "end_date": "2027-02-02"},
        headers=_auth(token),
    )
    assert response.status_code == 403
