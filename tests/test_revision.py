"""人工修订（HITL Edit）的契约测试。

这里测的不是「能不能改」，而是「改得对不对」：
- 没理由不许改、并发不许覆盖、改完还得符合七段式；
- 人工加证据必须带依据，否则和模型推断混在一起无法审计；
- 已执行的动作不许改，只能追加补偿动作。
"""

from __future__ import annotations

import pytest

from tests.conftest import ADMIN

RISK_INPUT = {"sku": "SKU-A", "warehouse_code": "WH-A"}
INPUTS = {
    "inventory_risk": RISK_INPUT,
    "discrepancy": {"sku": "SKU-A", "warehouse_code": "WH-A", "case_id": "DC-SKU-A"},
    "aging_disposition": {"sku": "SKU-A", "warehouse_code": "WH-A"},
    "returns_grading": {"rma_no": "RMA-2026-0088"},
}


def _run(client, agent: str = "inventory_risk") -> str:
    response = client.post(
        f"/api/v1/agents/{agent}/run",
        json={"input": INPUTS[agent], "trigger": "pytest", "options": {"horizon_days": 60}},
    )
    assert response.status_code == 200, response.text
    return response.json()["meta"]["run_id"]


def _current(client, run_id: str) -> int:
    return client.get(f"/api/v1/runs/{run_id}/revisions").json()["data"]["current_revision"]


def test_revision_requires_reason(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={"reason": "改一下", "expected_revision": 0, "ops": [{"op": "annotate", "value": {"text": "x"}}]},
    )
    assert response.status_code == 400
    assert "理由" in response.json()["error"]["message"]


def test_revision_rejects_unknown_op(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "测试未知修订操作应被拒绝",
            "expected_revision": 0,
            "ops": [{"op": "set_everything", "value": {}}],
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "WH-422-REVISION_INVALID"


def test_revision_applies_and_bumps_version(client, reset):
    reset()
    run_id = _run(client)
    before = client.get(f"/api/v1/runs/{run_id}").json()["data"]

    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "与采购复核后补充确认事项",
            "expected_revision": 0,
            "ops": [
                {"op": "append_conclusion", "value": {"text": "【人工补充】已与采购确认可提前 3 天发货。"}},
                {"op": "add_human_confirm", "value": {"text": "确认 800 件采购价是否仍为 26 USD"}},
                {"op": "annotate", "value": {"text": "业务侧已核对数值"}},
            ],
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision_no"] == 1
    assert "已与采购确认" in data["output"]["conclusion"]

    after = client.get(f"/api/v1/runs/{run_id}").json()["data"]
    assert after["revision_no"] == 1
    assert after["revised_by"] == "pytest"
    assert len(after["human_confirm"]) == len(before["human_confirm"]) + 1
    assert after["extra"]["manual_notes"][0]["text"] == "业务侧已核对数值"


def test_revision_optimistic_lock(client, reset):
    """两个人同时改，后提交的必须失败——静默覆盖等于篡改。"""
    reset()
    run_id = _run(client)
    payload = {
        "reason": "第一次修订用于占用版本号",
        "expected_revision": 0,
        "ops": [{"op": "annotate", "value": {"text": "A"}}],
    }
    assert client.post(f"/api/v1/runs/{run_id}/revisions", json=payload).status_code == 200

    stale = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "拿着旧版本号的第二个提交",
            "expected_revision": 0,
            "ops": [{"op": "annotate", "value": {"text": "B"}}],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "WH-409-VERSION_CONFLICT"
    assert stale.json()["error"]["details"]["actual"] == 1


def test_manual_evidence_requires_basis(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "补充一条人工证据但没有写依据",
            "expected_revision": 0,
            "ops": [{"op": "add_evidence", "value": {"claim": "供应商说能提前", "value": 3}}],
        },
    )
    assert response.status_code == 422
    assert "依据" in response.json()["error"]["message"]


def test_manual_evidence_with_basis_is_accepted(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "补充供应商邮件确认的发货信息",
            "expected_revision": 0,
            "ops": [
                {
                    "op": "add_evidence",
                    "value": {
                        "claim": "供应商确认可提前 3 天发货",
                        "source_table": "manual_entry",
                        "source_pk": "supplier:T-01",
                        "basis": "2026-10-29 供应商邮件",
                    },
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    evidence = response.json()["data"]["output"]["evidence"]
    manual = [item for item in evidence if item.get("manual")]
    assert manual and manual[0]["basis"].startswith("2026-10-29")


def test_revision_must_still_pass_output_contract(client, reset):
    """人工改出来的文本也要过完成态措辞检查，否则等于开了后门。"""
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "人工写入完成态措辞应被拦截",
            "expected_revision": 0,
            "ops": [{"op": "append_conclusion", "value": {"text": "已下单 800 件。"}}],
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "WH-422-REVISION_INVALID"


def test_remove_action_requires_note(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "删除动作但没有说明原因",
            "expected_revision": 0,
            "ops": [{"op": "remove_action", "value": {"index": 0}}],
        },
    )
    assert response.status_code == 422


def test_add_action_creates_pending_approval(client, reset):
    """人工新增的动作不能凭空执行，必须回到审批闸门。"""
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "人工补充一条分批提货的处置动作",
            "expected_revision": 0,
            "ops": [
                {
                    "op": "add_action",
                    "value": {"action": "联系供应商确认可否分批提货", "qty": 400, "action_type": "manual_adjust"},
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    affected = response.json()["data"]["revision"]["affected_actions"]
    assert affected and affected[0]["source"] == "manual"
    approval_no = affected[0]["approval_no"]

    approvals = client.get("/api/v1/approvals?status=pending").json()["data"]
    items = approvals["items"] if isinstance(approvals, dict) else approvals
    assert any(item["approval_no"] == approval_no for item in items)


def test_revision_diff_and_reject(client, reset):
    reset()
    run_id = _run(client)
    client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": "先写一版用于验证 diff 与驳回",
            "expected_revision": 0,
            "ops": [{"op": "append_conclusion", "value": {"text": "【人工】临时补充"}}],
        },
    )
    diff = client.get(f"/api/v1/runs/{run_id}/diff?from_no=0").json()["data"]
    assert diff["changed"] is True
    assert "conclusion" in [item["field"] for item in diff["changes"]]

    rejected = client.post(
        f"/api/v1/runs/{run_id}/revisions/1/reject",
        json={"reason": "结论口径不对，驳回重写"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["data"]["reverted"] is True

    after = client.get(f"/api/v1/runs/{run_id}").json()["data"]
    assert "【人工】临时补充" not in (after.get("conclusion") or "")


def test_viewer_cannot_revise(client, reset):
    reset()
    run_id = _run(client)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={"reason": "只读角色尝试修订应当被拒绝", "expected_revision": 0, "ops": [{"op": "annotate", "value": {"text": "x"}}]},
        headers={**ADMIN, "X-Role": "viewer"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["details"]["capability"] == "revise_output"


@pytest.mark.parametrize("agent", ["discrepancy", "aging_disposition", "returns_grading"])
def test_revision_works_for_every_agent(client, reset, agent):
    reset()
    run_id = _run(client, agent)
    response = client.post(
        f"/api/v1/runs/{run_id}/revisions",
        json={
            "reason": f"{agent} 的结论需要人工补充说明",
            "expected_revision": 0,
            "ops": [{"op": "annotate", "value": {"text": "人工复核通过"}}],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["revision_no"] == 1
