"""业务硬规则与角色矩阵。规则命中一律 422，不用提示词兜。"""

from __future__ import annotations

from core.db.models import BatchSegment
from core.errors import forbidden, rule_violation

ROLE_CAPABILITIES: dict[str, set[str]] = {
    # 查看者只读：运行 Agent 会写入审计、动作草稿与审批单，属于写边界
    "viewer": {"read"},
    # 运营可修订结论措辞/备注；审批人可改动作与证据；告警确认对三线开放
    "operator": {"read", "run_agent", "draft", "mock", "revise_output", "ack_alert"},
    "approver": {"read", "run_agent", "draft", "decide", "execute", "audit", "revise_output", "ack_alert"},
    "admin": {"read", "run_agent", "draft", "decide", "execute", "audit", "mock", "revise_output", "ack_alert"},
}

ACTION_TYPE_ROLES = {
    "purchase_request": {"operator", "approver", "admin"},
    "transfer_request": {"operator", "approver", "admin"},
    "disposition": {"operator", "approver", "admin"},
    "count_task": {"operator", "approver", "admin"},
    "review_ticket": {"operator", "approver", "admin"},
    "write_back_sellable": {"approver", "admin"},
}


def require_capability(role: str, capability: str) -> None:
    if capability not in ROLE_CAPABILITIES.get(role, set()):
        raise forbidden(f"角色 {role} 无 {capability} 权限", role=role, capability=capability)


def assert_unsellable_not_in_promotion(session, batch_ids: list[str]) -> None:
    """不可售库存禁入促销池：接口层直接拒绝（C5 的判定点）。"""
    rows = session.query(BatchSegment).filter(BatchSegment.batch_id.in_(batch_ids or [])).all()
    bad = [row.batch_id for row in rows if row.sellable_status == "unsellable"]
    if bad:
        raise rule_violation(
            "不可售库存不得进入促销候选池",
            batch_ids=sorted(set(bad)),
            rule="AGING-UNSELLABLE-PROMO",
        )


def assert_qc_passed(qc_status: str) -> None:
    if qc_status != "passed":
        raise rule_violation(
            "未通过质检的退货不得回写可售",
            qc_status=qc_status,
            rule="RETURN-QC-REQUIRED",
        )


def assert_positive_qty(qty: int) -> None:
    if qty is None or int(qty) <= 0:
        raise rule_violation("数量必须大于 0", qty=qty, rule="QTY-POSITIVE")


ALL_RULES = [
    {"code": "AGING-UNSELLABLE-PROMO", "desc": "不可售批次禁止进入促销/折扣候选池", "http": 422},
    {"code": "RETURN-QC-REQUIRED", "desc": "qc_status != passed 时不得增加可售", "http": 422},
    {"code": "AGING-NO-RESET", "desc": "调拨/退货不得重置 first_received_at", "http": 500},
    {"code": "APPROVAL-REQUIRED", "desc": "未审批动作禁止执行", "http": 409},
    {"code": "MOQ", "desc": "低于供应商 MOQ 的方案标记不可行并给冲突项", "http": 422},
]
