"""审批：待办、明细、决定。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.routers import finance_fix
from core.auth import rbac
from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    ActionLog,
    ActionRequest,
    Approval,
    AppUser,
    InboundOrder,
    InboundOrderLine,
    Supplier,
)
from core.errors import not_found
from core.gate import approval as approval_gate
from core.gate.rules import ROLE_CAPABILITIES, can_decide
from core.inventory import stock_docs
from core.tools.action import ActionService

router = APIRouter(
    prefix="/approvals", tags=["approvals"], dependencies=[Depends(require_any("approval:read"))]
)


# Agent 发起的单据没有人类账号：`requested_by` 存的是 Agent 名（inventory_risk 之类）。
# 审批列表要回答"这张单从哪个部门来"，所以补一张对照表。四个 Agent 都是仓储域的
# （A1–A4），归属仓储部；将来加采购/运营 Agent 时在这里扩一行即可。
_AGENT_OWNER: dict[str, tuple[str, str]] = {
    "inventory_risk": ("库存风险 Agent", "WH"),
    "discrepancy": ("账实差异 Agent", "WH"),
    "aging_disposition": ("库龄处置 Agent", "WH"),
    "returns_grading": ("退货定级 Agent", "WH"),
}


def _dept_of(code: str | None) -> dict | None:
    if not code:
        return None
    dept = rbac.DEPT_BY_CODE.get(code, {})
    return {"code": code, "name": dept.get("name", code), "color": dept.get("color", "default")}


def _biz_view(session, biz_type: str, biz_id: str | None) -> dict | None:
    """非 Agent 单据的业务摘要。

    Agent 发起的单据 `biz_id` 指向 `action_request`，列表里已经有 `action.payload`
    可以拼出"内容"列；但采购审批的 `biz_id` 指向 `inbound_order`，走同一套读取
    就会得到 None，前端渲染成 `undefined × undefined @undefined`。这里把采购单的
    关键信息按单据类型单独取出来，前端不必再为一个类型去猜 payload 的键。

    财务数据修正（`finance_fix`）尤其不能省：审批人要点的那个"同意"，
    依据就是这张单上的「改前 → 改后 + 原因」。摘要里没有它，审批就退化成
    "看到一个单号就点通过"。
    """
    if not biz_id:
        return None
    if biz_type == "finance_fix":
        from core.db.models import FinFixRequest

        request = session.execute(
            select(FinFixRequest).where(FinFixRequest.request_no == biz_id)
        ).scalar_one_or_none()
        if request is None:
            return None
        return {
            "biz_no": request.request_no,
            "entity": request.entity,
            "entity_key": request.entity_key,
            "reason": request.reason,
            "changes": request.changes or [],
            "warning": request.warning,
            "request_status": request.status,
            "requested_by_name": request.requested_by,
        }
    if biz_type != "purchase_request":
        return None
    order = session.get(InboundOrder, biz_id)
    if order is None:
        return None
    lines = session.execute(
        select(InboundOrderLine.sku, InboundOrderLine.qty_ordered).where(
            InboundOrderLine.inbound_order_id == order.id
        )
    ).all()
    supplier = session.get(Supplier, order.supplier_id)
    return {
        "biz_no": order.po_no,
        "supplier": supplier.name if supplier else order.supplier_id,
        "warehouse_code": order.warehouse_code,
        "status": order.status,
        "sku_count": len(lines),
        "qty": sum(int(line.qty_ordered) for line in lines),
        "first_sku": lines[0].sku if lines else None,
    }


def _requester_view(session, actor: str) -> dict:
    """把 `requested_by` 这个字符串还原成「谁 + 哪个部门」。

    审批表只存了 actor 字符串，而它有两种来源：人类账号名，或 Agent 名。
    跨部门接力要能看清"这单是仓储侧算出来的、现在压在管理层这里"，
    所以在读取时补一次映射。账号已删除时按原始 actor 回显，不留空——
    历史单据不该因为人员离职就变得不可读。
    """
    user = session.execute(select(AppUser).where(AppUser.username == actor)).scalar_one_or_none()
    if user is not None:
        return {
            "actor": user.username,
            "display_name": user.display_name,
            "kind": "user",
            "dept": _dept_of(user.dept_code),
        }
    label, owner = _AGENT_OWNER.get(actor, (actor, ""))
    return {
        "actor": actor,
        "display_name": label,
        "kind": "agent" if actor in _AGENT_OWNER else "system",
        "dept": _dept_of(owner),
    }


class DecideRequest(BaseModel):
    decision: str
    reason: str = ""
    amount_approved: dict | None = None


def _step_view(step) -> dict:
    return {
        "level": step.level,
        "role": step.role,
        "label": step.label,
        "status": step.status,
        "decided_by": step.decided_by,
        "decided_at": step.decided_at.isoformat() if step.decided_at else None,
        "note": step.note,
    }


def _steps_by_approval(session, approval_ids: list[str]) -> dict[str, list]:
    """一次把这一页所有审批单的级次取回来，避免逐行 N+1 查询。"""
    from core.db.models import ApprovalStep

    grouped: dict[str, list] = {}
    if not approval_ids:
        return grouped
    rows = (
        session.execute(
            select(ApprovalStep)
            .where(ApprovalStep.approval_id.in_(approval_ids))
            .order_by(ApprovalStep.level)
        )
        .scalars()
        .all()
    )
    for row in rows:
        grouped.setdefault(row.approval_id, []).append(row)
    return grouped


# 审批状态的中文。前端也有一份同样的映射，但后端要让"为什么按钮不可点"
# 这句话本身能读，不能返回 approved 这种英文给用户看。
STATUS_LABELS = {
    "pending": "待审批",
    "partially_approved": "部分通过",
    "approved": "已通过",
    "rejected": "已驳回",
    "expired": "已超时",
}


def _blocked_reason(role: str, status: str, biz_type: str, steps: list, current) -> str | None:
    """按钮不可点时给出人话原因。可点返回 None。"""
    if status not in OPEN_APPROVAL_STATUSES:
        # 终态就说终态：显示"已终态"等于什么都没说，用户仍需自己去猜是被驳了还是过了
        return STATUS_LABELS.get(status, status)
    if not can_decide(role, biz_type):
        return "本岗无此类单据的审批权"
    if current is not None:
        return f"等待第 {current.level} 级（{current.label}）"
    return "还在处理中"


def _can_decide_now(role: str, status: str, biz_type: str, steps: list) -> bool:
    """这张单现在能不能被当前角色批。

    单级单（无级次）沿用原逻辑；分级单还要求"轮到这一级"，否则管理层会在
    第 1 级就点通过——按钮可点但接口 403，是最让人怀疑"权限乱了"的体验。
    """
    if status not in OPEN_APPROVAL_STATUSES:
        return False
    if not can_decide(role, biz_type):
        return False
    if not steps:
        return status == "pending"
    current = approval_gate.current_step(steps)
    if current is None:
        return False
    return role in (current.role, "admin")


def _sweep(ctx: Ctx) -> None:
    """把超时未批完的分级单据退回，并留痕。

    放在读列表与做决定之前执行，而不是起后台定时任务：演示环境没有调度器，
    而且"打开审批页就能看到单据已超时退回"比"等一个定时器"更容易验证。
    代价是 GET 带了写副作用——这里可以接受，因为它是一次**按时间确定**的
    状态推进（同一时刻重复调用只有第一次生效），不是随机的数据修改。
    """
    expired = approval_gate.sweep_expired(ctx.session, ctx.clock.now())
    for approval in expired:
        audit.record(
            ctx,
            "approval_expired",
            {
                "approval_id": approval.id,
                "approval_no": approval.approval_no,
                "biz_id": approval.biz_id,
                "amount": str(approval.amount) if approval.amount is not None else None,
                "expires_at": approval.expires_at.isoformat(),
            },
            # 不是当前打开页面的人做的决定
            actor="system:timeout",
        )


@router.get("")
def list_approvals(ctx: Ctx, status: str | None = "pending", biz_type: str | None = None) -> dict:
    ctx.require("read")
    _sweep(ctx)
    stmt = select(Approval)
    if status and status != "all":
        # 默认的「待处理」必须把 partially_approved 也算上：那类单还在等人签，
        # 却既不是 pending 也不是终态，漏掉就从所有人的待办里消失了。
        if status == "pending":
            stmt = stmt.where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
        else:
            stmt = stmt.where(Approval.status == status)
    if biz_type:
        stmt = stmt.where(Approval.biz_type == biz_type)
    rows = ctx.session.execute(stmt.order_by(Approval.requested_at.desc(), Approval.id.desc())).scalars().all()
    steps_map = _steps_by_approval(ctx.session, [row.id for row in rows])
    items = []
    for row in rows:
        action = ctx.session.get(ActionRequest, row.biz_id)
        steps = steps_map.get(row.id, [])
        current = approval_gate.current_step(steps)
        can_now = _can_decide_now(ctx.role, row.status, row.biz_type, steps)
        items.append(
            {
                "approval_id": row.id,
                "approval_no": row.approval_no,
                "biz_type": row.biz_type,
                "biz_id": row.biz_id,
                "status": row.status,
                "requested_by": row.requested_by,
                # 「谁发起的」只有 actor 字符串是不够的：跨部门审批要能看出
                # "这张单从哪个部门来、现在压在谁这里"，所以读取时补一次关联。
                "requester": _requester_view(ctx.session, row.requested_by),
                # 前端据此决定"通过/驳回"按钮是否可点，而不是靠菜单猜测。
                "can_decide": can_now,
                # 按钮不可点时给出原因，前端直接显示，避免用户以为界面坏了。
                # 可点时必须为 None：填一句"等待第 1 级"，前端会当成阻断信息显示出来。
                "decide_blocked_by": None if can_now else _blocked_reason(ctx.role, row.status, row.biz_type, steps, current),
                # 审批权与执行权是两条线：管理层只批不执行，仓储主管批完自己落地。
                "can_execute": "execute" in ROLE_CAPABILITIES.get(ctx.role, set()),
                "requested_at": row.requested_at.isoformat(),
                "expires_at": row.expires_at.isoformat(),
                "amount": {"amount": f"{row.amount:.4f}", "currency": row.currency} if row.amount is not None else None,
                "snapshot_version": row.snapshot_version,
                # 分级进度：空列表 = 单级审批（无金额单据 / 历史单据）
                "steps": [_step_view(step) for step in steps],
                "current_level": current.level if current else None,
                "current_label": current.label if current else None,
                "level_total": len(steps),
                "biz": _biz_view(ctx.session, row.biz_type, row.biz_id),
                "action": {
                    "action_id": action.id,
                    "action_no": action.action_no,
                    "status": action.status,
                    "payload": action.payload,
                    "risk_level": action.risk_level,
                }
                if action
                else None,
            }
        )
    return respond(ctx, {"items": items, "total": len(items)})


@router.get("/{approval_id}")
def get_approval(ctx: Ctx, approval_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.get(Approval, approval_id)
    if row is None:
        raise not_found("审批单", approval_id)
    action = ctx.session.get(ActionRequest, row.biz_id)
    log = ctx.session.execute(
        select(ActionLog).where(ActionLog.approval_id == approval_id).order_by(ActionLog.created_at.desc(), ActionLog.id.desc())
    ).scalars().first()
    return respond(
        ctx,
        {
            "approval_id": row.id,
            "approval_no": row.approval_no,
            "biz_type": row.biz_type,
            "biz_id": row.biz_id,
            "status": row.status,
            "requested_by": row.requested_by,
            "requested_at": row.requested_at.isoformat(),
            "decided_by": row.decided_by,
            "decided_at": row.decided_at.isoformat() if row.decided_at else None,
            "reject_reason": row.reject_reason,
            "expires_at": row.expires_at.isoformat(),
            "amount": {"amount": f"{row.amount:.4f}", "currency": row.currency} if row.amount is not None else None,
            "snapshot_version": row.snapshot_version,
            "biz": _biz_view(ctx.session, row.biz_type, row.biz_id),
            "action": {"action_id": action.id, "action_no": action.action_no, "status": action.status, "payload": action.payload, "idempotency_key": action.idempotency_key} if action else None,
            # 明细页要能回答"这张单走到第几级、前几级谁签的字、各自说了什么"
            "steps": [_step_view(step) for step in approval_gate.steps_of(ctx.session, approval_id)],
            "evidence": (log.evidence if log else None),
            "suggestion": (log.suggestion if log else None),
        },
    )


@router.post("/{approval_id}/decide")
def decide(ctx: Ctx, approval_id: str, payload: DecideRequest) -> dict:
    ctx.require("decide")
    # 能力层只回答"这个人有没有审批权"，不回答"能不能批这一类"——
    # 后者在服务层按 ACTION_TYPE_ROLES 判，职责分离不在路由里做。
    ctx.require_perm("approval:decide")
    # 先扫一遍超时单：否则批一张"其实已经过了 24 小时"的单，会出现
    # "同意"点下去却被告知已过期（甚至把已退回的采购单又批成通过）。
    _sweep(ctx)
    service = ActionService(ctx.session, ctx.clock)
    result = service.decide(
        approval_id, payload.decision, actor=ctx.actor, role=ctx.role, reason=payload.reason
    )
    # 财务数据修正是"审批通过才算数"的一类：这里在**同一个事务**里执行落库。
    # 执行失败会抛 4xx，整个请求随之中止——审批决定也一起回滚，审批单仍停在待批。
    # 这是刻意选的失败方向：让人看到"这笔没批成、得重新核对"，而不是
    # "批都批了、数却还是老的"。后者会让审批人以为自己批过的东西已经生效。
    fixed = finance_fix.apply_approved_fix(ctx, approval_id)
    if fixed is not None:
        result = {**result, "finance_fix": fixed}
    # 库存三类写单据同理：盘点/调拨/报损都是"审批通过才算数"。
    # 返回 None 表示这张审批单不是库存类，直接跳过——所以上面 finance_fix 那种
    # `is not None` 的判空写法在这里同样必须保留，不能无脑合并进 result。
    stock = stock_docs.apply_approved(
        ctx.session, clock=ctx.clock, approval_id=approval_id, actor=ctx.actor
    )
    if stock is not None:
        result = {**result, "stock_doc": stock}
    return respond(ctx, result)
