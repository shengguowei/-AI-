"""审核与决策台：待办池、认领、SLA、五分支决策、批量、抽检。

这些用例的共同关注点不是"接口通不通"，而是**几条不该发生的事有没有被拦住**：
两个人同时处理一张单、超时自动放行、驳回不写原因、批量点掉高风险、抽检只走形式。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from core.clock import DbClock
from core.db.models import (
    ActionRequest,
    Approval,
    ApprovalStep,
    FbaClaim,
    InboundOrder,
    ReviewItem,
    Supplier,
)
from core.db.session import get_session
from core.ids import ulid
from core.review import channel


def _now() -> datetime:
    """业务时钟，而不是墙钟。

    演示库的 `mock_clock` 可能停在几天前（回放模式），审核台的 due_at 全部按业务
    时钟算。用例里用 `datetime.now()` 造"已经过期"，在业务时钟看来可能还是未来，
    于是超时逻辑根本不触发——这种失败看起来像功能坏了，其实是测试用错了时间源。
    """
    with get_session() as session:
        return DbClock(session).now()


def _open_items(client, **params) -> list[dict]:
    query = {"scope": "open", "limit": 200}
    query.update(params)
    response = client.get("/api/v1/review/items", params=query)
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def _item_of(client, source_type: str, source_id: str) -> dict:
    """按业务对象 id 取事项。

    不能"取该来源的第一条"：演示基线本身自带待审单，那样写会选到别人，
    用例就变成"碰运气"。这类不确定的失败最难查。
    """
    items = [row for row in _open_items(client, source_type=source_type) if row["source_id"] == source_id]
    assert items, f"没有找到 {source_type}/{source_id} 的待审事项"
    return items[0]


def _make_action_approval(**overrides) -> tuple[str, str]:
    """造一张由"Agent 动作建议"派生的审批单，返回 (approval_id, action_id)。

    只有这类单支持"改后重提"：人工采购单没有可修改的动作 payload，
    对它改后重提等于绕过金额档位，服务层会直接拒。
    """
    now = _now()
    action_id = ulid()
    action_no = f"ACT-TEST-{action_id[:6]}"
    with get_session() as session:
        session.add(
            ActionRequest(
                id=action_id,
                action_no=action_no,
                action_type="review_ticket",
                agent="inventory_risk",
                payload={"sku": "SKU-TEST", "qty": 500, "confidence": 0.82, "rationale": "覆盖 7 天销量"},
                status="pending",
                risk_level="medium",
                requires_approval=True,
                idempotency_key=ulid(),
                snapshot_version="SNP-TEST",
                created_at=now,
            )
        )
        session.flush()
        approval = Approval(
            id=ulid(),
            approval_no=f"APR-TEST-{action_id[-8:]}",
            biz_type="review_ticket",
            biz_id=action_id,
            status="pending",
            requested_by="inventory_risk",
            requested_at=now,
            amount=overrides.get("amount", Decimal("200")),
            currency="USD",
            expires_at=overrides.get("expires_at", now + timedelta(hours=12)),
            snapshot_version="SNP-TEST",
            created_at=now,
        )
        session.add(approval)
        session.commit()
        return approval.id, action_id


def _decide(client, review_id: str, **payload):
    body = {"decision": "approve", "reason_code": "", "note": ""}
    body.update(payload)
    return client.post(f"/api/v1/review/items/{review_id}/decide", json=body)


def _make_approval(**overrides) -> str:
    """造一张最小可用的待审审批单。

    `biz_id` 指向一个不存在的业务对象是刻意的：`ActionService.decide` 在没有
    动作单、也没有采购单时会只推进审批单本身，正好用来隔离测试审批链行为。
    """
    now = _now()
    data = {
        "biz_type": "purchase_request",
        "biz_id": ulid(),
        "amount": Decimal("100"),
        "currency": "USD",
        "expires_at": now + timedelta(hours=12),
    }
    data.update(overrides)
    with get_session() as session:
        approval = Approval(
            id=ulid(),
            approval_no=f"APR-TEST-{ulid()[-8:]}",
            biz_type=data["biz_type"],
            biz_id=data["biz_id"],
            status="pending",
            requested_by="chenhao",
            requested_at=now,
            amount=data["amount"],
            currency=data["currency"],
            expires_at=data["expires_at"],
            snapshot_version="SNP-TEST",
            created_at=now,
        )
        session.add(approval)
        session.commit()
        return approval.id


def _add_step(approval_id: str, level: int, role: str, label: str) -> None:
    now = _now()
    with get_session() as session:
        session.add(
            ApprovalStep(
                id=ulid(),
                approval_id=approval_id,
                level=level,
                role=role,
                label=label,
                status="pending",
                created_at=now,
            )
        )
        session.commit()


# ---------------------------------------------------------------------------
# 待办池
# ---------------------------------------------------------------------------


def test_pool_collects_open_approvals(client, reset):
    reset("all")
    response = client.get("/api/v1/review/items", params={"scope": "open", "limit": 200})
    assert response.status_code == 200
    items = response.json()["data"]["items"]
    assert items, "演示基线里至少有一张待审的事项"
    sources = {row["source_type"] for row in items}
    # 三类来源都要能入池：只汇审批单，索赔与差异就还得回各自页面翻。
    assert "approval" in sources
    # 每一条都必须有到期时间，否则列表排不出"谁最急"
    assert all(row["due_at"] for row in items)


def test_pool_is_idempotent(client, reset):
    reset("all")
    first = len(_open_items(client))
    second = len(_open_items(client))
    # 读两次不能翻倍：唯一键挡住重复入池，否则刷新几次列表就自己长出一堆重复单。
    assert first == second


def test_pool_ignores_decided_business_objects(client, reset):
    """审批单批完之后不该继续挂在待办池里。"""
    reset("all")
    approval_id = _make_approval()
    assert any(row["source_id"] == approval_id for row in _open_items(client, source_type="approval"))
    with get_session() as session:
        row = session.get(Approval, approval_id)
        row.status = "approved"
        session.commit()
    assert not any(row["source_id"] == approval_id for row in _open_items(client, source_type="approval"))


# ---------------------------------------------------------------------------
# 认领
# ---------------------------------------------------------------------------


def test_claim_is_exclusive_and_leases(client, reset, as_role):
    reset("all")
    approval_id = _make_approval()
    item = _item_of(client, "approval", approval_id)

    as_role("pur_manager", "linna")
    assert client.post(f"/api/v1/review/items/{item['review_id']}/claim").status_code == 200

    # 第二个人拿不走：同一时刻只允许一个人处理，否则两人会各做一遍。
    as_role("pur_head", "zhengkai")
    conflict = client.post(f"/api/v1/review/items/{item['review_id']}/claim")
    assert conflict.status_code == 409

    # 租约到期后自动释放，单子回到待认领——没人会记得手动释放。
    with get_session() as session:
        row = session.get(ReviewItem, item["review_id"])
        row.claim_expires_at = _now() - timedelta(minutes=1)
        session.commit()
    released = [row for row in _open_items(client) if row["review_id"] == item["review_id"]][0]
    assert released["status"] == "pending", released
    assert released["assignee"] is None


def test_claimed_by_other_cannot_decide(client, reset, as_role):
    reset("all")
    approval_id = _make_approval()
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")
    client.post(f"/api/v1/review/items/{item['review_id']}/claim")

    as_role("pur_head", "zhengkai")
    blocked = _decide(client, item["review_id"], decision="approve")
    assert blocked.status_code == 403


# ---------------------------------------------------------------------------
# 决策：真的推动业务
# ---------------------------------------------------------------------------


def test_approve_actually_approves_the_business_object(client, reset, as_role):
    reset("all")
    approval_id = _make_approval()
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")
    result = _decide(client, item["review_id"], decision="approve", note="金额与需求都对得上")
    assert result.status_code == 200, result.text
    assert result.json()["data"]["approval_status"] == "approved"

    detail = client.get(f"/api/v1/approvals/{approval_id}").json()["data"]
    assert detail["status"] == "approved"
    assert detail["decided_by"] == "linna"


def test_multi_level_approval_keeps_item_open(client, reset, as_role):
    """三级采购单批完一级只是"前进一级"，审核台不能把它标成处理完。"""
    reset("all")
    approval_id = _make_approval(amount=Decimal("6000"))
    _add_step(approval_id, 1, "pur_manager", "采购主管")
    _add_step(approval_id, 2, "pur_head", "采购负责人")
    item = _item_of(client, "approval", approval_id)

    as_role("pur_manager", "linna")
    result = _decide(client, item["review_id"], decision="approve")
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["approval_status"] == "partially_approved"
    assert data["review"]["status"] == "pending"
    assert data["review"]["assign_role"] == "pur_head"


def test_reject_requires_reason_code(client, reset, as_role):
    reset("all")
    approval_id = _make_approval()
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")

    missing = _decide(client, item["review_id"], decision="reject", note="不通过")
    assert missing.status_code == 400
    # 只选原因不写说明同样不行：发起人要知道"该怎么改"，不是"你被否了"。
    empty_note = _decide(client, item["review_id"], decision="reject", reason_code="amount_over", note="不行")
    assert empty_note.status_code == 400


def test_modify_resubmits_and_never_bypasses_approval(client, reset, as_role):
    """改后重提必须重新走审批，不能"改一下就算通过"。"""
    reset("all")
    approval_id, _ = _make_action_approval()
    item = _item_of(client, "approval", approval_id)
    as_role("wh_manager", "liuyang")
    result = _decide(
        client,
        item["review_id"],
        decision="modify",
        note="数量砍到 200 再提",
        changes={"qty": 200},
    )
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    # 原单必须是驳回，不是通过
    assert data["approval_status"] == "rejected"
    # 新单必须落成一条待审批的动作，而不是直接生效
    assert data["resubmitted"]["action_no"]
    assert data["resubmitted"]["approval_no"]


def test_modify_on_human_purchase_order_is_rejected(client, reset, as_role):
    """人工采购单没有动作单可改，必须走"驳回后改单重提"，不能就地改。

    采购单在用例里自建而不是从演示基线里挑：基线一旦哪天没有 pending_approval
    的采购单，这条用例就会变成 skipped，而"跳过"在 CI 里和"通过"长得一样，
    恰好把这一条纪律漏掉。
    """
    reset("all")
    now = _now()
    with get_session() as session:
        supplier = session.query(Supplier).first()
        assert supplier is not None, "演示基线里没有供应商"
        order = InboundOrder(
            id=ulid(),
            po_no=f"PO-TEST-{ulid()[-8:]}",
            supplier_id=supplier.id,
            warehouse_code="US-WEST",
            status="pending_approval",
            currency="USD",
            created_at=now,
            updated_at=now,
        )
        session.add(order)
        session.commit()
        order_id = order.id
    approval_id = _make_approval(biz_id=order_id, amount=Decimal("8000"))
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")
    blocked = _decide(client, item["review_id"], decision="modify", note="改数量", changes={"qty": 1})
    # 规则不满足走 422（WH-422-RULE_VIOLATION），不是参数错 400。
    assert blocked.status_code == 422, blocked.text
    assert "改后重提" in blocked.json()["error"]["message"]


# ---------------------------------------------------------------------------
# 超时：可以升级，绝不自动通过
# ---------------------------------------------------------------------------


def test_auto_approve_is_forbidden_by_rule(client, reset):
    reset("all")
    rules = client.get("/api/v1/review/rules").json()["data"]["items"]
    assert rules
    # 接口层就不提供这个选项（Literal 拦截），服务层再兜一道（见下一条用例）。
    bad = client.put(f"/api/v1/review/rules/{rules[0]['rule_id']}", json={"timeout_action": "auto_approve"})
    assert bad.status_code == 400, bad.text


def test_check_timeout_action_refuses_auto_approve():
    with pytest.raises(Exception) as exc:
        channel.check_timeout_action("auto_approve")
    assert "自动通过" in str(exc.value)


def test_sla_timeout_escalates_instead_of_approving(client, reset):
    reset("all")
    # 造一张已经过期的审批单：进池时到期时间就在过去，扫一遍就该升级。
    approval_id = _make_approval(expires_at=_now() - timedelta(hours=1))
    items = [row for row in _open_items(client, source_type="approval") if row["source_id"] == approval_id]
    assert items
    item = items[0]
    assert item["status"] == "escalated", item
    # 升级到上级角色，而不是替人签字
    assert item["assign_role"] != item["viewer"]["role"]
    detail = client.get(f"/api/v1/review/items/{item['review_id']}").json()["data"]
    assert detail["source"]["status"] == "pending", "超时不能改变审批单自身的状态"


def test_timeout_action_runs_once(client, reset):
    reset("all")
    approval_id = _make_approval(expires_at=_now() - timedelta(hours=1))
    item = [row for row in _open_items(client) if row["source_id"] == approval_id][0]
    level_after_first = item["escalate_level"]
    # 再刷一次列表：不能又升一级（sla_action_at 挡住），否则刷新五次升到顶。
    again = [row for row in _open_items(client) if row["review_id"] == item["review_id"]][0]
    assert again["escalate_level"] == level_after_first


# ---------------------------------------------------------------------------
# 索赔：没有证据不能提交
# ---------------------------------------------------------------------------


def test_claim_submit_requires_evidence(client, reset, as_role):
    reset("all")
    with get_session() as session:
        claim = session.query(FbaClaim).filter(FbaClaim.status == "open").first()
        if claim is None:
            pytest.skip("演示基线里没有待提交的索赔工单")
        claim.evidence = None
        session.commit()
        claim_id = claim.id
    item = [row for row in _open_items(client, source_type="fba_claim") if row["source_id"] == claim_id][0]
    as_role("log_coordinator", "wujun")
    blocked = _decide(client, item["review_id"], decision="approve", note="先提交")
    # 规则不满足是 422（业务可解释的拒绝），不是 400（参数写错）
    assert blocked.status_code == 422, blocked.text
    assert "证据" in blocked.json()["error"]["message"]

    ok = _decide(
        client, item["review_id"], decision="approve", note="证据已齐", evidence=["装箱单 PL-001", "签收单 POD"]
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["claim_status"] == "submitted"


def test_claim_cannot_be_rejected_internally(client, reset):
    """内部驳回一张索赔单，等于这笔钱静默消失。只允许补充材料或升级。"""
    reset("all")
    items = _open_items(client, source_type="fba_claim")
    if not items:
        pytest.skip("演示基线里没有待处理索赔")
    detail = client.get(f"/api/v1/review/items/{items[0]['review_id']}").json()["data"]
    assert "reject" not in detail["allowed_decisions"]


# ---------------------------------------------------------------------------
# 批量与抽检
# ---------------------------------------------------------------------------


def test_batch_only_low_risk(client, reset, as_role):
    reset("all")
    low = _make_approval(amount=Decimal("50"))
    high = _make_approval(amount=Decimal("9000"))
    items = {row["source_id"]: row for row in _open_items(client, source_type="approval")}
    assert low in items and high in items

    as_role("pur_manager", "linna")
    response = client.post(
        "/api/v1/review/items/batch-approve",
        json={"ids": [items[low]["review_id"], items[high]["review_id"]], "note": "批量"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["ok"] == 1 and data["failed"] == 1
    failed = [row for row in data["results"] if not row["ok"]][0]
    assert "批量" in failed["message"]


def test_sample_fail_reopens_item(client, reset, as_role):
    reset("all")
    approval_id = _make_approval(amount=Decimal("50"))
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")
    assert _decide(client, item["review_id"], decision="approve").status_code == 200

    # 抽检权在主管手里：admin 在 dev 模式下等价于主管。
    as_role("admin", "pytest")
    bad = client.post(f"/api/v1/review/items/{item['review_id']}/sample", json={"verdict": "fail", "note": "短"})
    assert bad.status_code == 400, "抽检不合格必须写清问题"

    ok = client.post(
        f"/api/v1/review/items/{item['review_id']}/sample",
        json={"verdict": "fail", "note": "金额明显超授权，未核报价单"},
    )
    assert ok.status_code == 200, ok.text
    data = ok.json()["data"]
    assert data["status"] == "pending"
    assert data["rework_count"] == 1
    assert data["sample_status"] == "failed"


def test_sample_requires_supervise_permission(client, reset, as_role):
    reset("all")
    approval_id = _make_approval(amount=Decimal("50"))
    item = _item_of(client, "approval", approval_id)
    as_role("pur_manager", "linna")
    # 审核人不能抽检自己批过的单：那等于没有复核。
    banned = client.post(f"/api/v1/review/items/{item['review_id']}/sample", json={"verdict": "pass"})
    assert banned.status_code == 403


# ---------------------------------------------------------------------------
# 权限与指标
# ---------------------------------------------------------------------------


def test_read_only_role_can_look_but_not_decide(client, reset, as_role):
    reset("all")
    approval_id = _make_approval()
    item = _item_of(client, "approval", approval_id)
    as_role("cs_agent", "sunli")
    assert client.get("/api/v1/review/items", params={"scope": "open"}).status_code == 200
    assert _decide(client, item["review_id"], decision="approve").status_code == 403


def test_overview_reports_adoption_and_backlog(client, reset):
    reset("all")
    data = client.get("/api/v1/review/overview").json()["data"]
    assert data["open_total"] >= 1
    # 采纳率是"人对着建议表态"的结果，演示基线回填了已终态审批单，必须有值。
    assert data["adoption_rate"] is not None
    assert 0 <= data["adoption_rate"] <= 1
    # 没有抽检时不能返回 0 假装"合格率 0%"，那会被读成"全都不合格"。
    assert data["sample_pass_rate"] is None
    # 平均处理时长必须为正：决定时间早于入池时间的样本是脏时间线，不能计入。
    assert data["avg_minutes"] is None or data["avg_minutes"] > 0, data["avg_minutes"]


def test_reason_codes_are_structured(client, reset):
    reset("all")
    data = client.get("/api/v1/review/reasons", params={"source_type": "approval"}).json()["data"]
    codes = {row["code"] for row in data["items"]}
    assert {"amount_over", "evidence_missing"} <= codes
    # 每个原因都要带"该怎么改"的提示，否则选完仍然不知道下一步做什么。
    assert all(row["hint"] for row in data["items"])
