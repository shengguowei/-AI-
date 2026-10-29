"""闸门测试：写操作必须过审批、过期必须重算、角色必须对、驳回必须给理由。"""

from __future__ import annotations

from datetime import datetime


def _draft(client, action_type="purchase_request", payload=None):
    response = client.post(
        "/api/v1/actions",
        json={
            "action_type": action_type,
            "agent": "pytest",
            "payload": payload
            or {"sku": "SKU-A", "qty": 200, "warehouse_code": "WH-A", "unit_cost": 26},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_unapproved_action_cannot_execute(client, reset):
    reset()
    action = _draft(client)
    assert action["status"] == "pending"
    response = client.post(
        f"/api/v1/actions/{action['action_id']}/execute",
        headers={"Idempotency-Key": "gate-1"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "WH-409-NOT_APPROVED"


def test_reject_requires_meaningful_reason(client, reset):
    reset()
    action = _draft(client)
    response = client.post(
        f"/api/v1/approvals/{action['approval_id']}/decide",
        json={"decision": "reject", "reason": "不行"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"
    assert "驳回原因" in response.json()["error"]["message"]


def test_approval_expires_in_24h(client, reset):
    reset()
    action = _draft(client)
    detail = client.get(f"/api/v1/approvals/{action['approval_id']}").json()["data"]
    requested = datetime.fromisoformat(detail["requested_at"])
    expires = datetime.fromisoformat(detail["expires_at"])
    assert round((expires - requested).total_seconds() / 3600) == 24


def test_operator_cannot_decide(client, reset):
    reset()
    action = _draft(client)
    response = client.post(
        f"/api/v1/approvals/{action['approval_id']}/decide",
        json={"decision": "approve", "reason": ""},
        headers={"X-Actor-Id": "operator-1", "X-Role": "operator"},
    )
    assert response.status_code == 403


def test_approved_action_executes_once_then_replays_receipt(client, reset):
    reset()
    action = _draft(client)
    client.post(f"/api/v1/approvals/{action['approval_id']}/decide", json={"decision": "approve", "reason": ""})

    first = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": "gate-exec-1"}
    )
    assert first.status_code == 200, first.text
    receipt = first.json()["data"]
    assert receipt["status"] == "succeeded"
    assert receipt["effects"]["po_no"].startswith("PO-")

    again = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": "gate-exec-1"}
    )
    assert again.status_code == 409
    assert again.json()["error"]["details"]["receipt"]["action_no"] == receipt["action_no"]


def test_evidence_is_append_only(client, reset):
    """快照与审计是不可变证据，不允许通过 mock 控制台改。"""
    reset()
    response = client.patch("/api/v1/mock/entities/inventory_snapshot/whatever", json={"row_count": 0})
    assert response.status_code == 400
    assert response.json()["error"]["details"]["rule"] == "IMMUTABLE-EVIDENCE"
