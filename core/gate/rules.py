"""业务硬规则与角色矩阵。规则命中一律 422，不用提示词兜。"""

from __future__ import annotations

from core.db.models import BatchSegment
from core.errors import forbidden, rule_violation

ROLE_CAPABILITIES: dict[str, set[str]] = {
    # —— 旧四角色：保留给 dev / 静态令牌模式，语义不变 ——
    # 查看者只读：运行 Agent 会写入审计、动作草稿与审批单，属于写边界
    "viewer": {"read"},
    # 运营可修订结论措辞/备注；审批人可改动作与证据；告警确认对三线开放
    "operator": {"read", "run_agent", "draft", "mock", "revise_output", "ack_alert"},
    "approver": {"read", "run_agent", "draft", "decide", "execute", "audit", "revise_output", "ack_alert"},
    "admin": {"read", "run_agent", "draft", "decide", "execute", "audit", "mock", "revise_output", "ack_alert"},
    # —— 部门角色（core/auth/rbac.py 定义的 7 部门）——
    # 能力表与权限表是两层：权限决定"看得到哪些资源"，能力决定"能对资源做什么动作"。
    # 一个角色可能看得到补货看板（replenishment:read）却不能跑 Agent（无 run_agent），
    # 这正是采购专员与仓储主管的差别所在。
    "exec": {"read", "decide", "audit", "revise_output", "ack_alert"},
    "wh_manager": {"read", "run_agent", "draft", "decide", "execute", "audit", "revise_output", "ack_alert"},
    "wh_operator": {"read", "run_agent", "draft", "revise_output", "ack_alert"},
    "pur_buyer": {"read", "run_agent", "draft", "ack_alert"},
    # 采购主管 / 负责人：两级审批人。能批（decide）与能看审计（audit），
    # 但不给 execute——执行是仓储落库的动作，采购批完就结束。
    # 两者能力相同，区别只在审批规则表里的额度档位。
    "pur_manager": {"read", "run_agent", "draft", "decide", "audit", "revise_output", "ack_alert"},
    "pur_head": {"read", "run_agent", "draft", "decide", "audit", "revise_output", "ack_alert"},
    "ops_specialist": {"read", "run_agent", "draft", "ack_alert"},
    "cs_agent": {"read", "run_agent", "draft", "ack_alert"},
    # 财务只读：能看资金占用与成本口径，但"看"不等于"改"，不参与任何业务写操作。
    #
    # 唯独给了 run_agent：能力表原本把 run_agent 划成写边界，理由是"运行 Agent 会写入
    # 审计、动作草稿与审批单"。而财务归因的工具白名单里没有一个 action 类工具，
    # 它只落运行记录与证据，不产生任何待审批的动作——前提不成立，能力就该给。
    # 想跑别的 Agent 仍然跑不了：那需要各自的 *:run 权限点，财务角色一条都没有。
    "fin_analyst": {"read", "run_agent", "ack_alert"},
    # 财务主管 = 财务分析 + 数据修正。这张表只描述"能对 Agent 动作做什么"，
    # 真正的判定仍在 role_permission 里的权限点上；这里补 decide/audit，
    # 是为了让审批页的 can_execute / can_decide 与它实际握有的 finance:settle 对齐，
    # 不出现"菜单点得进、按钮却是灰的"这种自相矛盾。
    "fin_controller": {"read", "run_agent", "draft", "decide", "audit", "ack_alert"},
    "log_coordinator": {"read", "run_agent", "draft", "ack_alert"},
}

# 谁能批一类动作。
#
# 这张表的语义是"审批人"，**不含发起人**：采购专员发起补货采购，但他不能批自己的单；
# 仓储作业员发起盘点/调拨，同样不能自批。原表把 pur_buyer / wh_operator / cs_agent
# 也写进了允许列表，等于给"自己发起自己批"开了口子，属于职责分离没做。
#
# 管理层（exec）必须在这里：它的职责就是决策，不在列表里会让"待我审批"变成
# 一个点下去必然 403 的按钮。
ACTION_TYPE_ROLES = {
    # 采购单的三级审批人都在这里：具体轮到谁由 `approval_step.level` 决定，
    # 这张表只回答"这个角色有没有资格出现在采购审批链上"。
    # 少写一个角色，那一级就永远没人能批——`sweep_expired` 的超时兜底就是为它准备的。
    "purchase_request": {"approver", "admin", "wh_manager", "exec", "pur_manager", "pur_head"},
    "transfer_request": {"approver", "admin", "wh_manager", "exec"},
    "disposition": {"approver", "admin", "wh_manager", "exec"},
    "count_task": {"approver", "admin", "wh_manager", "exec"},
    "review_ticket": {"approver", "admin", "wh_manager", "exec"},
    # 回写可售是唯一会改变库存真实值的动作，只留主管以上
    "write_back_sellable": {"approver", "admin", "wh_manager", "exec"},
    # 财务数据修正：改的是已经进过报表的数字，审批人放在财务之外（管理层）。
    # 没登记这一条，`can_decide` 会按"未知类型一律拒绝"处理——
    # 于是修正申请提交成功、但永远没人能批，只能等 24 小时过期。
    "finance_fix": {"admin", "exec"},
    # 人工库存单据：盘点 / 调拨 / 报损。
    #
    # **刻意不复用上面的 `count_task` / `transfer_request`。** 那两个是 Agent 建议出来的
    # "待办任务"，批了表示"同意去盘这批货 / 同意调这批货"，库存一分没动；
    # 这三个是已经数完、要**直接改账面库存**的单据。混用同一个 biz_type，
    # 审批人在"待我审批"里看到的是同一类名字，却分不清自己批的是
    # "同意他去盘"还是"把账上的 12 件抹掉"，而后者是不可逆的。
    "stock_count": {"admin", "wh_manager", "exec", "approver"},
    "stock_transfer": {"admin", "wh_manager", "exec", "approver"},
    "stock_scrap": {"admin", "wh_manager", "exec", "approver"},
}


def can_decide(role: str, action_type: str | None) -> bool:
    """这个角色能不能批这类动作。

    未知动作类型一律拒绝（默认关闭），而不是默认放行——新加一种动作时
    忘了登记，后果应该是"批不了、有人来问"，而不是"所有人都能批"。
    """
    if "decide" not in ROLE_CAPABILITIES.get(role, set()):
        return False
    allowed = ACTION_TYPE_ROLES.get(action_type or "")
    return role in allowed if allowed else False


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
