"""运营中心：运营日志 / 运营待办 / 商品折扣 / NFe 电子发票。

对应领星式菜单的「运营管理 + 促销管理 + 发票」三组。

这四张表看起来是四个独立的小功能，实际共用一条判断链：
**日志记发生了什么 → 待办是日志里需要有人动手的部分 → 折扣与发票是两类需要留痕的经营动作。**

三处刻意加约束的地方：

1. **待办必须指回一个真实对象。** `source_type + source_ref` 为空时拒绝创建。
   一个可以随便勾掉的待办列表，勾完什么也不会发生——那不是待办，是备忘录。
2. **折扣价不能低于成本，除非显式承认亏本。** 促销期亏本清货是正常的商业决定，
   但它必须是"决定"，不是"算错了"。所以低于成本要带 `ack_loss=true` 并写理由。
3. **NFe 作废有时限。** 巴西电子发票签发后 24 小时内可作废，超时只能开红字发票冲销。
   系统按 24 小时卡住，并把超时原因写在响应里——这条规则不写在界面上，写在代码里。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import Batch, Listing, NfeInvoice, OpsLog, OpsTodo, PromotionPlan
from core.errors import invalid_argument, not_found, rule_violation, state_conflict
from core.ids import ulid
from core.paging import PageParams, paginate_stmt

router = APIRouter(
    prefix="/ops-center", tags=["ops-center"], dependencies=[Depends(require_any("listing:read"))]
)

# NFe 作废时限。巴西各州细则略有差异，24 小时是联邦层面的通用窗口；
# 存在常量里而不是散在逻辑中，是为了让"为什么是 24"只有一个地方能改。
NFE_CANCEL_HOURS = 24


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware else None


@router.get("/logs")
def logs(
    ctx: Ctx,
    pg: PageQ,
    object_type: str | None = Query(None, description="listing / price / promotion / stock / service"),
    actor: str | None = Query(None),
    days: int = Query(7, ge=1, le=90),
    limit: int = Query(100, ge=1, le=300),
) -> dict:
    """运营日志：判断与沟通，不改变业务数字。"""
    since = ctx.clock.now() - timedelta(days=days)
    stmt = select(OpsLog).where(OpsLog.created_at >= since)
    if object_type:
        stmt = stmt.where(OpsLog.object_type == object_type)
    if actor:
        stmt = stmt.where(OpsLog.actor == actor)
    params = pg if pg.enabled else PageParams(page=1, page_size=limit)
    rows, pagination = paginate_stmt(ctx.session, stmt.order_by(OpsLog.created_at.desc(), OpsLog.id.desc()), params)
    items = [
        {
            "log_id": row.id,
            "actor": row.actor,
            "object_type": row.object_type,
            "object_ref": row.object_ref,
            "action": row.action,
            "summary": row.summary,
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "today": sum(1 for item in items if (item["created_at"] or "")[:10] == ctx.clock.today().isoformat()),
                "actors": len({item["actor"] for item in items}),
            },
            "window_days": days,
        },
        extra={"pagination": pagination},
    )


class LogRequest(BaseModel):
    object_type: str = Field(description="listing / price / promotion / stock / service / other")
    object_ref: str = Field(default="", description="SKU 或单号")
    action: str = Field(default="note", description="动作标签，如 note / price_task_created")
    summary: str = Field(min_length=6, description="发生了什么，至少 6 个字")


@router.post("/logs")
def write_log(body: LogRequest, ctx: Ctx) -> dict:
    """写一条运营日志。

    与 `action_log` 的分工写在 `OpsLog` 的 docstring 里：这里记判断，
    那边记状态变更。两者都要有，因为审计要后者、交接班要前者。
    """
    ctx.require_perm("ops:write")
    if len(body.summary.strip()) < 6:
        raise invalid_argument("日志内容至少 6 个字，否则交接时看不懂", **{"field": "summary"})
    now = ctx.clock.now()
    row = OpsLog(
        id=ulid(),
        actor=ctx.actor,
        object_type=body.object_type,
        object_ref=body.object_ref or None,
        action=body.action,
        summary=body.summary.strip(),
        detail={"source": "manual"},
        created_at=now,
    )
    ctx.session.add(row)
    ctx.session.flush()
    return respond(ctx, {"log_id": row.id, "created_at": _iso(now)})


@router.get("/todos")
def todos(
    ctx: Ctx,
    status: str | None = Query(None, description="open / doing / done / dropped"),
    priority: str | None = Query(None, description="P0 / P1 / P2"),
) -> dict:
    """运营待办：按优先级排序，逾期的排在前面。"""
    stmt = select(OpsTodo).order_by(OpsTodo.priority, OpsTodo.due_at)
    if status:
        stmt = stmt.where(OpsTodo.status == status)
    if priority:
        stmt = stmt.where(OpsTodo.priority == priority)
    rows = list(ctx.session.execute(stmt).scalars())
    now = _aware(ctx.clock.now())
    items = []
    for row in rows:
        due = _aware(row.due_at)
        overdue = due is not None and row.status in ("open", "doing") and due < now
        items.append(
            {
                "todo_no": row.todo_no,
                "title": row.title,
                "source_type": row.source_type,
                "source_ref": row.source_ref,
                "priority": row.priority,
                "status": row.status,
                "assign_role": row.assign_role,
                "due_at": _iso(row.due_at),
                "created_at": _iso(row.created_at),
                "closed_at": _iso(row.closed_at),
                "overdue": overdue,
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "open": sum(1 for item in items if item["status"] == "open"),
                "doing": sum(1 for item in items if item["status"] == "doing"),
                "done": sum(1 for item in items if item["status"] == "done"),
                "p0": sum(1 for item in items if item["priority"] == "P0"),
                "overdue": sum(1 for item in items if item["overdue"]),
            },
        },
    )


class TodoStatusRequest(BaseModel):
    status: str = Field(description="doing / done / dropped")
    note: str = Field(default="", description="完成说明，done 时建议填写")


@router.post("/todos/{todo_no}/status")
def todo_status(todo_no: str, body: TodoStatusRequest, ctx: Ctx) -> dict:
    """推进待办状态。不做"直接删除"——被撤销的事也要留下撤销痕迹。"""
    ctx.require_perm("ops:write")
    row = ctx.session.execute(select(OpsTodo).where(OpsTodo.todo_no == todo_no)).scalar_one_or_none()
    if row is None:
        raise not_found("运营待办", todo_no)
    if body.status not in ("doing", "done", "dropped"):
        raise invalid_argument("状态只能是 doing / done / dropped", **{"status": body.status})
    if row.status == body.status:
        raise state_conflict(f"待办已是 {body.status} 状态", **{"status": row.status})
    if row.status in ("done", "dropped"):
        raise state_conflict(
            f"待办已终态（{row.status}），不能再次流转；需要重新处理请新建一条并指向同一对象",
            **{"status": row.status},
        )

    before = row.status
    now = ctx.clock.now()
    row.status = body.status
    if body.status in ("done", "dropped"):
        row.closed_at = now
    ctx.session.add(
        OpsLog(
            id=ulid(),
            actor=ctx.actor,
            object_type="other",
            object_ref=row.source_ref,
            action=f"todo_{body.status}",
            summary=f"待办 {row.todo_no} {before} → {body.status}：{body.note or row.title}",
            detail={"todo_no": row.todo_no, "before": before, "after": body.status},
            created_at=now,
        )
    )
    ctx.session.flush()
    return respond(ctx, {"todo_no": todo_no, "before": before, "status": row.status})


@router.get("/discounts")
def discounts(ctx: Ctx, sku: str | None = Query(None), active_only: bool = Query(False)) -> dict:
    """商品折扣：促销活动是"卖多少倍"，折扣是"卖多少钱"，两者不互相推算。"""
    stmt = select(PromotionPlan).where(PromotionPlan.discount_type.is_not(None)).order_by(
        PromotionPlan.start_date.desc(), PromotionPlan.id.desc()
    )
    if sku:
        stmt = stmt.where(PromotionPlan.sku == sku)
    rows = list(ctx.session.execute(stmt).scalars())
    today = ctx.clock.today()
    price_by_sku = {
        row.sku: float(row.price)
        for row in ctx.session.execute(select(Listing)).scalars()
    }
    items = []
    for row in rows:
        start, end = row.start_date, row.end_date
        active = start <= today <= end
        if active_only and not active:
            continue
        list_price = price_by_sku.get(row.sku)
        discount_price = float(row.discount_price) if row.discount_price is not None else None
        items.append(
            {
                "plan_id": row.id,
                "sku": row.sku,
                "marketplace": row.marketplace,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "status": row.status,
                "active": active,
                "discount_type": row.discount_type,
                "discount_value": float(row.discount_value) if row.discount_value is not None else None,
                "discount_price": discount_price,
                "list_price": list_price,
                # 折扣率按标价算；标价缺失时返回 null 而不是 0——0 会被前端当成"打骨折"
                "off_pct": round((1 - discount_price / list_price) * 100, 1) if list_price and discount_price else None,
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "active": sum(1 for item in items if item["active"]),
                "avg_off_pct": round(
                    sum(item["off_pct"] for item in items if item["off_pct"] is not None)
                    / max(1, sum(1 for item in items if item["off_pct"] is not None)),
                    1,
                ),
            },
        },
    )


class DiscountRequest(BaseModel):
    sku: str
    discount_type: str = Field(default="percent", description="percent 百分比 / amount 直减")
    discount_value: float = Field(gt=0)
    start_date: str = Field(description="YYYY-MM-DD")
    end_date: str = Field(description="YYYY-MM-DD")
    marketplace: str = Field(default="US")
    ack_loss: bool = Field(default=False, description="折后价低于成本时，必须显式承认亏本")
    reason: str = Field(default="")


@router.post("/discounts")
def create_discount(body: DiscountRequest, ctx: Ctx) -> dict:
    """设置商品折扣。折后价低于成本时必须显式承认。"""
    ctx.require_perm("listing:write")
    listing = ctx.session.execute(select(Listing).where(Listing.sku == body.sku).limit(1)).scalar_one_or_none()
    if listing is None:
        raise invalid_argument(f"{body.sku} 没有在架 Listing，无法设置折扣", sku=body.sku)
    if body.discount_type not in ("percent", "amount"):
        raise invalid_argument("折扣类型只能是 percent 或 amount", **{"discount_type": body.discount_type})

    list_price = Decimal(listing.price)
    value = Decimal(str(body.discount_value))
    if body.discount_type == "percent":
        if value >= 100:
            raise invalid_argument("折扣百分比必须小于 100", **{"discount_value": body.discount_value})
        price = (list_price * (Decimal(1) - value / Decimal(100))).quantize(Decimal("0.01"))
    else:
        price = (list_price - value).quantize(Decimal("0.01"))
    if price <= 0:
        raise rule_violation("折后价必须大于 0", **{"rule": "NON_POSITIVE_PRICE", "price": float(price)})

    unit_cost = ctx.session.execute(
        select(Batch.unit_cost).where(Batch.sku == body.sku).order_by(Batch.first_received_at.desc(), Batch.id.desc()).limit(1)
    ).scalar()
    cost = Decimal(unit_cost or 0)
    below_cost = cost > 0 and price < cost
    if below_cost and not body.ack_loss:
        raise rule_violation(
            f"折后价 {price} 低于成本 {cost}，每件亏 {cost - price}。亏本清货可以做，但必须显式勾选并写原因",
            **{"rule": "BELOW_COST", "price": float(price), "unit_cost": float(cost), "loss_per_unit": float(cost - price)},
        )
    if below_cost and len(body.reason.strip()) < 4:
        raise invalid_argument("亏本促销必须写原因，至少 4 个字", **{"field": "reason"})

    try:
        start = datetime.fromisoformat(body.start_date).date()
        end = datetime.fromisoformat(body.end_date).date()
    except ValueError as exc:
        raise invalid_argument("日期格式必须是 YYYY-MM-DD", **{"error": str(exc)}) from exc
    if end < start:
        raise invalid_argument("结束日期不能早于开始日期", **{"start": body.start_date, "end": body.end_date})

    now = ctx.clock.now()
    plan = PromotionPlan(
        id=ulid(),
        sku=body.sku,
        marketplace=body.marketplace,
        start_date=start,
        end_date=end,
        uplift_ratio=Decimal("1.00"),
        status="planned",
        source_system="manual",
        discount_type=body.discount_type,
        discount_value=value,
        discount_price=price,
        created_at=now,
    )
    ctx.session.add(plan)
    ctx.session.flush()
    audit.record(
        ctx,
        "promo_discount_created",
        {
            "plan_id": plan.id,
            "sku": body.sku,
            "list_price": str(list_price),
            "discount_price": str(price),
            "off_pct": str(round(float((1 - price / list_price) * 100), 1)),
            "below_cost": below_cost,
            "reason": body.reason,
        },
    )
    return respond(
        ctx,
        {
            "plan_id": plan.id,
            "sku": body.sku,
            "list_price": float(list_price),
            "discount_price": float(price),
            "off_pct": round(float((1 - price / list_price) * 100), 1),
            "below_cost": below_cost,
            "loss_per_unit": float(cost - price) if below_cost else 0.0,
        },
    )


@router.get("/nfe")
def nfe_list(ctx: Ctx, status: str | None = Query(None)) -> dict:
    """NFe 电子发票台账。已签发、已作废、被驳回、待签发四种状态。"""
    stmt = select(NfeInvoice).order_by(NfeInvoice.created_at.desc(), NfeInvoice.id.desc())
    if status:
        stmt = stmt.where(NfeInvoice.status == status)
    rows = list(ctx.session.execute(stmt).scalars())
    now = _aware(ctx.clock.now())
    items = []
    for row in rows:
        issued = _aware(row.issued_at)
        items.append(
            {
                "nfe_no": row.nfe_no,
                "access_key": row.access_key,
                "order_no": row.order_no,
                "store_name": row.store_name,
                "buyer_doc": row.buyer_doc,
                "currency": row.currency,
                "amount": float(row.amount or 0),
                "tax_amount": float(row.tax_amount or 0),
                "cfop": row.cfop,
                "status": row.status,
                "reject_reason": row.reject_reason,
                "issued_at": _iso(row.issued_at),
                "cancelled_at": _iso(row.cancelled_at),
                # 还能不能作废：已签发且未超 24 小时
                "can_cancel": row.status == "issued" and issued is not None and (now - issued) <= timedelta(hours=NFE_CANCEL_HOURS),
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "issued": sum(1 for item in items if item["status"] == "issued"),
                "cancelled": sum(1 for item in items if item["status"] == "cancelled"),
                "rejected": sum(1 for item in items if item["status"] == "rejected"),
                "draft": sum(1 for item in items if item["status"] == "draft"),
                "amount": round(sum(item["amount"] for item in items if item["status"] == "issued"), 2),
                "tax": round(sum(item["tax_amount"] for item in items if item["status"] == "issued"), 2),
            },
            "cancel_window_hours": NFE_CANCEL_HOURS,
        },
    )


class CancelRequest(BaseModel):
    reason: str = Field(min_length=4, description="作废理由，至少 4 个字")


@router.post("/nfe/{nfe_no}/cancel")
def cancel_nfe(nfe_no: str, body: CancelRequest, ctx: Ctx) -> dict:
    """作废 NFe。只有已签发且未超时限的发票能作废。"""
    ctx.require_perm("finance:fix")
    row = ctx.session.execute(select(NfeInvoice).where(NfeInvoice.nfe_no == nfe_no)).scalar_one_or_none()
    if row is None:
        raise not_found("NFe 发票", nfe_no)
    if row.status != "issued":
        raise state_conflict(f"只有已签发的发票能作废，当前是 {row.status}", **{"status": row.status})

    issued = _aware(row.issued_at)
    now = ctx.clock.now()
    if issued is not None and (now - issued) > timedelta(hours=NFE_CANCEL_HOURS):
        hours = round((now - issued).total_seconds() / 3600, 1)
        raise rule_violation(
            f"已超过 {NFE_CANCEL_HOURS} 小时作废时限（签发后 {hours} 小时），只能开红字发票冲销",
            **{"rule": "NFE_CANCEL_WINDOW", "hours_since_issued": hours, "window_hours": NFE_CANCEL_HOURS},
        )
    if len(body.reason.strip()) < 4:
        raise invalid_argument("作废必须写理由，至少 4 个字", **{"field": "reason"})

    row.status = "cancelled"
    row.cancelled_at = now
    row.reject_reason = body.reason.strip()
    ctx.session.flush()
    audit.record(
        ctx,
        "nfe_invoice_cancelled",
        {"nfe_no": nfe_no, "reason": body.reason, "amount": str(row.amount)},
    )
    return respond(ctx, {"nfe_no": nfe_no, "status": row.status, "cancelled_at": _iso(now)})
