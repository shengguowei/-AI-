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

from datetime import UTC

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
    submission = submitted.json()["data"]
    approval_no = submission["approval_no"]
    approval_id = submission["approval_id"]

    # 采购员自己批不了自己的单：能力层直接挡
    denied = client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "reason": "自己批自己"},
    )
    assert denied.status_code == 403

    # 有金额就必须展开审批链：至少一级，金额越大级数越多
    steps = submission["steps"]
    assert steps, "带金额的采购单必须按规则展开审批级次"
    assert [step["level"] for step in steps] == list(range(1, len(steps) + 1))

    # 逐级签字。跳级会被拒（这里顺手验一次：用最后一级的角色去批第一级）
    actors = {"pur_manager": "linna", "pur_head": "zhengkai", "exec": "zhangwei"}
    if len(steps) > 1:
        as_role(steps[-1]["role"], actors[steps[-1]["role"]])
        jumped = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "reason": "越级审批"},
        )
        assert jumped.status_code == 403
        assert jumped.json()["error"]["details"]["level"] == 1

    for index, step in enumerate(steps):
        as_role(step["role"], actors[step["role"]])
        approved = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "reason": "预算内，同意"},
        )
        assert approved.status_code == 200, approved.text
        is_last = index == len(steps) - 1
        # 最后一级之前，单据不能变成 approved——否则"批了一半"就等于"整单放行"
        assert approved.json()["data"]["status"] == ("approved" if is_last else "partially_approved")
        assert approved.json()["data"]["current_level"] == (None if is_last else step["level"] + 1)

    as_role("pur_buyer", "chenhao")
    orders = client.get("/api/v1/purchasing/orders").json()["data"]["items"]
    row = next(item for item in orders if item["po_no"] == po_no)
    # 审批通过必须把采购单推进到 approved——只改审批单不改业务单，
    # 采购单会永远停在"待审批"，物流与财务都看不到"可以发货"的信号。
    assert row["status"] == "approved"
    assert row["approval_no"] == approval_no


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


# ---------------------------------------------------------------------------
# 审计留痕：SV-06 工单流转 / OP-06 促销状态变更
# ---------------------------------------------------------------------------
#
# 这两张卡解决的是同一个问题：人直接在页面上点出来的动作没有痕迹。
# Agent 的动作用 `action_request → approval → action_log` 留痕，人工动作此前
# 只写 payload 或干脆只回显。审计页因此只看得见机器干的活。
#
# 断言分三层，缺一层都挡不住回归：
# ① 成功才留痕（失败路径不写）；
# ② evidence 的 before/after 与响应一致（不是随手写个字符串）；
# ③ 审计接口按 decision 能查回来（写进库但查不到等于没写）。


def _audit_rows(decision: str) -> list[dict]:
    """取某类决定的所有审计行，转成纯 dict —— 出了 session 之后 ORM 对象会失效。"""
    from core.db.models import ActionLog

    with session_scope() as session:
        rows = session.query(ActionLog).filter(ActionLog.decision == decision).all()
        return [
            {"log_no": row.log_no, "decision_by": row.decision_by, "evidence": dict(row.evidence or {})}
            for row in rows
        ]


def test_ticket_transition_writes_audit_log(client, reset, as_role):
    reset("sku_a_v1")
    as_role("cs_agent", "sunli")
    created = client.post(
        "/api/v1/service/tickets",
        json={"summary": "客户反馈外箱压坏，要求补发", "priority": "high", "reason_code": "DAMAGED", "sku": "SKU-A"},
    )
    assert created.status_code == 200, created.text
    ticket_id = created.json()["data"]["ticket_id"]
    ticket_no = created.json()["data"]["ticket_no"]

    before_count = len(_audit_rows("service_ticket_transitioned"))

    # 非法迁移（open → closed 不在状态机里）必须 409，且不留痕。
    # 只测"成功会写"是不够的：如果写在校验之前，失败也会留痕，
    # 审计页会出现"某人关闭了工单"而工单其实没关——比不留痕更难解释。
    rejected = client.post(f"/api/v1/service/tickets/{ticket_id}/transition", json={"status": "closed"})
    assert rejected.status_code == 409
    assert len(_audit_rows("service_ticket_transitioned")) == before_count

    ok = client.post(
        f"/api/v1/service/tickets/{ticket_id}/transition",
        json={"status": "resolved", "note": "已安排补发并致歉"},
    )
    assert ok.status_code == 200, ok.text
    rows = _audit_rows("service_ticket_transitioned")
    assert len(rows) == before_count + 1

    mine = [row for row in rows if row["evidence"].get("ticket_id") == ticket_id]
    assert len(mine) == 1
    evidence = mine[0]["evidence"]
    assert evidence["ticket_no"] == ticket_no
    assert evidence["before"] == "open"
    assert evidence["after"] == "resolved"
    # 中文说明要原样落库，不能被转义成 unicode 转义序列或截断
    assert evidence["note"] == "已安排补发并致歉"
    assert mine[0]["decision_by"] == "sunli"

    # 审计接口按 decision 过滤能查到这一条（写进库但查不到 = 没写）
    as_role("admin", "pytest")
    logs = client.get("/api/v1/audit/action-logs?decision=service_ticket_transitioned&limit=200")
    assert logs.status_code == 200, logs.text
    assert any(item["log_no"] == mine[0]["log_no"] for item in logs.json()["data"])


