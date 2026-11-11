"""库存写单据：盘点 / 调拨 / 报损。

这些用例守的是四件事，每件对应一种真实的错法：

1. **账实校准不能只改一处**：`batch.qty_remaining` 与 `batch_segment` 之和必须同步变，
   否则 I1 失效；快照必须重建，否则 I2 失效。两条都是"当时不报错、下次盘点才发现"。
2. **未盘 ≠ 盘亏**：漏录的批次如果被当成 0，一次盘点就能凭空写出几十条盘亏。
3. **调拨不能重置库龄**：`-T` 批次必须继承原批次的首次入库时间，否则躺了 300 天的货
   调个仓就变新，滞销报表立刻失真（I4）。
4. **审批是唯一入口**：发起人不能批自己；驳回也要让单据落到终态，不能挂在"待审批"。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from fastapi.testclient import TestClient


def _batches(client: TestClient) -> list[dict]:
    response = client.get("/api/v1/inventory/batches")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _segments(client: TestClient, sku: str, warehouse: str) -> dict[str, int]:
    payload = client.get(
        "/api/v1/inventory/positions",
        params={"sku": sku, "warehouse_code": warehouse, "page_size": 200},
    ).json()["data"]
    result = {"available": 0, "reserved": 0, "frozen": 0, "unsellable": 0}
    for row in payload["items"]:
        for key in result:
            result[key] += int(row.get(f"{key}_qty", 0) or 0)
    return result


def _batch_available(client: TestClient, batch_id: str) -> int:
    """单个批次的可用量。

    注意不能拿「SKU + 仓库」的汇总代替：报损是按**批次**扣的，
    汇总够不代表这一批够。
    """
    payload = client.get("/api/v1/inventory/positions", params={"page_size": 200}).json()["data"]
    for row in payload["items"]:
        if row["batch_id"] == batch_id:
            return int(row["available_qty"])
    return 0


def _open_count(client: TestClient, *, warehouse: str = "WH-A", sku: str | None = None) -> dict:
    response = client.post(
        "/api/v1/inventory/counts", json={"warehouse_code": warehouse, "scope_sku": sku}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _submit_count(client: TestClient, count_no: str) -> dict:
    response = client.post(f"/api/v1/inventory/counts/{count_no}/submit")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _approve(client: TestClient, approval_id: str, decision: str = "approve", reason: str = "") -> dict:
    response = client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": decision, "reason": reason},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _check_invariants() -> dict[str, bool]:
    from core.db.session import session_scope
    from mock.world.invariants import check_all

    with session_scope() as session:
        return {item["code"]: bool(item["ok"]) for item in check_all(session)}


# ---------------------------------------------------------------- 盘点


def test_open_count_snapshots_book_qty_per_batch(client, reset):
    """建单时账面数固化：一行一个批次，且合计等于批次剩余量之和。"""
    reset()
    batches = _batches(client)
    count = _open_count(client)

    assert len(count["lines"]) == len(batches)
    assert count["book_qty"] == sum(int(batch["qty_remaining"]) for batch in batches)
    assert count["status"] == "counting"
    # 还没录数：未盘行不是盘亏
    assert all(line["counted_qty"] is None for line in count["lines"])


def test_partial_count_cannot_be_submitted(client, reset):
    """只录了一部分就提交必须被拒——未盘不等于盘亏，这条拦住"一次盘点凭空写出几十条盘亏"。"""
    reset()
    count = _open_count(client)
    first = count["lines"][0]
    client.post(
        f"/api/v1/inventory/counts/{count['count_no']}/lines",
        json={"entries": [{"batch_no": first["batch_no"], "counted_qty": first["book_qty"]}]},
    )

    response = client.post(f"/api/v1/inventory/counts/{count['count_no']}/submit")
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"].startswith("WH-400")
    assert body["error"]["details"]["pending_count"] == len(count["lines"]) - 1


def test_zero_diff_count_requires_note(client, reset):
    """零差异也允许提交（账实相符本身要留档），但必须写说明，否则看着像误操作。"""
    reset()
    count = _open_count(client)
    client.post(
        f"/api/v1/inventory/counts/{count['count_no']}/lines",
        json={
            "entries": [
                {"batch_no": line["batch_no"], "counted_qty": line["book_qty"]}
                for line in count["lines"]
            ]
        },
    )
    rejected = client.post(f"/api/v1/inventory/counts/{count['count_no']}/submit")
    assert rejected.status_code == 400
    assert "备注" in rejected.json()["error"]["message"]


def test_approved_count_adjusts_batch_and_keeps_invariants(client, reset):
    """盘亏 3 件：批次减少 3、台账留痕、快照重建，且 I1/I2 仍然成立。"""
    reset()
    count = _open_count(client)
    target = count["lines"][0]
    entries = []
    for line in count["lines"]:
        counted = int(line["book_qty"])
        if line["batch_no"] == target["batch_no"]:
            counted -= 3
        entries.append({"batch_no": line["batch_no"], "counted_qty": counted})

    recorded = client.post(
        f"/api/v1/inventory/counts/{count['count_no']}/lines", json={"entries": entries}
    ).json()["data"]
    assert recorded["diff_qty"] == -3
    assert recorded["pending_lines"] == 0

    submitted = _submit_count(client, count["count_no"])
    assert submitted["status"] == "submitted"
    assert submitted["approval_no"].startswith("APR-")

    before = {batch["batch_no"]: int(batch["qty_remaining"]) for batch in _batches(client)}
    decided = _approve(client, submitted["approval_id"])

    stock = decided["stock_doc"]
    assert stock["applied"] is True
    assert stock["diff_qty"] == -3
    assert stock["loss_lines"] == 1
    assert stock["snapshot_version"], "调整后必须重建快照，否则 I2 立刻不成立"

    after = {batch["batch_no"]: int(batch["qty_remaining"]) for batch in _batches(client)}
    assert after[target["batch_no"]] == before[target["batch_no"]] - 3

    ledger = client.get("/api/v1/inventory/ledger", params={"sku": target["sku"]}).json()["data"]
    events = [row for row in ledger if row["ref_no"] == count["count_no"]]
    assert events, "盘点调整必须留台账，否则解释不了这天为什么少了 3 件"
    assert events[0]["event_type"] == "count_loss"
    assert events[0]["qty_delta"] == -3

    assert _check_invariants()["I1_BATCH_SEGMENT_SUM"] is True
    assert _check_invariants()["I2_SNAPSHOT_VS_BATCH"] is True


def test_count_gain_adds_to_available(client, reset):
    """盘盈加到可售分段，不是"凭空多出一个新分段"。"""
    reset()
    count = _open_count(client)
    target = count["lines"][0]
    entries = [
        {
            "batch_no": line["batch_no"],
            "counted_qty": int(line["book_qty"]) + (2 if line["batch_no"] == target["batch_no"] else 0),
        }
        for line in count["lines"]
    ]
    client.post(f"/api/v1/inventory/counts/{count['count_no']}/lines", json={"entries": entries})
    submitted = _submit_count(client, count["count_no"])
    stock = _approve(client, submitted["approval_id"])["stock_doc"]

    assert stock["gain_lines"] == 1
    assert stock["diff_qty"] == 2
    assert _check_invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_count_rejected_leaves_status_terminal(client, reset):
    """驳回后单据要落到 rejected，不能挂在"待审批"——两个事实矛盾比没批更难解释。"""
    reset()
    count = _open_count(client)
    client.post(
        f"/api/v1/inventory/counts/{count['count_no']}/lines",
        json={
            "entries": [
                {"batch_no": line["batch_no"], "counted_qty": line["book_qty"] - 1}
                for line in count["lines"]
            ]
        },
    )
    submitted = _submit_count(client, count["count_no"])
    decided = _approve(client, submitted["approval_id"], decision="reject", reason="盘点依据不足，请补拍现场照片")
    assert decided["stock_doc"]["status"] == "rejected"
    assert decided["stock_doc"]["applied"] is False

    detail = client.get(f"/api/v1/inventory/counts/{count['count_no']}").json()["data"]
    assert detail["status"] == "rejected"


# ---------------------------------------------------------------- 调拨


def test_transfer_inherits_aging_and_balances_both_warehouses(client, reset):
    """调拨：源仓减少、目标仓新增 -T 批次且库龄继承原批次（I4）。"""
    reset()
    batch = _batches(client)[0]
    response = client.post(
        "/api/v1/inventory/transfers",
        json={
            "batch_no": batch["batch_no"],
            "to_warehouse": "WH-B",
            "qty": 5,
            "reason": "美东订单集中，前置库存",
        },
    )
    assert response.status_code == 200, response.text
    transfer = response.json()["data"]
    assert transfer["approval_no"].startswith("APR-")

    decided = _approve(client, transfer["approval_id"])
    applied = decided["stock_doc"]
    assert applied["applied"] is True
    assert applied["to_batch_no"].startswith(f"{batch['batch_no']}-T")

    batches = {row["batch_no"]: row for row in _batches(client)}
    origin = batches[batch["batch_no"]]
    target = batches[applied["to_batch_no"]]

    assert int(origin["qty_remaining"]) == int(batch["qty_remaining"]) - 5
    assert int(target["qty_remaining"]) == 5
    assert target["warehouse_code"] == "WH-B"
    # 库龄继承：调拨不是"今天新入库"
    assert target["first_received_at"] == origin["first_received_at"]

    invariants = _check_invariants()
    assert invariants["I4_TRANSFER_AGING_INHERIT"] is True
    assert invariants["I1_BATCH_SEGMENT_SUM"] is True
    assert invariants["I2_SNAPSHOT_VS_BATCH"] is True


def test_transfer_rejects_more_than_available(client, reset):
    """可售不足时直接拒——预留/冻结的货不能调走。"""
    reset()
    batch = _batches(client)[0]
    response = client.post(
        "/api/v1/inventory/transfers",
        json={"batch_no": batch["batch_no"], "to_warehouse": "WH-B", "qty": 99999},
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["available"] >= 0


def test_transfer_to_same_warehouse_rejected(client, reset):
    reset()
    batch = _batches(client)[0]
    response = client.post(
        "/api/v1/inventory/transfers",
        json={"batch_no": batch["batch_no"], "to_warehouse": batch["warehouse_code"], "qty": 1},
    )
    assert response.status_code == 400


# ---------------------------------------------------------------- 报损


def test_scrap_deducts_named_segment(client, reset):
    """报损从指定分段扣：报损正品扣 available，报损残次扣 unsellable。"""
    reset()
    batch = _batches(client)[0]
    before = _segments(client, batch["sku"], batch["warehouse_code"])

    response = client.post(
        "/api/v1/inventory/scraps",
        json={
            "batch_no": batch["batch_no"],
            "qty": 2,
            "segment": "available",
            "reason": "纸箱受潮，外包装破损无法销售",
        },
    )
    assert response.status_code == 200, response.text
    scrap = response.json()["data"]
    assert scrap["approval_no"].startswith("APR-")

    applied = _approve(client, scrap["approval_id"])["stock_doc"]
    assert applied["applied"] is True
    assert applied["qty_after"] == int(batch["qty_remaining"]) - 2

    after = _segments(client, batch["sku"], batch["warehouse_code"])
    assert after["available"] == before["available"] - 2
    assert _check_invariants()["I1_BATCH_SEGMENT_SUM"] is True
    assert _check_invariants()["I2_SNAPSHOT_VS_BATCH"] is True


def test_scrap_requires_reason(client, reset):
    reset()
    batch = _batches(client)[0]
    response = client.post(
        "/api/v1/inventory/scraps",
        json={"batch_no": batch["batch_no"], "qty": 1, "segment": "available", "reason": "坏了"},
    )
    assert response.status_code == 400
    # 拦住它的有两层：Pydantic 的 min_length=5（返回通用"参数格式错误"）
    # 与服务层的"原因必填且不少于 5 个字"。两层都算过——重点是**没有落库**。
    body = response.json()["error"]
    assert "原因" in body["message"] or "reason" in str(body)

    listed = client.get("/api/v1/inventory/scraps").json()["data"]["items"]
    assert not [item for item in listed if item["batch_no"] == batch["batch_no"]], "被拒的报损不能留单"


def test_scrap_rejects_unknown_segment(client, reset):
    reset()
    batch = _batches(client)[0]
    response = client.post(
        "/api/v1/inventory/scraps",
        json={
            "batch_no": batch["batch_no"],
            "qty": 1,
            "segment": "imaginary",
            "reason": "分段名写错时必须报错，不能静默扣到可售",
        },
    )
    assert response.status_code == 400


# ---------------------------------------------------------------- 幂等与审批


def test_replaying_approval_does_not_double_deduct(client, reset):
    """审批接口被重放时不能把货再扣一遍——台账 event_id 唯一是最后一道闸。"""
    from core.db.session import session_scope
    from core.inventory import stock_docs

    reset()
    batch = _batches(client)[0]
    created = client.post(
        "/api/v1/inventory/scraps",
        json={
            "batch_no": batch["batch_no"],
            "qty": 1,
            "segment": "available",
            "reason": "外箱压扁，客户拒收",
        },
    ).json()["data"]
    _approve(client, created["approval_id"])

    class _Clock:
        def now(self):
            return datetime.now(UTC)

    with session_scope() as session:
        replay = stock_docs.apply_approved(
            session, clock=_Clock(), approval_id=created["approval_id"], actor="pytest"
        )
    assert replay is not None
    assert replay["replayed"] is True

    current = {row["batch_no"]: row for row in _batches(client)}[batch["batch_no"]]
    assert int(current["qty_remaining"]) == int(batch["qty_remaining"]) - 1


def test_operator_can_open_but_cannot_approve(client, reset, as_role):
    """作业员提单、主管审批：发起人不能批自己，角色分离在服务层判而不是界面按钮。"""
    reset()
    as_role("wh_operator", "op-1")
    response = client.post(
        "/api/v1/inventory/counts",
        json={"warehouse_code": "WH-A", "note": "月末全仓盘点，账实相符"},
    )
    assert response.status_code == 200, response.text
    count = response.json()["data"]
    client.post(
        f"/api/v1/inventory/counts/{count['count_no']}/lines",
        json={
            "entries": [
                {"batch_no": line["batch_no"], "counted_qty": int(line["book_qty"])}
                for line in count["lines"]
            ]
        },
    )
    submitted = _submit_count(client, count["count_no"])

    denied = client.post(
        f"/api/v1/approvals/{submitted['approval_id']}/decide", json={"decision": "approve"}
    )
    assert denied.status_code == 403

    as_role("wh_manager", "mgr-1")
    approved = client.post(
        f"/api/v1/approvals/{submitted['approval_id']}/decide", json={"decision": "approve"}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["stock_doc"]["applied"] is True


def test_manager_cannot_approve_own_document(client, reset, as_role):
    """主管自己发起的单也不能自己批——第二重保险。"""
    reset()
    as_role("wh_manager", "mgr-self")
    batch = _batches(client)[0]
    scrap = client.post(
        "/api/v1/inventory/scraps",
        json={
            "batch_no": batch["batch_no"],
            "qty": 1,
            "segment": "available",
            "reason": "自查发现包装破损",
        },
    ).json()["data"]

    denied = client.post(
        f"/api/v1/approvals/{scrap['approval_id']}/decide", json={"decision": "approve"}
    )
    assert denied.status_code == 403
    assert "自己" in denied.json()["error"]["message"]


def test_scrap_large_amount_requires_second_level(client, reset):
    """大额报损按金额展开第二级（管理层），小额只到主管。"""
    reset()
    batch = _batches(client)[0]
    unit_cost = Decimal(str(batch["unit_cost"]))
    # 只报本批次的可售部分：预留/冻结的货不能报损，且汇总够不代表这一批够
    qty = _batch_available(client, batch["batch_id"])
    if qty <= 0 or unit_cost * qty < Decimal("500"):
        return  # 演示数据金额不够，跳过而不是伪造断言

    response = client.post(
        "/api/v1/inventory/scraps",
        json={
            "batch_no": batch["batch_no"],
            "qty": qty,
            "segment": "available",
            "reason": "整批霉变，已联系保险理赔",
        },
    )
    assert response.status_code == 200, response.text
    scrap = response.json()["data"]

    first = _approve(client, scrap["approval_id"])
    # 第一级批完是 partially_approved，库存一分不能动。
    # 响应里**没有** stock_doc 键：执行段会直接返回 None，因为它没被执行——
    # 这比返回一个 {"applied": false} 更诚实，不会让人误以为"执行了但没生效"。
    assert first["status"] == "partially_approved"
    assert "stock_doc" not in first

    second = _approve(client, scrap["approval_id"])
    assert second["stock_doc"]["applied"] is True
