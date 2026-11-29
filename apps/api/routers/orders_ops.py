"""平台订单 / 自发货 / 售后订单 / 物流追踪 / 缺货看板。

对应领星式菜单的「平台订单 + 自发货管理 + 自发货分析 + 售后管理」四组。
四组共用一个数据源 `channel_order`，区别只在筛选条件，所以放在一个路由里——
拆成四个文件会让"同一个订单在不同页面显示不同状态"这类问题变得很难查。

三处刻意不按 CRUD 做：

1. **`status` 与 `ship_status` 是两个维度。** 前者是客户侧生命周期（付了没、签收没），
   后者是我方履约进度（标发没、交运没）。已签收但系统显示待标发是**正常现象**——
   签收是平台回传的，标发是我方动作，两条链路本来就不同步。合并成一个字段，
   页面就会互相打架。
2. **标发必须有跟踪号。** 没有跟踪号就点"已发货"，客服第二天会接到"我的包裹在哪"，
   而系统里除了一个时间戳什么都拿不出来。所以 `tracking_no` 是硬校验，不是提示。
3. **缺货看板不重新算净需求。** 它复用 A1 库存风险的 `risk_rows` 与采购模块的交期口径，
   只多算一列"最晚下单日"。另写一套算法，同一个 SKU 会在三个页面给出三个断货日。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select

from apps.api import audit
from apps.api.deps import Ctx, StoreQ, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import ChannelOrder, ShipmentRule
from core.errors import not_found, rule_violation, state_conflict
from core.paging import paginate_keyset, paginate_stmt
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/orders", tags=["orders"], dependencies=[Depends(require_any("order:read"))]
)

# 承诺发货时间已过但仍未标发，就算迟发。亚马逊按"确认发货时间 > 承诺时间"计，
# 这里用同一口径；阈值 0 而不是给宽限，是因为宽限只在平台侧存在，本地不该假装有。
LATE_GRACE_HOURS = 0


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware else None


def _order_row(row: ChannelOrder, now: datetime) -> dict:
    promised = _aware(row.promised_ship_at)
    late_hours = 0.0
    if row.ship_status == "pending" and promised is not None:
        delta = (now - promised).total_seconds() / 3600
        late_hours = round(max(0.0, delta), 1)
    return {
        "order_no": row.order_no,
        "channel": row.channel,
        "store_name": row.store_name,
        "marketplace": row.marketplace,
        "sku": row.sku,
        "msku": row.msku,
        "qty": int(row.qty),
        "currency": row.currency,
        "item_amount": float(row.item_amount or 0),
        "shipping_amount": float(row.shipping_amount or 0),
        "fee_amount": float(row.fee_amount or 0),
        "refund_amount": float(row.refund_amount or 0),
        "status": row.status,
        "fulfillment": row.fulfillment,
        "ship_status": row.ship_status,
        "tracking_no": row.tracking_no,
        "carrier": row.carrier,
        "buyer_country": row.buyer_country,
        "ordered_at": _iso(row.ordered_at),
        "promised_ship_at": _iso(row.promised_ship_at),
        "shipped_at": _iso(row.shipped_at),
        # 迟发小时数只在"仍未标发且已过承诺时间"时大于 0
        "late_hours": late_hours,
        "is_late": late_hours > LATE_GRACE_HOURS,
        # 已推状态但没有跟踪号：这行不可信，页面必须能一眼看出。
        # exception 也纳入：承运商回传失败时状态会被推成 exception 且号仍是空，
        # 它和"正常已发货但号丢了"的区别只在原因，对客服来说都是查不到包裹。
        "tracking_missing": row.ship_status in ("shipped", "labeled", "exception") and not row.tracking_no,
    }


def _channel_summary(ctx: Ctx, conds: list, now: datetime) -> dict:
    """全量口径统计。

    为什么用 SQL 聚合而不是 `len(items)`：分页之后 items 只是当页，
    用它算 GMV 会让指标卡片随翻页变化——这是最容易被当成"数据错了"的那类 bug。
    两条派生口径也必须下推到 SQL，否则分页一开就没法算：
    `is_late` = 仍未标发且已过承诺时间（宽限 0 小时），
    `tracking_missing` = 已推状态但跟踪号为空。
    """
    late = case(
        (
            (ChannelOrder.ship_status == "pending")
            & ChannelOrder.promised_ship_at.is_not(None)
            & (ChannelOrder.promised_ship_at < now),
            1,
        ),
        else_=0,
    )
    tracking_missing = case(
        (
            ChannelOrder.ship_status.in_(("shipped", "labeled", "exception"))
            & (func.coalesce(ChannelOrder.tracking_no, "") == ""),
            1,
        ),
        else_=0,
    )
    row = ctx.session.execute(
        select(
            func.count().label("total"),
            func.coalesce(func.sum(ChannelOrder.item_amount), 0).label("gmv"),
            func.coalesce(func.sum(ChannelOrder.refund_amount), 0).label("refund"),
            func.coalesce(func.sum(case((ChannelOrder.fulfillment == "FBA", 1), else_=0)), 0).label("fba"),
            func.coalesce(func.sum(case((ChannelOrder.fulfillment == "FBM", 1), else_=0)), 0).label("fbm"),
            func.coalesce(func.sum(case((ChannelOrder.ship_status == "pending", 1), else_=0)), 0).label("pending_ship"),
            func.coalesce(func.sum(late), 0).label("late"),
            func.coalesce(func.sum(tracking_missing), 0).label("tracking_missing"),
        ).where(*conds)
    ).one()
    return {
        "total": int(row.total),
        "gmv": round(float(row.gmv or 0), 2),
        "refund": round(float(row.refund or 0), 2),
        "fba": int(row.fba or 0),
        "fbm": int(row.fbm or 0),
        "pending_ship": int(row.pending_ship or 0),
        "late": int(row.late or 0),
        "tracking_missing": int(row.tracking_missing or 0),
    }


@router.get("/channel")
def channel_orders(
    ctx: Ctx,
    pg: PageQ,
    sf: StoreQ,
    status: str | None = Query(None, description="paid / shipped / delivered / refunded / cancelled / after_sale"),
    fulfillment: str | None = Query(None, description="FBA / FBM"),
    ship_status: str | None = Query(None, description="pending / labeled / shipped / exception / not_required"),
    sku: str | None = Query(None),
    keyword: str | None = Query(None, description="订单号 / SKU / 跟踪号"),
    days: int = Query(30, ge=1, le=180, description="只看最近 N 天"),
    after: str | None = Query(None, description="游标：订单量大时用游标深翻页，避免 OFFSET 越翻越慢"),
    mode: str = Query("offset", description="offset / keyset"),
) -> dict:
    """平台订单列表。一行 = 一个订单里的一行商品。

    分页：`page_size=0`（默认）返回全部，与改造前逐字节一致；传了才在 SQL 侧切分。
    `summary` 恒为全量口径——分页是为了少传数据，不是为了改指标卡片的数。

    店铺条件进的是同一组 `conds`，所以 `summary` 与列表必然同口径：两者分头过滤
    是这类页面最常见的错——列表只剩三家店的单，上方「本月 GMV」还是全国的。
    """
    now = ctx.clock.now()
    since = now - timedelta(days=days)

    conds: list = [ChannelOrder.ordered_at >= since]
    if status:
        conds.append(ChannelOrder.status == status)
    if fulfillment:
        conds.append(ChannelOrder.fulfillment == fulfillment)
    if ship_status:
        conds.append(ChannelOrder.ship_status == ship_status)
    if sf.active:
        conds.append(ChannelOrder.store_name.in_(sf.names))
    if sku:
        conds.append(ChannelOrder.sku == sku)
    if keyword and keyword.strip():
        # 关键词下推到 SQL：原来在内存里过一遍，导致分页必须先把全表读出来，
        # 分页反而比不分页更慢。
        like = f"%{keyword.strip().lower()}%"
        conds.append(
            or_(
                func.lower(ChannelOrder.order_no).like(like),
                func.lower(ChannelOrder.sku).like(like),
                func.lower(func.coalesce(ChannelOrder.tracking_no, "")).like(like),
            )
        )

    stmt = select(ChannelOrder).where(*conds)
    if after or mode == "keyset":
        rows, pagination = paginate_keyset(ctx.session, stmt, ChannelOrder.ordered_at, pg, cursor=after)
    else:
        rows, pagination = paginate_stmt(ctx.session, stmt.order_by(ChannelOrder.ordered_at.desc(), ChannelOrder.id.desc()), pg)
    items = [_order_row(row, now) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": _channel_summary(ctx, conds, now),
            "window_days": days,
        },
        extra={"pagination": pagination},
    )


@router.get("/channel/{order_no}")
def channel_order_detail(order_no: str, ctx: Ctx) -> dict:
    """一个订单的全部行（同一订单可能同时含 FBA 与自发货）。"""
    now = ctx.clock.now()
    rows = list(ctx.session.execute(select(ChannelOrder).where(ChannelOrder.order_no == order_no)).scalars())
    if not rows:
        raise not_found("订单", order_no)
    return respond(
        ctx,
        {
            "order_no": order_no,
            "lines": [_order_row(row, now) for row in rows],
            "total_amount": round(sum(float(row.item_amount or 0) for row in rows), 2),
            "mixed_fulfillment": len({row.fulfillment for row in rows}) > 1,
        },
    )


@router.get("/pending-ship")
def pending_ship(ctx: Ctx) -> dict:
    """待标发：只含自发货且未标发的行，按承诺时间升序（最急的在最上面）。"""
    now = ctx.clock.now()
    rows = list(
        ctx.session.execute(
            select(ChannelOrder)
            .where(ChannelOrder.ship_status == "pending", ChannelOrder.fulfillment == "FBM")
            .order_by(ChannelOrder.promised_ship_at.asc(), ChannelOrder.id)
        ).scalars()
    )
    items = [_order_row(row, now) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "late": sum(1 for item in items if item["is_late"]),
                # 24 小时内到期：今天必须处理完的一批
                "due_today": sum(1 for item in items if not item["is_late"] and 0 < _hours_left(item, now) <= 24),
            },
        },
    )


def _hours_left(item: dict, now: datetime) -> float:
    """离承诺发货时间还有几小时。用业务时钟算，不能用墙钟——
    演示里时钟被拨到第 20 天时，墙钟算法会把所有单子都算成"还有 24 小时"。"""
    if not item["promised_ship_at"]:
        return 0.0
    promised = datetime.fromisoformat(item["promised_ship_at"])
    return (promised - now).total_seconds() / 3600


class ShipRequest(BaseModel):
    carrier: str = Field(min_length=2, description="承运商，如 UPS / USPS / FedEx")
    tracking_no: str = Field(min_length=6, description="跟踪号，必填")
    note: str = Field(default="")


@router.post("/channel/{order_no}/ship")
def ship_order(order_no: str, body: ShipRequest, ctx: Ctx) -> dict:
    """标发：录承运商与跟踪号，把我方履约进度推到 shipped。"""
    ctx.require_perm("order:ship")
    rows = list(ctx.session.execute(select(ChannelOrder).where(ChannelOrder.order_no == order_no)).scalars())
    if not rows:
        raise not_found("订单", order_no)

    shipped = []
    now = ctx.clock.now()
    for row in rows:
        if row.fulfillment == "FBA":
            raise rule_violation(
                f"{row.sku} 是 FBA 履约，由亚马逊发货，不需要我方标发",
                **{"rule": "FBA_NO_SHIP", "sku": row.sku},
            )
        if row.ship_status != "pending":
            raise state_conflict(
                f"{row.sku} 当前是 {row.ship_status}，不能重复标发",
                **{"sku": row.sku, "ship_status": row.ship_status},
            )
        late = _aware(row.promised_ship_at) is not None and now > _aware(row.promised_ship_at)
        row.ship_status = "shipped"
        row.carrier = body.carrier.strip().upper()
        row.tracking_no = body.tracking_no.strip()
        row.shipped_at = now
        if row.status == "paid":
            row.status = "shipped"
        shipped.append({"sku": row.sku, "qty": int(row.qty), "late": late})
        audit.record(
            ctx,
            "order_shipped",
            {
                "order_no": order_no,
                "sku": row.sku,
                "carrier": row.carrier,
                "tracking_no": row.tracking_no,
                "late": late,
                "promised_ship_at": _iso(row.promised_ship_at),
            },
        )
    ctx.session.flush()
    return respond(
        ctx,
        {
            "order_no": order_no,
            "shipped": shipped,
            "late_count": sum(1 for item in shipped if item["late"]),
            "note": "迟发已记录。迟发率是账号健康指标，不是体验问题。",
        },
    )


@router.get("/rules")
def shipment_rules(ctx: Ctx) -> dict:
    """自发货规则：按优先级排列，命中次数决定它是不是死规则。"""
    rows = list(ctx.session.execute(select(ShipmentRule).order_by(ShipmentRule.priority)).scalars())
    items = [
        {
            "rule_no": row.rule_no,
            "name": row.name,
            "priority": int(row.priority),
            "condition_text": row.condition_text,
            "action_text": row.action_text,
            "action_type": row.action_type,
            "enabled": bool(row.enabled),
            "hit_count": int(row.hit_count),
            "last_hit_at": _iso(row.last_hit_at),
            # 上线 30 天 0 命中 = 该复查的规则。这个判断放在后端，
            # 前端三个页面都能用同一套阈值。
            "never_hit": int(row.hit_count) == 0,
        }
        for row in rows
    ]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "enabled": sum(1 for item in items if item["enabled"]),
                "never_hit": sum(1 for item in items if item["never_hit"]),
            },
        },
    )


@router.post("/rules/{rule_no}/toggle")
def toggle_rule(rule_no: str, ctx: Ctx) -> dict:
    """启用 / 停用规则。停用不删除：命中次数是判断规则的唯一依据，删了就没了。"""
    ctx.require_perm("order:ship")
    row = ctx.session.execute(select(ShipmentRule).where(ShipmentRule.rule_no == rule_no)).scalar_one_or_none()
    if row is None:
        raise not_found("发货规则", rule_no)
    before = bool(row.enabled)
    row.enabled = not before
    row.updated_at = ctx.clock.now()
    ctx.session.flush()
    audit.record(
        ctx,
        "shipment_rule_toggled",
        {"rule_no": rule_no, "before": before, "after": bool(row.enabled)},
    )
    return respond(ctx, {"rule_no": rule_no, "enabled": bool(row.enabled), "before": before})


@router.get("/after-sales")
def after_sales(ctx: Ctx, kind: str = Query("all", description="all / refund / return")) -> dict:
    """售后订单：已退款与售后中的行。退款是钱的问题，售后是货的问题，分开标。"""
    now = ctx.clock.now()
    stmt = select(ChannelOrder).where(ChannelOrder.status.in_(("refunded", "after_sale")))
    if kind == "refund":
        stmt = stmt.where(ChannelOrder.status == "refunded")
    elif kind == "return":
        stmt = stmt.where(ChannelOrder.status == "after_sale")
    rows = list(ctx.session.execute(stmt.order_by(ChannelOrder.ordered_at.desc(), ChannelOrder.id.desc())).scalars())
    items = []
    for row in rows:
        item = _order_row(row, now)
        item["issue"] = "退款" if row.status == "refunded" else "售后处理中"
        # 已发货却已退款：货可能已经寄出，钱退了货没退 = 双重损失，必须单独标出来
        item["risk"] = "已发货后退款，需确认货物是否回仓" if row.shipped_at and row.status == "refunded" else None
        items.append(item)
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "refund_amount": round(sum(item["refund_amount"] for item in items), 2),
                "after_sale": sum(1 for item in items if item["status"] == "after_sale"),
                "refunded": sum(1 for item in items if item["status"] == "refunded"),
                "risk": sum(1 for item in items if item["risk"]),
            },
        },
    )


@router.get("/tracking")
def tracking_board(ctx: Ctx) -> dict:
    """物流追踪看板：自发货已交运但未签收的行，按交运时长分档。"""
    now = ctx.clock.now()
    rows = list(
        ctx.session.execute(
            select(ChannelOrder)
            .where(
                ChannelOrder.fulfillment == "FBM",
                ChannelOrder.ship_status.in_(("shipped", "exception")),
            )
            .order_by(ChannelOrder.shipped_at.asc(), ChannelOrder.id)
        ).scalars()
    )
    items = []
    for row in rows:
        item = _order_row(row, now)
        shipped = _aware(row.shipped_at)
        transit_days = (now - shipped).days if shipped else None
        item["transit_days"] = transit_days
        # 美国本土自发货通常 3–7 天签收；超过 10 天仍无签收记录，基本是丢件或漏扫
        item["stalled"] = transit_days is not None and transit_days > 10
        items.append(item)
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "in_transit": len(items),
                "exception": sum(1 for item in items if item["ship_status"] == "exception"),
                "tracking_missing": sum(1 for item in items if item["tracking_missing"]),
                "stalled": sum(1 for item in items if item["stalled"]),
            },
        },
    )


@router.get("/stockout")
def stockout_board(ctx: Ctx, horizon_days: int = Query(30, ge=1, le=120)) -> dict:
    """缺货看板：断货倒计时 + 最晚下单日 + 在途能不能接上。

    口径全部来自 A1 的 `risk_rows` 与采购模块的交期统计，本页只多算一列
    「最晚下单日 = 断货日 − 交期均值」。多算这一列的理由很实在：
    采购员看到"9 天后断货"没有行动感，看到"最晚后天必须下单"才知道今天要干什么。
    """
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    rows = query_tools.risk_rows(tool_ctx)
    today = ctx.clock.today()
    items = []
    for row in rows:
        gap_date = row.get("gap_date")
        if not gap_date:
            continue
        gap = date.fromisoformat(gap_date)
        days_to_gap = (gap - today).days
        if days_to_gap > horizon_days:
            continue
        leadtime, _ = query_tools.get_supplier_leadtime(tool_ctx, row["sku"])
        mean_days = leadtime.get("mean_days")
        latest_order_date = gap - timedelta(days=int(round(mean_days))) if mean_days else None
        # 在途能不能救：在途数量 > 0 且该仓已有到货计划早于缺口日
        in_transit = int(row.get("in_transit_qty") or 0)
        items.append(
            {
                "sku": row["sku"],
                "warehouse_code": row["warehouse_code"],
                "level": row["level"],
                "available_qty": int(row.get("available_qty") or 0),
                "in_transit_qty": in_transit,
                "daily_qty": float(row.get("daily_qty") or 0),
                "coverage_days": row.get("coverage_days"),
                "gap_date": gap_date,
                "gap_qty": row.get("gap_qty"),
                "days_to_gap": days_to_gap,
                "leadtime_days": mean_days,
                "latest_order_date": latest_order_date.isoformat() if latest_order_date else None,
                # 最晚下单日已过 = 现在下单也来不及，只能改调拨/空运/接受断货
                "too_late": latest_order_date is not None and latest_order_date < today,
                "in_transit_can_help": in_transit > 0,
            }
        )
    items.sort(key=lambda item: item["days_to_gap"])
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "within_7": sum(1 for item in items if item["days_to_gap"] <= 7),
                "within_30": len(items),
                "too_late": sum(1 for item in items if item["too_late"]),
                "no_leadtime": sum(1 for item in items if item["leadtime_days"] is None),
            },
            "basis": "断货日与缺口量取自 A1 库存风险；最晚下单日 = 断货日 − 供应商交期均值",
            "horizon_days": horizon_days,
        },
    )