def test_promotion_status_change_writes_audit(client, reset, as_role):
    reset("sku_a_v1")
    as_role("ops_specialist", "zhaomin")
    created = client.post(
        "/api/v1/operations/promotions",
        json={"sku": "SKU-A", "start_date": "2027-02-01", "end_date": "2027-02-05", "uplift_ratio": 1.1},
    )
    assert created.status_code == 200, created.text
    plan_id = created.json()["data"]["plan_id"]

    before_count = len(_audit_rows("promotion_status_changed"))
    started = client.post(
        f"/api/v1/operations/promotions/{plan_id}/status",
        json={"status": "active", "reason": "旺季冲量，库龄已到 45 天"},
    )
    assert started.status_code == 200, started.text
    body = started.json()["data"]

    rows = _audit_rows("promotion_status_changed")
    assert len(rows) == before_count + 1
    mine = [row for row in rows if row["evidence"].get("plan_id") == plan_id]
    assert len(mine) == 1
    evidence = mine[0]["evidence"]
    assert evidence["sku"] == "SKU-A"
    assert evidence["before"] == body["before"]
    assert evidence["after"] == body["status"]
    assert evidence["reason"] == "旺季冲量，库龄已到 45 天"

    # 非法迁移（active → planned）不写审计
    count_now = len(_audit_rows("promotion_status_changed"))
    back = client.post(f"/api/v1/operations/promotions/{plan_id}/status", json={"status": "planned"})
    assert back.status_code == 409
    assert len(_audit_rows("promotion_status_changed")) == count_now


def test_promotion_status_audit_absent_for_forbidden_role(client, jwt_mode, unlock_all):
    """403 不能留痕：财务没有 promotion:draft，连"尝试"都不该出现在审计里。

    plan_id 直接落库取，不走接口——财务连 `GET /operations/promotions` 都会被
    路由级 `promotion:read` 拦下（这是对的），拿不到 id 不代表测不了这件事。
    """
    from datetime import UTC, date, datetime

    from core.db.models import PromotionPlan
    from core.ids import ulid

    with session_scope() as session:
        plan = PromotionPlan(
            id=ulid(),
            sku="SKU-A",
            marketplace="US",
            start_date=date(2027, 3, 1),
            end_date=date(2027, 3, 5),
            status="planned",
            created_at=datetime(2026, 10, 4, 8, 0, tzinfo=UTC),
        )
        session.add(plan)
        session.flush()
        plan_id = plan.id

    token = _token_of(client, "zhouqiang")
    count_before = len(_audit_rows("promotion_status_changed"))
    response = client.post(
        f"/api/v1/operations/promotions/{plan_id}/status",
        json={"status": "active", "reason": "越权尝试"},
        headers=_auth(token),
    )
    assert response.status_code == 403
    assert len(_audit_rows("promotion_status_changed")) == count_before


# ---------------------------------------------------------------------------
# 工单优先级提列：SV-05
# ---------------------------------------------------------------------------


