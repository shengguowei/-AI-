"""审批：待办、明细、决定。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.auth import rbac
from core.db.models import ActionLog, ActionRequest, Approval, AppUser
from core.errors import not_found
from core.gate.rules import ROLE_CAPABILITIES, can_decide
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


@router.get("")
def list_approvals(ctx: Ctx, status: str | None = "pending", biz_type: str | None = None) -> dict:
    ctx.require("read")
    stmt = select(Approval)
    if status and status != "all":
        stmt = stmt.where(Approval.status == status)
    if biz_type:
        stmt = stmt.where(Approval.biz_type == biz_type)
    rows = ctx.session.execute(stmt.order_by(Approval.requested_at.desc())).scalars().all()
    items = []
    for row in rows:
        action = ctx.session.get(ActionRequest, row.biz_id)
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
                "can_decide": row.status == "pending" and can_decide(ctx.role, row.biz_type),
                # 审批权与执行权是两条线：管理层只批不执行，仓储主管批完自己落地。
                "can_execute": "execute" in ROLE_CAPABILITIES.get(ctx.role, set()),
                "requested_at": row.requested_at.isoformat(),
                "expires_at": row.expires_at.isoformat(),
                "amount": {"amount": f"{row.amount:.4f}", "currency": row.currency} if row.amount is not None else None,
                "snapshot_version": row.snapshot_version,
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
        select(ActionLog).where(ActionLog.approval_id == approval_id).order_by(ActionLog.created_at.desc())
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
            "action": {"action_id": action.id, "action_no": action.action_no, "status": action.status, "payload": action.payload, "idempotency_key": action.idempotency_key} if action else None,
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
    service = ActionService(ctx.session, ctx.clock)
    result = service.decide(
        approval_id, payload.decision, actor=ctx.actor, role=ctx.role, reason=payload.reason
    )
    return respond(ctx, result)
