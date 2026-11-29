"""审核与决策通道的接口层。

只做三件事：鉴权、参数校验、把服务层结果封成信封。业务判断一律在
`core/review/channel.py`，否则同一套规则会在路由和页面里各写一遍，迟早分叉。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import OPEN_REVIEW_STATUSES, ReviewItem
from core.errors import invalid_argument, not_found
from core.paging import PageParams, paginate_stmt
from core.review import channel

router = APIRouter(prefix="/review", tags=["review"], dependencies=[Depends(require_any("review:read"))])


class DecideRequest(BaseModel):
    decision: Literal["approve", "modify", "reject", "escalate", "request_info"]
    reason_code: str = ""
    note: str = ""
    # 改后重提时人对建议的修改。空字典视为"没改"，服务层会拒。
    changes: dict[str, Any] | None = None
    # 索赔提交用的证据清单（装箱单号 / 签收单 / 照片文件名）
    evidence: list[str] | None = None


class BatchRequest(BaseModel):
    ids: list[str] = Field(default_factory=list)
    note: str = ""


class SampleRequest(BaseModel):
    verdict: Literal["pass", "fail"]
    note: str = ""


class RuleUpdateRequest(BaseModel):
    sla_hours: int | None = None
    timeout_action: Literal["escalate", "alert", "return"] | None = None
    assign_role: str | None = None
    active: bool | None = None


def _prepare(ctx: Ctx) -> None:
    """读列表/详情前的维护：补齐待办池 + 出池 + 处理超时。

    这两步都是写操作，不能放在请求自己的事务里：请求事务往往已经读过数据、
    持着读快照，再升级写锁在 SQLite 下就是偶发 500「database is locked」；
    两个请求同时补池子还会撞 (source_type, source_id) 唯一键。
    channel.maintain() 用独立短事务 + 进程内串行把风险关在服务层，
    维护失败只记一条告警，读请求照常返回。
    """
    channel.maintain(ctx.clock)


@router.get("/overview")
def overview(ctx: Ctx, days: int = Query(7, ge=1, le=90)) -> dict:
    ctx.require("read")
    _prepare(ctx)
    data = channel.overview(ctx.session, actor=ctx.actor, role=ctx.role, clock=ctx.clock, days=days)
    data["rules_ready"] = len(channel.rules_view(ctx.session)) > 0
    return respond(ctx, data)


@router.get("/items")
def list_items(
    ctx: Ctx,
    pg: PageQ,
    scope: Literal["mine", "unassigned", "open", "all", "done"] = "mine",
    source_type: str | None = None,
    status: str | None = None,
    risk_level: str | None = None,
    q: str | None = None,
    limit: int = Query(60, ge=1, le=300),
) -> dict:
    ctx.require("read")
    _prepare(ctx)
    now = ctx.clock.now()
    stmt = select(ReviewItem)
    if scope == "mine":
        # "我的"包含两种：我认领的，以及还没人认领、但归我这个角色审的。
        # 只按 assignee 过滤会让新单永远不出现在任何人的列表里——它还没被认领。
        # 管理员是兜底账号：它的角色名不在任何一个 assign_role 里，
        # 严格按角色过滤会让管理员打开这页永远看到"没有归你处理的单"，
        # 连"这个池子是不是活的"都判断不了。
        # 所以管理员按"未认领 + 我自己认领的"兜底：认领完那张单必须还留在自己
        # 的列表里，否则点一下认领就从页面上消失了，人会以为自己把它弄丢了。
        if ctx.role == "admin":
            stmt = stmt.where(ReviewItem.assignee.is_(None) | (ReviewItem.assignee == ctx.actor))
        else:
            stmt = stmt.where(
                (ReviewItem.assignee == ctx.actor)
                | ((ReviewItem.assignee.is_(None)) & (ReviewItem.assign_role == ctx.role))
            )
        stmt = stmt.where(ReviewItem.status.in_(OPEN_REVIEW_STATUSES))
    elif scope == "unassigned":
        stmt = stmt.where(ReviewItem.assignee.is_(None), ReviewItem.status.in_(OPEN_REVIEW_STATUSES))
    elif scope == "open":
        stmt = stmt.where(ReviewItem.status.in_(OPEN_REVIEW_STATUSES))
    elif scope == "done":
        stmt = stmt.where(ReviewItem.status == "decided")
    if source_type:
        stmt = stmt.where(ReviewItem.source_type == source_type)
    if status:
        stmt = stmt.where(ReviewItem.status == status)
    if risk_level:
        stmt = stmt.where(ReviewItem.risk_level == risk_level)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(ReviewItem.title.like(like) | ReviewItem.source_no.like(like) | ReviewItem.review_no.like(like))

    if scope == "done":
        stmt = stmt.order_by(ReviewItem.decided_at.desc(), ReviewItem.id.desc())
    else:
        # 待办按到期时间升序：最急的排最上面。按创建时间排只会让人先看到
        # 刚来的单，而快超时的那张一直在下面。
        stmt = stmt.order_by(ReviewItem.due_at.asc(), ReviewItem.id)
    params = pg if pg.enabled else PageParams(page=1, page_size=limit)
    rows, pagination = paginate_stmt(ctx.session, stmt, params)
    items = [channel.item_view(row, now=now, actor=ctx.actor, role=ctx.role) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            # total 保持旧语义（本次返回条数），新增 matched 才是筛选后的真实总数：
            # 直接改 total 会让前端"共 N 条"的文案在翻页时跳变。
            "total": len(items),
            "matched": pagination["total"],
            "scope": scope,
            "sources": channel.SOURCE_LABELS,
            "statuses": channel.STATUS_LABELS,
        },
        extra={"pagination": pagination},
    )


@router.get("/items/{review_id}")
def get_item(ctx: Ctx, review_id: str) -> dict:
    ctx.require("read")
    _prepare(ctx)
    row = ctx.session.get(ReviewItem, review_id)
    if row is None:
        raise not_found("审核事项", review_id)
    return respond(
        ctx, channel.item_detail(ctx.session, row, now=ctx.clock.now(), actor=ctx.actor, role=ctx.role)
    )


@router.post("/items/{review_id}/claim")
def claim_item(ctx: Ctx, review_id: str) -> dict:
    """认领。相当于千牛"接手"——认领之后别人看到的是"处理中，某人"，
    不会再有第二个人重复做同一件事。租约 15 分钟，超时自动释放。"""
    ctx.require("read")
    ctx.require_perm("review:decide")
    item = channel.claim(ctx.session, review_id, actor=ctx.actor, role=ctx.role, clock=ctx.clock)
    return respond(ctx, channel.item_view(item, now=ctx.clock.now(), actor=ctx.actor, role=ctx.role))


@router.post("/items/{review_id}/release")
def release_item(ctx: Ctx, review_id: str) -> dict:
    ctx.require("read")
    ctx.require_perm("review:decide")
    item = channel.release(ctx.session, review_id, actor=ctx.actor, role=ctx.role, clock=ctx.clock)
    return respond(ctx, channel.item_view(item, now=ctx.clock.now(), actor=ctx.actor, role=ctx.role))


@router.post("/items/{review_id}/decide")
def decide_item(ctx: Ctx, review_id: str, payload: DecideRequest) -> dict:
    ctx.require("read")
    ctx.require_perm("review:decide")
    _prepare(ctx)
    row = ctx.session.get(ReviewItem, review_id)
    if row is None:
        raise not_found("审核事项", review_id)

    result = channel.decide(
        ctx.session,
        review_id,
        decision=payload.decision,
        actor=ctx.actor,
        role=ctx.role,
        reason_code=payload.reason_code,
        note=payload.note,
        changes=payload.changes,
        evidence=payload.evidence,
        clock=ctx.clock,
    )
    # 审核台的决定必须进审计：它是"人做的动作"里最该被追问的一类。
    # 业务副作用（审批通过、索赔提交）由各自模块留痕，这一条记的是"谁在审核台上表的态"。
    audit.record(
        ctx,
        "review_decided",
        {
            "review_no": row.review_no,
            "source_type": row.source_type,
            "source_no": row.source_no,
            "decision": payload.decision,
            "reason_code": payload.reason_code or None,
            "note": payload.note or None,
            "changes": payload.changes or None,
            "risk_level": row.risk_level,
            "approval_status": result.get("approval_status"),
            "claim_status": result.get("claim_status"),
            "resubmitted_action_no": (result.get("resubmitted") or {}).get("action_no"),
        },
    )
    return respond(ctx, result)


@router.post("/items/batch-approve")
def batch_approve(ctx: Ctx, payload: BatchRequest) -> dict:
    """批量采纳。仅低风险审批单，逐条返回结果（含失败原因）。"""
    ctx.require("read")
    ctx.require_perm("review:decide")
    _prepare(ctx)
    result = channel.batch_approve(
        ctx.session, payload.ids, actor=ctx.actor, role=ctx.role, note=payload.note, clock=ctx.clock
    )
    audit.record(
        ctx,
        "review_batch_approved",
        {"requested": result["total"], "ok": result["ok"], "failed": result["failed"]},
    )
    return respond(ctx, result)


@router.post("/items/{review_id}/sample")
def sample_item(ctx: Ctx, review_id: str, payload: SampleRequest) -> dict:
    """抽检复核。需要 review:supervise：让审核人自己抽自己，等于没有复核。"""
    ctx.require("read")
    ctx.require_perm("review:supervise")
    item = channel.sample(
        ctx.session,
        review_id,
        verdict=payload.verdict,
        note=payload.note,
        actor=ctx.actor,
        role=ctx.role,
        clock=ctx.clock,
    )
    audit.record(
        ctx,
        "review_sampled",
        {
            "review_no": item.review_no,
            "verdict": payload.verdict,
            "note": payload.note or None,
            "decided_by": item.decided_by,
            "rework_count": item.rework_count,
        },
    )
    return respond(ctx, channel.item_view(item, now=ctx.clock.now(), actor=ctx.actor, role=ctx.role))


@router.post("/samples/pick")
def pick_samples(ctx: Ctx, days: int = Query(7, ge=1, le=90), limit: int = Query(5, ge=1, le=20)) -> dict:
    """随机抽样待复核。抽检必须随机——只抽"看着可疑的"就不是抽检，是复核自己的怀疑。"""
    ctx.require("read")
    ctx.require_perm("review:supervise")
    rows = channel.pick_samples(ctx.session, limit=limit, days=days, clock=ctx.clock)
    now = ctx.clock.now()
    return respond(
        ctx,
        {"items": [channel.item_view(row, now=now, actor=ctx.actor, role=ctx.role) for row in rows]},
    )


@router.get("/reasons")
def reasons(ctx: Ctx, source_type: str | None = None) -> dict:
    """驳回原因模板库。前端下拉直接读它，不在页面里再抄一份——
    抄一份的后果是后端加了原因码、前端下拉里没有，审核人只能选"其他"。"""
    ctx.require("read")
    if source_type:
        return respond(ctx, {"source_type": source_type, "items": channel.reason_options(source_type)})
    return respond(ctx, {"items": channel.REASON_CODES, "sources": channel.SOURCE_LABELS})


@router.get("/rules")
def list_rules(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(
        ctx,
        {
            "items": channel.rules_view(ctx.session),
            # 前端用它渲染"超时动作"下拉，并且明确没有"自动通过"这一项。
            "timeout_actions": channel.TIMEOUT_ACTIONS,
        },
    )


@router.put("/rules/{rule_id}")
def update_rule(ctx: Ctx, rule_id: str, payload: RuleUpdateRequest) -> dict:
    ctx.require("read")
    ctx.require_perm("review:supervise")
    if all(
        value is None
        for value in (payload.sla_hours, payload.timeout_action, payload.assign_role, payload.active)
    ):
        raise invalid_argument("没有要修改的字段")
    row = channel.update_rule(
        ctx.session,
        rule_id,
        sla_hours=payload.sla_hours,
        timeout_action=payload.timeout_action,
        assign_role=payload.assign_role,
        active=payload.active,
        clock=ctx.clock,
    )
    audit.record(
        ctx,
        "review_rule_updated",
        {
            "rule_id": row.id,
            "source_type": row.source_type,
            "risk_level": row.risk_level,
            "sla_hours": int(row.sla_hours),
            "timeout_action": row.timeout_action,
            "assign_role": row.assign_role,
            "active": bool(row.active),
        },
    )
    return respond(ctx, {"rule_id": row.id, "sla_hours": int(row.sla_hours), "timeout_action": row.timeout_action})