def _seed_tickets(now, urgent_older: int, normal_newer: int) -> None:
    """直接落库，制造「urgent 更早、normal 更新」的分布。

    为什么不用接口建：业务时钟是固定的（`DbClock` 读 `mock_clock` 单行），
    连续建单的 `created_at` 全部相同，排序不稳定，测不出"先截断再过滤"这个 bug。
    直接写不同的 `created_at` 才是确定的。
    """
    from datetime import timedelta

    from core.db.models import TaskTicket
    from core.ids import ulid

    with session_scope() as session:
        for index in range(urgent_older):
            session.add(
                TaskTicket(
                    id=ulid(),
                    ticket_no=ulid(),
                    type="service_case",
                    sku="SKU-A",
                    payload={"summary": "紧急积压单", "reason_code": "DAMAGED", "priority": "urgent"},
                    status="open",
                    priority="urgent",
                    assignee="sunli",
                    due_at=now,
                    created_at=now - timedelta(hours=10 + index),
                )
            )
        for index in range(normal_newer):
            session.add(
                TaskTicket(
                    id=ulid(),
                    ticket_no=ulid(),
                    type="service_case",
                    sku="SKU-A",
                    payload={"summary": "普通新单", "reason_code": "SIZE_MISMATCH", "priority": "normal"},
                    status="open",
                    priority="normal",
                    assignee="sunli",
                    due_at=now,
                    created_at=now - timedelta(hours=index),
                )
            )


def test_ticket_priority_filter_runs_before_limit(client, reset):
    """`limit=8&priority=urgent` 在有 8 条更早的 urgent、8 条更新的 normal 时返回 8 条。

    旧实现是「先取最新 8 条，再在内存里筛 urgent」——最新 8 条全是 normal，
    于是返回 0 条，且状态码 200、不报任何错。这正是这张卡要修的东西。
    """
    from core.clock import DbClock

    reset("sku_a_v1")
    with session_scope() as session:
        now = DbClock(session).now()
    _seed_tickets(now, urgent_older=8, normal_newer=8)

    response = client.get("/api/v1/service/tickets?priority=urgent&limit=8")
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) == 8
    assert {item["priority"] for item in items} == {"urgent"}
    # summary 也必须基于过滤后的集合，否则"紧急 0 条"和列表里 8 条自相矛盾
    assert response.json()["data"]["summary"]["total"] == 8


def test_ticket_priority_column_matches_payload(client, reset, as_role):
    as_role("cs_agent", "sunli")
    created = client.post(
        "/api/v1/service/tickets",
        json={"summary": "尺码不符，客户申请换货", "priority": "urgent", "reason_code": "SIZE_MISMATCH"},
    )
    assert created.status_code == 200, created.text
    ticket_id = created.json()["data"]["ticket_id"]

    from core.db.models import TaskTicket

    with session_scope() as session:
        row = session.get(TaskTicket, ticket_id)
        # 双写：列与 payload 必须一致，否则"按列筛"与"按 payload 显示"会打架
        assert row.priority == "urgent"
        assert row.payload["priority"] == "urgent"

    # 按优先级能筛到刚建的单（这条同时也验证了写入端没漏掉列）
    listed = client.get("/api/v1/service/tickets?priority=urgent&limit=50").json()["data"]["items"]
    assert any(item["ticket_id"] == ticket_id for item in listed)


def test_ticket_priority_rejects_unknown_value(client, reset):
    """写错的优先级要 400，不能安静地返回空列表。"""
    response = client.get("/api/v1/service/tickets?priority=highh")
    assert response.status_code == 400
    assert "urgent" in response.json()["error"]["details"]["allowed"]


# ---------------------------------------------------------------------------
# 多级审批流：PO-08
# ---------------------------------------------------------------------------
#
# 三条要命的性质：
# ① 金额越大签字越多，且级次是**累加**不是分流（6,000 要两级，不是只找负责人）；
# ② 只批完一部分时采购单**不能**推进（否则一半审批换来整单放行）；
# ③ 超时要能退回（否则某一级没人持有角色 → 单据永久卡住，只能翻库救）。

def _expected_levels(amount: float) -> int:
    if amount < 5000:
        return 1
    if amount < 20000:
        return 2
    return 3


def _draft_order(client, qty: int) -> dict:
    created = client.post(
        "/api/v1/purchasing/orders",
        json={"sku": "SKU-A", "warehouse_code": "WH-A", "qty": qty, "force": True},
    )
    assert created.status_code == 200, created.text
    return created.json()["data"]


