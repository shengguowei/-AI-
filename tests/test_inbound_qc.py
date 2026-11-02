"""入库质检卡点：八关顺序、放行条件、三条回流。

这些用例守的是四件事，每件都能对应到一次真实事故：

1. **顺序不能跳**：标签没过就查内物一致性，等于先假设标签是对的；
2. **卡点不全过不能转可售**：这是"货什么时候算库存"的唯一开关，
   放松一次，库存金额与可售量就同时失真；
3. **不合格必须有原因码与回流路径**：只写"不合格"三个字，
   月度统计与追责都做不了；
4. **拒收是整轮作废**：返工换了标签，上一轮的"通过"不能继续算数。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from core.db.session import session_scope

PASSWORD = "Demo@2026"
PRE_SHIP = ("eligibility", "label", "packaging", "sample_check")
RECEIVING = ("receive_scan", "carton_condition", "inner_consistency", "compliance")


def _seed_line(sku: str = "SKU-A", qty: int = 120, qty_shipped: int = 0, status: str = "draft") -> str:
    """建一张入库单 + 一行。默认停在"发货前质检中"（模型的默认状态）。"""
    from core.db.models import InboundOrder, InboundOrderLine, Supplier
    from core.ids import ulid

    now = datetime.now(UTC)
    with session_scope() as session:
        supplier = session.query(Supplier).first()
        assert supplier is not None
        order = InboundOrder(
            id=ulid(),
            po_no=f"PO-IQC-{ulid()[:8]}",
            supplier_id=supplier.id,
            warehouse_code="WH-A",
            status="open",
            currency=supplier.currency or "USD",
            created_at=now,
            updated_at=now,
        )
        session.add(order)
        session.flush()
        line = InboundOrderLine(
            id=ulid(),
            inbound_order_id=order.id,
            sku=sku,
            qty_ordered=qty,
            qty_shipped=qty_shipped,
            qty_received=0,
            unit_cost=12,
            mode="sea",
            status=status,
            created_at=now,
            updated_at=now,
        )
        session.add(line)
        session.flush()
        return line.id


def _check(client: TestClient, line_id: str, gate: str, **body) -> dict:
    payload = {"gate_code": gate, "result": "pass", **body}
    return client.post(f"/api/v1/inbound-qc/lines/{line_id}/check", json=payload)


def _pass_all(client: TestClient, line_id: str, codes) -> None:
    for code in codes:
        response = _check(client, line_id, code)
        assert response.status_code == 200, f"{code}: {response.text}"


@pytest.fixture()
def wh(client, reset):
    """仓储主管身份 + 干净的 SKU-A 数据集。"""
    reset("sku_a_v1")
    client.headers.update({"X-Role": "wh_manager", "X-Actor-Id": "liuyang"})
    yield client
    client.headers.update({"X-Role": "admin", "X-Actor-Id": "pytest"})


# ---------------------------------------------------------------------------
# 定义与顺序
# ---------------------------------------------------------------------------


def test_gate_definitions_are_ordered_and_explained(client, reset):
    reset("sku_a_v1")
    body = client.get("/api/v1/inbound-qc/gates").json()["data"]
    assert [phase["phase"] for phase in body["phases"]] == ["pre_ship", "receiving"]
    gates = [gate for phase in body["phases"] for gate in phase["gates"]]
    assert len(gates) == 8
    assert [gate["seq"] for gate in gates] == list(range(1, 9))
    for gate in gates:
        # 判定口径必须随接口下发：前端不该再抄一份文案，抄了就会和规则分叉
        assert gate["requirement"], gate["code"]
        assert gate["allowed_routes"], gate["code"]
    assert {route["code"] for route in body["routes"]} == {"rework", "investigation", "rejection"}


def test_cannot_jump_gates_within_a_phase(wh):
    line_id = _seed_line()
    response = _check(wh, line_id, "packaging")
    assert response.status_code == 409, response.text
    details = response.json()["error"]["details"]
    assert details["blocking_gate"] == "eligibility"
    assert details["blocking_gate_name"] == "入仓资格与商品状态核查"


def test_cannot_check_receiving_gate_before_shipping(wh):
    line_id = _seed_line()
    _pass_all(wh, line_id, PRE_SHIP)
    response = _check(wh, line_id, "receive_scan")
    assert response.status_code == 409
    assert response.json()["error"]["details"]["required_state"] == "receiving_qc"


def test_ship_blocked_until_pre_ship_gates_pass(wh):
    line_id = _seed_line(qty_shipped=120)
    response = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["blocking_gate"] == "eligibility"

    _pass_all(wh, line_id, PRE_SHIP)
    shipped = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    assert shipped.status_code == 200, shipped.text
    assert shipped.json()["data"]["qc_state"] == "in_transit"


# ---------------------------------------------------------------------------
# 放行
# ---------------------------------------------------------------------------


def test_release_requires_all_eight_gates_and_creates_batch(wh):
    line_id = _seed_line(qty=120, qty_shipped=120)
    _pass_all(wh, line_id, PRE_SHIP)
    assert wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={}).status_code == 200
    assert wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={}).status_code == 200

    blocked = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={})
    assert blocked.status_code == 409, "到仓四关没过就转可售，等于把没检的货写进可用库存"
    details = blocked.json()["error"]["details"]
    assert details["blocking_gate"] == "receive_scan"
    assert details["blocking_phase"] == "receiving"

    _pass_all(wh, line_id, RECEIVING)
    released = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={})
    assert released.status_code == 200, released.text
    data = released.json()["data"]
    assert data["qc_state"] == "sellable"
    assert data["batch"]["created"] is True
    assert data["qty"] == 120
    assert data["batch"]["batch_no"].startswith("B-")

    with session_scope() as session:
        from core.db.models import Batch, BatchSegment

        batch = session.query(Batch).filter(Batch.batch_no == data["batch"]["batch_no"]).one()
        segments = session.query(BatchSegment).filter(BatchSegment.batch_id == batch.id).all()
        assert sum(segment.qty for segment in segments) == 120
        assert all(segment.sellable_status == "available" for segment in segments)

    again = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={})
    assert again.status_code == 409


def test_release_backfills_arrived_qty_to_purchase_line(wh):
    """转可售必须把到货量回写到采购行：否则"批次有 90 件在库、采购行到货 0 件"。

    这条守的是**同一件事只能有一个数**。批次是转可售这个动作的产物，采购行的
    `qty_received` 是单据侧的同一个事实；两边不一致时，溯源页上的
    「采购 600 / 到仓 0 / 在库 90」三行会自相矛盾，而这种矛盾没法用口径说明糊过去。
    """
    from core.db.models import Batch, InboundOrderLine
    from core.ids import ulid

    line_id = _seed_line(qty=120, qty_shipped=0)
    # 历史数据：批次已经在仓里，采购行却还写着到货 0（老库常见的断链形态）
    with session_scope() as session:
        line = session.get(InboundOrderLine, line_id)
        assert line is not None
        session.add(
            Batch(
                id=ulid(),
                batch_no=f"B-STALE-{ulid()[:6]}",
                sku=line.sku,
                warehouse_code="WH-A",
                first_received_at=datetime.now(UTC),
                qty_received=90,
                qty_remaining=90,
                unit_cost=12,
                currency="USD",
                inbound_order_id=line.inbound_order_id,
                quality_status="good",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    _pass_all(wh, line_id, PRE_SHIP)
    assert wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={}).status_code == 200
    assert wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={}).status_code == 200
    _pass_all(wh, line_id, RECEIVING)
    data = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={}).json()["data"]
    assert data["po"]["qty_received_before"] == 0
    assert data["po"]["qty_received"] == 90
    assert data["po"]["qty_ordered"] == 120
    assert data["po"]["changed"] is True
    assert data["po"]["line_status"] == "in_transit", "部分到货应停在在途，不能直接算到齐"

    with session_scope() as session:
        line = session.get(InboundOrderLine, line_id)
        assert int(line.qty_received or 0) == 90, "采购行的已到货量必须与批次一致"


def test_release_marks_line_received_when_arrived_in_full(wh):
    line_id = _seed_line(qty=120, qty_shipped=120)
    _pass_all(wh, line_id, PRE_SHIP)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={})
    _pass_all(wh, line_id, RECEIVING)
    data = wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={}).json()["data"]
    assert data["po"]["qty_received"] == 120
    assert data["po"]["line_status"] == "received"

    from core.db.models import InboundOrder, InboundOrderLine

    with session_scope() as session:
        line = session.get(InboundOrderLine, line_id)
        order = session.get(InboundOrder, line.inbound_order_id)
        assert int(line.qty_received or 0) == 120
        # 单头若还停在草稿，页面上就是"草稿单 + 已到货 120 件"，同样说不通
        assert order.status != "draft"


def test_check_after_release_is_rejected(wh):
    line_id = _seed_line(qty_shipped=60)
    _pass_all(wh, line_id, PRE_SHIP)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={})
    _pass_all(wh, line_id, RECEIVING)
    assert wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={}).status_code == 200

    response = _check(wh, line_id, "compliance")
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# 不合格与三条回流
# ---------------------------------------------------------------------------


def test_fail_requires_reason_code_and_allowed_route(wh):
    line_id = _seed_line()
    _pass_all(wh, line_id, ("eligibility",))

    no_reason = _check(wh, line_id, "label", result="fail")
    assert no_reason.status_code == 400
    assert "原因码" in no_reason.json()["error"]["message"]

    bad_route = _check(wh, line_id, "label", result="fail", reason_code="label_unscannable", route="rejection")
    assert bad_route.status_code == 400, "标签问题不能走拒收：拒收意味着货进不去，而重贴标就能解决"
    assert bad_route.json()["error"]["details"]["allowed"] == ["rework"]

    bad_reason = _check(wh, line_id, "label", result="fail", reason_code="not_a_reason")
    assert bad_reason.status_code == 400


def test_rework_flow_reopens_same_gate_with_second_attempt(wh):
    line_id = _seed_line()
    _pass_all(wh, line_id, ("eligibility",))
    failed = _check(
        wh,
        line_id,
        "label",
        result="fail",
        reason_code="label_unscannable",
        detail="覆膜起泡，连续 5 次扫码失败",
    )
    assert failed.status_code == 200, failed.text
    data = failed.json()["data"]
    assert data["qc_state"] == "rework"
    assert data["case"]["route"] == "rework"
    assert data["case"]["status"] == "open"

    # 异常单没关之前，这一行不能继续检
    during = _check(wh, line_id, "label")
    assert during.status_code == 409
    assert during.json()["error"]["details"]["case_no"] == data["case"]["case_no"]

    resolved = wh.post(
        f"/api/v1/inbound-qc/cases/{data['case']['case_no']}/resolve",
        json={"resolution": "工厂重贴 120 件，复扫 120/120 通过"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["data"]["qc_state"] == "pre_ship_qc"
    assert resolved.json()["data"]["reopen_gate"] == "label"

    recheck = _check(wh, line_id, "label", evidence={"scan_pass": 120})
    assert recheck.status_code == 200
    assert recheck.json()["data"]["attempt_no"] == 2, "重检要保留为第 2 次尝试，覆盖写会丢掉第一次的结论"
    assert recheck.json()["data"]["progress"]["passed_count"] == 2


def test_rejection_resets_whole_cycle(wh):
    line_id = _seed_line(qty_shipped=80)
    _pass_all(wh, line_id, PRE_SHIP)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={})
    _pass_all(wh, line_id, ("receive_scan",))

    failed = _check(
        wh,
        line_id,
        "carton_condition",
        result="fail",
        reason_code="carton_deformed",
        route="rejection",
        detail="3 箱严重变形",
    )
    assert failed.status_code == 200, failed.text
    data = failed.json()["data"]
    assert data["qc_state"] == "rejected"

    resolved = wh.post(
        f"/api/v1/inbound-qc/cases/{data['case']['case_no']}/resolve",
        json={"resolution": "转运海外仓返工，重建货件后重新预约"},
    )
    assert resolved.status_code == 200
    body = resolved.json()["data"]
    assert body["qc_cycle"] == 2, "拒收返工后标签与包装都换了，上一轮的通过不能继续算数"
    assert body["qc_state"] == "pre_ship_qc"
    assert body["progress"]["passed_count"] == 0, "新轮次必须从第 1 关重新开始"


def test_quantity_mismatch_opens_inbound_discrepancy(wh):
    line_id = _seed_line(qty=120, qty_shipped=120)
    _pass_all(wh, line_id, PRE_SHIP)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={})

    response = _check(
        wh,
        line_id,
        "receive_scan",
        result="fail",
        reason_code="quantity_mismatch",
        evidence={"expected_qty": 120, "actual_qty": 108},
        detail="实收 108，短收 12 件",
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["qc_state"] == "investigating"

    # 差异列表要 discrepancy:read，仓储主管没有——切回 admin 再看
    wh.headers.update({"X-Role": "admin", "X-Actor-Id": "pytest"})
    cases = wh.get("/api/v1/discrepancies?limit=50").json()["data"]
    hit = [row for row in cases if row["source"] == "inbound_qc"]
    assert hit, "数量不符必须落一张账实差异单，否则调查结论只能写在备注里"
    case = hit[0]
    assert case["book_qty"] == 120
    assert case["actual_qty"] == 108
    assert case["diff_qty"] == -12
    assert float(case["diff_amount"]["amount"]) < 0


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------


def test_qc_requires_permission(client, reset):
    reset("sku_a_v1")
    line_id = _seed_line()

    client.headers.update({"X-Role": "cs_agent", "X-Actor-Id": "sunli"})
    try:
        listed = client.get("/api/v1/inbound-qc/lines")
        assert listed.status_code == 403, "客服不该看到入库质检队列"
        blocked = client.post(
            f"/api/v1/inbound-qc/lines/{line_id}/check",
            json={"gate_code": "eligibility", "result": "pass"},
        )
        assert blocked.status_code == 403
    finally:
        client.headers.update({"X-Role": "admin", "X-Actor-Id": "pytest"})


def test_read_only_role_can_view_but_not_act(client, reset):
    reset("sku_a_v1")
    line_id = _seed_line()

    client.headers.update({"X-Role": "exec", "X-Actor-Id": "zhangwei"})
    try:
        listed = client.get("/api/v1/inbound-qc/lines")
        assert listed.status_code == 200
        detail = client.get(f"/api/v1/inbound-qc/lines/{line_id}")
        assert detail.status_code == 200
        assert len(detail.json()["data"]["gates"]) == 8

        blocked = client.post(
            f"/api/v1/inbound-qc/lines/{line_id}/check",
            json={"gate_code": "eligibility", "result": "pass"},
        )
        assert blocked.status_code == 403, "管理层只读：能看卡点进度，不能替仓库签字"
    finally:
        client.headers.update({"X-Role": "admin", "X-Actor-Id": "pytest"})


def test_audit_records_every_check_and_release(wh):
    line_id = _seed_line(qty_shipped=50)
    _pass_all(wh, line_id, PRE_SHIP)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/ship", json={})
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/receive", json={})
    _pass_all(wh, line_id, RECEIVING)
    wh.post(f"/api/v1/inbound-qc/lines/{line_id}/release", json={})

    # 审计列表接口不返回 evidence（明细要逐条取），这里直接读库：断言的是"有没有签字记录"
    from core.db.models import ActionLog

    with session_scope() as session:
        logs = session.query(ActionLog).all()
        mine = [row for row in logs if (row.evidence or {}).get("line_id") == line_id]
        decisions = {row.decision for row in mine}
    assert "inbound_qc_checked" in decisions
    assert "inbound_shipped" in decisions
    assert "inbound_received" in decisions
    assert "inbound_released" in decisions
    checked = [row for row in mine if row.decision == "inbound_qc_checked"]
    assert len(checked) == 8, "八关每一关都要有独立的签字记录"