def test_purchase_order_levels_follow_amount(client, reset, as_role):
    """级数由金额决定：6,000 两级、25,000 三级，且级次是累加链。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    probe = _draft_order(client, 1)
    unit = float(probe["unit_cost"])
    assert unit > 0, "数据集里 SKU-A 必须有批次成本，否则金额口径无从谈起"

    qty = max(1, int(6000 / unit) + 1)
    order = _draft_order(client, qty)
    amount = float(order["amount"]["amount"])

    submitted = client.post(f"/api/v1/purchasing/orders/{order['po_no']}/submit")
    assert submitted.status_code == 200, submitted.text
    body = submitted.json()["data"]
    steps = body["steps"]
    assert len(steps) == _expected_levels(amount), f"金额 {amount} 应展开 {_expected_levels(amount)} 级，实际 {len(steps)}"
    # 级次必须从 1 连续，且角色链是 主管 → 负责人 → 管理层
    assert [step["level"] for step in steps] == list(range(1, len(steps) + 1))
    assert steps[0]["role"] == "pur_manager"
    if len(steps) >= 2:
        assert steps[1]["role"] == "pur_head"
    if len(steps) >= 3:
        assert steps[2]["role"] == "exec"
    assert body["current_level"] == 1


def test_partial_approval_does_not_release_order_then_reject_does(client, reset, as_role):
    """第一级通过 → 单据 partially_approved、采购单仍待审批；第二级驳回 → 两边同时 rejected。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    probe = _draft_order(client, 1)
    unit = float(probe["unit_cost"])
    order = _draft_order(client, max(1, int(6000 / unit) + 1))
    submitted = client.post(f"/api/v1/purchasing/orders/{order['po_no']}/submit").json()["data"]
    steps = submitted["steps"]
    assert len(steps) >= 2, "本用例需要至少两级的金额档位"

    # 第一级：采购主管通过
    as_role("pur_manager", "linna")
    first = client.post(
        f"/api/v1/approvals/{submitted['approval_id']}/decide",
        json={"decision": "approve", "reason": "价格合理，同意"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["status"] == "partially_approved"
    assert first.json()["data"]["current_level"] == 2

    # 关键断言：只批了一半，采购单必须还停在 pending_approval
    as_role("pur_buyer", "chenhao")
    row = next(
        item
        for item in client.get("/api/v1/purchasing/orders").json()["data"]["items"]
        if item["po_no"] == order["po_no"]
    )
    assert row["status"] == "pending_approval"
    assert row["approval"]["status"] == "partially_approved"
    assert row["approval"]["current_level"] == 2
    assert row["approval"]["current_label"] == "采购负责人"

    # 越级：第二级没轮到时，管理层也不能直接批第三级
    if len(steps) >= 3:
        as_role("exec", "zhangwei")
        skipped = client.post(
            f"/api/v1/approvals/{submitted['approval_id']}/decide",
            json={"decision": "approve", "reason": "越级审批"},
        )
        assert skipped.status_code == 403
        assert skipped.json()["error"]["details"]["required_role"] == "pur_head"

    # 第二级：采购负责人驳回，整单终结
    as_role("pur_head", "zhengkai")
    rejected = client.post(
        f"/api/v1/approvals/{submitted['approval_id']}/decide",
        json={"decision": "reject", "reason": "成本高于目标价，退回重新核算"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["status"] == "rejected"
    # 驳回后不该还有"待批"的级次，否则单据在列表里看起来还能批
    assert all(step["status"] != "pending" for step in rejected.json()["data"]["steps"])
    assert rejected.json()["data"]["current_level"] is None

    as_role("pur_buyer", "chenhao")
    row = next(
        item
        for item in client.get("/api/v1/purchasing/orders").json()["data"]["items"]
        if item["po_no"] == order["po_no"]
    )
    # 审批驳回必须同步到业务单，否则采购员看到"待审批"，实际永远批不过
    assert row["status"] == "rejected"


def test_submitter_cannot_approve_own_order(client, reset, as_role):
    """采购主管自己下单、自己批第一级——角色上合法，但必须被"发起人回避"挡住。"""
    reset("sku_a_v1")
    as_role("pur_manager", "linna")
    order = _draft_order(client, 1)
    submitted = client.post(f"/api/v1/purchasing/orders/{order['po_no']}/submit")
    assert submitted.status_code == 200, submitted.text
    approval_id = submitted.json()["data"]["approval_id"]

    own = client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "reason": "我自己批"},
    )
    assert own.status_code == 403
    assert own.json()["error"]["details"]["requested_by"] == "linna"


def test_expired_approval_returns_order_to_draft(client, reset, as_role):
    """超时未批完 → 审批单 expired、采购单退回 draft，并且留下审批超时审计。

    这是这张卡自己列出的风险「审批链配置错 → 单据永久卡住」的兜底：
    只要有一级没人能批，单据就会在 24 小时后自动退回，采购员能重新提交。
    """
    from datetime import timedelta

    from core.db.models import ActionLog, Approval

    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    order = _draft_order(client, 1)
    submitted = client.post(f"/api/v1/purchasing/orders/{order['po_no']}/submit").json()["data"]

    # 直接把到期时间拨到过去，等价于"业务时钟往前走了 24 小时"。
    # 比调时钟更可控：调时钟会连带影响 SLA、库龄等一堆别的东西。
    with session_scope() as session:
        approval = session.get(Approval, submitted["approval_id"])
        approval.expires_at = approval.expires_at - timedelta(hours=25)
        session.flush()

    as_role("admin", "pytest")
    listed = client.get("/api/v1/approvals?status=pending")
    assert listed.status_code == 200, listed.text
    assert all(item["approval_no"] != submitted["approval_no"] for item in listed.json()["data"]["items"])

    with session_scope() as session:
        approval = session.get(Approval, submitted["approval_id"])
        assert approval.status == "expired"
        logs = [
            row
            for row in session.query(ActionLog).filter(ActionLog.decision == "approval_expired").all()
            if (row.evidence or {}).get("approval_id") == submitted["approval_id"]
        ]
        assert len(logs) == 1
        assert logs[0].decision_by == "system:timeout"

    as_role("pur_buyer", "chenhao")
    row = next(
        item
        for item in client.get("/api/v1/purchasing/orders").json()["data"]["items"]
        if item["po_no"] == order["po_no"]
    )
    # 退回草稿，采购员可以改完再提交；停在 pending_approval 就只能人工改库
    assert row["status"] == "draft"


def test_expand_steps_uses_thresholds_not_buckets(client):
    """规则引擎的边界：5,000 与 20,000 是"从这一级起生效"，不是区间开闭问题。"""
    from datetime import UTC, datetime
    from decimal import Decimal as D

    from core.db.models import Approval
    from core.gate import approval as approval_gate
    from core.ids import ulid

    cases = {
        D("0"): [1],
        D("4999.99"): [1],
        D("5000"): [1, 2],
        D("19999.99"): [1, 2],
        D("20000"): [1, 2, 3],
        D("250000"): [1, 2, 3],
    }
    with session_scope() as session:
        for index, (amount, expected) in enumerate(cases.items()):
            approval = Approval(
                id=ulid(),
                approval_no=f"APR-TEST-{index}",
                biz_type="purchase_request",
                biz_id=ulid(),
                status="pending",
                requested_by="pytest",
                requested_at=datetime(2026, 10, 4, 8, 0, tzinfo=UTC),
                amount=amount,
                currency="USD",
                expires_at=datetime(2026, 10, 5, 8, 0, tzinfo=UTC),
                snapshot_version="test",
                created_at=datetime(2026, 10, 4, 8, 0, tzinfo=UTC),
            )
            session.add(approval)
            session.flush()
            steps = approval_gate.expand_steps(session, approval, amount)
            assert [step.level for step in steps] == expected, f"金额 {amount} 级次不对"

        # 没有金额 → 不展开（Agent 动作单保持单级审批，行为不变）
        no_amount = Approval(
            id=ulid(),
            approval_no="APR-TEST-NONE",
            biz_type="purchase_request",
            biz_id=ulid(),
            status="pending",
            requested_by="agent",
            requested_at=datetime(2026, 10, 4, 8, 0, tzinfo=UTC),
            amount=None,
            currency="USD",
            expires_at=datetime(2026, 10, 5, 8, 0, tzinfo=UTC),
            snapshot_version="test",
            created_at=datetime(2026, 10, 4, 8, 0, tzinfo=UTC),
        )
        session.add(no_amount)
        session.flush()
        assert approval_gate.expand_steps(session, no_amount, None) == []


# ---------------------------------------------------------------------------
# 成本核算双口径：FIN-08
# ---------------------------------------------------------------------------
#
# 这张卡原本写的是"移动加权平均（avg_cost 表）"。实现时发现算不了：
# 移动加权要的是**出库时的加权单价**，即成本流水历史，而 `inventory_ledger`
# 只有 `qty_delta`，没有成本字段，也没法用今天的成本倒推历史出库单价。
#
# 所以落地的是"现存加权"（按当前在库批次数量给 SKU 加权），并把它与批次口径
# 逐批对照。能用它回答的问题变了一个：不是"上月出库成本多少"，而是
# "如果统一按加权价记账，哪些批次会增值、哪些会减值、合计会变多少"。
#
# 恒等式：合计差额必然为 0（重加权不改变总额）。这个 0 是自检，
# 一旦不为 0 就说明有行被重复计入或漏计——所以它必须被断言，而不是被忽视。


def test_cost_basis_dual_caliber_math(client, monkeypatch):
    """两批不同成本 + 跨仓一批：验算加权单价、逐批差异与合计恒为 0。"""
    from types import SimpleNamespace

    from apps.api.routers import finance

    def line(sku, warehouse, batch_id, qty, amount):
        return SimpleNamespace(
            sku=sku,
            warehouse_code=warehouse,
            batch_id=batch_id,
            available_qty=qty,
            reserved_qty=0,
            unsellable_qty=0,
            frozen_qty=0,
            amount=amount,
            currency="USD",
        )

    fake = [
        # 同仓两批：20 与 30，数量各半 → 仓内实价平均 24
        line("SKU-X", "WH-A", "b1", 60, 1200),
        line("SKU-X", "WH-A", "b2", 40, 1200),
        # 另一个仓：30
        line("SKU-X", "WH-B", "b3", 100, 3000),
        # 数量为 0 的行必须被忽略，否则会拉低加权单价
        line("SKU-X", "WH-C", "b4", 0, 0),
    ]
    monkeypatch.setattr(finance, "_lines", lambda ctx: fake)

    body = client.get("/api/v1/finance/cost-basis").json()["data"]
    # 全公司加权单价 = 5400 / 200 = 27，落在两批实价 20 与 30 之间
    assert body["by_sku"][0]["weighted_unit_cost"] == "27.0000"
    assert 20 <= float(body["by_sku"][0]["weighted_unit_cost"]) <= 30

    items = {item["batch_id"]: item for item in body["items"]}
    assert "b4" not in items, "数量为 0 的批次不该出现在对照表里"
    # 20 的批被拉到 27 → 增值 +420；30 的批被压到 27 → 减值 -120
    assert items["b1"]["batch"]["unit_cost"] == "20.0000"
    assert items["b1"]["diff_amount"] == "420.0000"
    assert items["b2"]["diff_amount"] == "-120.0000"
    assert items["b3"]["diff_amount"] == "-300.0000"

    # 恒等式：逐批差异相加为 0
    assert sum(float(item["diff_amount"]) for item in body["items"]) == 0
    assert body["totals"]["diff_amount"] == "0.0000"
    assert body["totals"]["batch_amount"] == body["totals"]["weighted_amount"] == "5400.0000"
    # 口径只影响单价，不影响数量
    assert body["totals"]["qty"] == 200
    assert body["totals"]["qty_matches"] is True


def test_cost_basis_matches_real_valuation(client, reset):
    """真实快照上：批次口径合计必须等于估值合计，且数量两视角一致。"""
    reset("sku_a_v1")
    basis = client.get("/api/v1/finance/cost-basis").json()["data"]
    valuation = client.get("/api/v1/finance/valuation").json()["data"]

    assert basis["items"], "快照里必须有库存批次"
    # 同一批快照行，两个接口不能算出两个总额
    assert round(float(basis["totals"]["batch_amount"]), 2) == round(
        float(valuation["totals"]["amount"]["amount"]), 2
    )
    assert basis["totals"]["qty"] == valuation["totals"]["qty"]
    assert basis["totals"]["qty_matches"] is True
    assert abs(float(basis["totals"]["diff_amount"])) <= 0.01
    # 每个 SKU 的批次实价合计与加权重估合计也必须一致（重加权不改变总额）
    for row in basis["by_sku"]:
        assert abs(float(row["batch_amount"]) - float(row["weighted_amount"])) <= 0.01


def test_purchase_approval_carries_readable_business_summary(client, reset, as_role):
    """采购审批必须带业务摘要。

    采购单不是 Agent 单：`biz_id` 指向 `inbound_order` 而不是 `action_request`，
    审批列表按 action 去读会得到 None，前端拼串就成了
    "undefined × undefined @undefined"。接口必须自己把摘要递出来，
    不能指望前端去猜 payload 的键。
    """
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    order = _draft_order(client, 5)
    submitted = client.post(f"/api/v1/purchasing/orders/{order['po_no']}/submit")
    assert submitted.status_code == 200, submitted.text
    approval_id = submitted.json()["data"]["approval_id"]

    as_role("admin", "pytest")
    listed = client.get("/api/v1/approvals?status=pending").json()["data"]["items"]
    row = next(item for item in listed if item["approval_id"] == approval_id)
    assert row["biz_type"] == "purchase_request"
    assert row["action"] is None, "采购审批本来就没有 action_request，这里确认不是偶发的 None"

    biz = row["biz"]
    assert biz is not None, "采购审批必须返回 biz 摘要"
    assert biz["biz_no"] == order["po_no"]
    assert biz["warehouse_code"] == "WH-A"
    assert biz["sku_count"] >= 1
    assert biz["qty"] == 5
    assert biz["supplier"], "摘要里必须给出供应商名，审批人要看得出这批货向谁买"

    # 详情页用同一份摘要，避免列表和详情两处逻辑漂移
    detail = client.get(f"/api/v1/approvals/{approval_id}").json()["data"]
    assert detail["biz"]["biz_no"] == order["po_no"]


def _seed_agent_approval(sku: str = "SKU-A") -> tuple[str, str]:
    """在库里放一张 Agent 单 + 对应审批单，用来验证老路径没被新摘要逻辑改坏。

    快照里不一定有 Agent 审批（取决于夹具），靠"碰巧有"写的断言在换数据集时
    会静默跳过。这里自己造一张，断言才有意义。
    """
    from datetime import datetime, timedelta

    from core.db.models import ActionRequest, Approval
    from core.ids import ulid

    with session_scope() as session:
        now = datetime.now(UTC)
        action = ActionRequest(
            id=ulid(),
            action_no=f"ACT-TEST-{ulid()[:8]}",
            action_type="replenish_transfer",
            agent="inventory_risk",
            run_id="RUN-TEST",
            payload={"sku": sku, "qty": 120, "warehouse_code": "WH-A"},
            status="awaiting_approval",
            risk_level="high",
            requires_approval=True,
            idempotency_key=f"idem-test-{ulid()[:10]}",
            snapshot_version="S-TEST",
            created_at=now,
        )
        session.add(action)
        session.flush()
        approval = Approval(
            id=ulid(),
            approval_no=f"APR-TEST-{ulid()[:6]}",
            biz_type="replenish_transfer",
            biz_id=action.id,
            status="pending",
            requested_by="inventory_risk",
            requested_at=now,
            amount=None,
            currency="USD",
            expires_at=now + timedelta(hours=24),
            snapshot_version="S-TEST",
            created_at=now,
        )
        session.add(approval)
        session.flush()
        action.approval_id = approval.id
        session.flush()
        return approval.id, action.id



def test_non_purchase_approvals_keep_action_payload(client, reset, as_role):
    """Agent 单不动：biz 为空、action.payload 照旧可读，不许新摘要逻辑把老路径改坏。"""
    reset("sku_a_v1")
    approval_id, action_id = _seed_agent_approval()

    as_role("admin", "pytest")
    listed = client.get("/api/v1/approvals?status=all").json()["data"]["items"]
    row = next(item for item in listed if item["approval_id"] == approval_id)

    assert row["biz"] is None, "非采购单据不该带 biz 摘要"
    assert row["action"] is not None
    assert row["action"]["action_id"] == action_id
    # 内容列要能拼出可读文案的原料必须还在
    assert row["action"]["payload"]["sku"] == "SKU-A"
    assert row["action"]["payload"]["qty"] == 120


# ---------------------------------------------------------------------------
# 供应商报价比价：PO-09
# ---------------------------------------------------------------------------
#
# 比价真正的难点不是排序，是"用哪一版报价"这件事必须可追溯。所以断言集中在：
# ① 同一 SKU 多家报价时给出「最低价 / 最快交期」两个候选，并写出取舍；
# ② 过期报价不参与比较，但必须单独列回来说明为什么被排除；
# ③ 阶梯取 min_qty ≤ 下单量的最高档（反过来取会把金额算高）；
# ④ 指定报价下单时，单价、供应商、计价来源三者必须一致。


def _suggestion_for(client, sku: str) -> dict | None:
    body = client.get("/api/v1/purchasing/suggestions").json()["data"]
    rows = [item for item in body["items"] if item["sku"] == sku]
    return rows[0] if rows else None


def test_supplier_quotes_give_two_candidates_with_tradeoff(client, reset, as_role):
    """同一 SKU 两家有效报价 → 最低价与最快交期分别给了两家，且写清取舍。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    row = _suggestion_for(client, "SKU-A")
    assert row is not None and row["net_need"] > 0, "SKU-A 数据集里应有正的净需求"

    quotes = row["quotes"]
    assert quotes is not None, "需要补货的行必须给出比价"
    assert quotes["comparable"] is True, "演示数据集里 SKU-A 应有两家以上报价"
    best_price, fastest = quotes["best_price"], quotes["best_leadtime"]
    assert best_price and fastest
    assert best_price["supplier_code"] != fastest["supplier_code"], (
        "最低价与最快交期应分别来自不同供应商，否则演示不出取舍"
    )
    assert float(fastest["unit_price"]) > float(best_price["unit_price"])
    assert fastest["leadtime_days"] < best_price["leadtime_days"]
    # 取舍文案必须同时提到钱和天数，只说一句"建议选XX"没法支撑决策
    tradeoff = quotes["tradeoff"]
    assert tradeoff and best_price["supplier_name"] in tradeoff and "天" in tradeoff
    # 口径必须随响应返回：前端显示的就是这段文字，不是藏在实现里
    assert quotes["basis"]["rule"] and quotes["basis"]["as_of"]
    assert quotes["basis"]["qty"] == row["order_qty"]


def test_expired_quote_is_excluded_but_still_listed(client, reset, as_role):
    """过期报价不参与比价，但必须显式列出——否则用户以为界面漏了它。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    quotes = _suggestion_for(client, "SKU-A")["quotes"]

    expired = quotes["expired"]
    assert expired, "演示数据集里应有一张已过期报价"
    cheapest_expired = min(expired, key=lambda row: float(row["unit_price"]))
    assert cheapest_expired["reason"] and "过期" in cheapest_expired["reason"]
    # 关键断言：过期那张比所有在列候选都便宜，却没被选为最低价
    assert float(cheapest_expired["unit_price"]) < float(quotes["best_price"]["unit_price"])
    assert cheapest_expired["quote_no"] not in {row["quote_no"] for row in quotes["candidates"]}


def test_quote_price_can_be_applied_to_order(client, reset, as_role):
    """指定报价下单：单价、供应商、计价来源三者一致，且 HttpResponse 留痕。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    suggestion = _suggestion_for(client, "SKU-A")
    target = suggestion["quotes"]["best_leadtime"]  # 最快那家：价格贵、交期短
    qty = max(int(target["min_qty"]), suggestion["order_qty"])

    created = client.post(
        "/api/v1/purchasing/orders",
        json={
            "sku": "SKU-A",
            "warehouse_code": "WH-A",
            "qty": qty,
            "force": True,
            "quote_no": target["quote_no"],
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()["data"]
    assert body["quote_applied"] is True
    assert body["cost_source"] == f"quote:{target['quote_no']}"
    assert body["unit_cost"] == target["unit_price"]
    assert body["supplier"]["code"] == target["supplier_code"]
    assert float(body["amount"]["amount"]) == qty * float(target["unit_price"])
    # 用了报价单承诺的交期，而不是档案里的历史均值
    assert body["expected_arrival"] != suggestion["expected_arrival"]

    rows = _audit_rows("purchase_drafted")
    mine = [row for row in rows if row["evidence"].get("payload", {}).get("quote_no") == target["quote_no"]]
    assert len(mine) == 1, "按哪张报价下单必须写进审计"


def test_expired_quote_falls_back_to_batch_cost(client, reset, as_role):
    """指定过期报价下单不能被采纳：金额宁可退回保守口径，也不能用失效价。"""
    reset("sku_a_v1")
    as_role("pur_buyer", "chenhao")
    suggestion = _suggestion_for(client, "SKU-A")
    expired = min(suggestion["quotes"]["expired"], key=lambda row: float(row["unit_price"]))
    qty = max(int(expired["min_qty"]), suggestion["order_qty"])

    created = client.post(
        "/api/v1/purchasing/orders",
        json={
            "sku": "SKU-A",
            "warehouse_code": "WH-A",
            "qty": qty,
            "force": True,
            "quote_no": expired["quote_no"],
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()["data"]
    assert body["quote_applied"] is False
    assert body["cost_source"] == "batch_cost"
    assert float(body["unit_cost"]) != float(expired["unit_price"])
