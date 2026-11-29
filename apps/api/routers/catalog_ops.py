"""商品管理：Listing / 刊登 / A+ / 调价队列 / 库存同步 / FBA 费差异。

对应领星式菜单的「商品管理」组。这一组在商业 ERP 里通常是**最像 CRUD 的一组**，
本项目刻意在两处不按 CRUD 做：

1. **改价必须先申请，不能在列表里直接改。** 价格是多来源的（跟价、清货、促销），
   直接改字段等于"最后保存的人赢"，输的那一方收不到任何通知。所以有
   `price_change_task` 这张表，`listing.price` 只在 `apply` 时被写一次，
   且写之前要重新比对当前价——审批期间别人改过，这次调价就作废重提。
2. **同步动作诚实标注来源。** 本系统没有接亚马逊 SP-API，`/sync` 做的是
   "记录一次人工采集"（把 `synced_at` 推进、写运营日志），不是把平台库存拉回来。
   响应里 `source="manual"`，页面上也照实显示——假装同步过比不同步更危险，
   因为补货建议会拿着假新鲜的数字去算净需求。

上架还有一条硬约束：**库存可用为 0 时不允许上架**。允许上架的结果是客户能下单、
我们发不出货，直接换来一笔迟发记录；而迟发率是账号健康指标，不是体验问题。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, StoreQ, require_any
from apps.api.envelope import respond
from core.db.models import (
    Batch,
    BatchSegment,
    FbaClaim,
    FbaShipment,
    FbaShipmentLine,
    Listing,
    OpsLog,
    PriceChangeTask,
)
from core.db.sequence import next_code
from core.errors import invalid_argument, not_found, rule_violation, state_conflict
from core.ids import ulid

router = APIRouter(
    prefix="/catalog-ops", tags=["catalog-ops"], dependencies=[Depends(require_any("listing:read"))]
)

# 降幅超过这个比例时必须给出具体原因码（清货 / 促销），不能选 manual。
# 30% 是运营实践里的经验线：超过它基本意味着"这批货不打算按原价卖了"，
# 而不是"跟一下竞品"。用 manual 混过去，等于把清货决策伪装成日常调价。
DEEP_CUT_RATIO = Decimal("0.30")
DEEP_CUT_REASONS = {"clearance", "promo"}


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _money(value: Decimal | None) -> float:
    return float(value or 0)


def _available_qty(session, sku: str) -> int:
    """某 SKU 全仓可用量（按批次分段累计）。

    不用 `inventory_snapshot_line` 的原因：快照是某一天的切片，页面在两次快照之间
    打开时会拿到过期数；而"能不能上架"必须看此刻的账。批次分段是实时账。
    """
    total = session.execute(
        select(func.coalesce(func.sum(BatchSegment.qty), 0)).where(
            BatchSegment.sku == sku, BatchSegment.sellable_status == "available"
        )
    ).scalar()
    return int(total or 0)


def _listing_brief(row: Listing) -> dict:
    return {
        "listing_no": row.listing_no,
        "sku": row.sku,
        "store_name": row.store_name,
        "marketplace": row.marketplace,
        "msku": row.msku,
        "asin": row.asin,
        "title": row.title_en,
        "price": _money(row.price),
        "currency": row.currency,
        "status": row.status,
        "a_plus_status": row.a_plus_status or "none",
        "description_status": row.description_status or "none",
        "sync_status": row.sync_status or "idle",
        "synced_at": _iso(row.synced_at),
        "online_at": _iso(row.online_at),
        "last_price_change_at": _iso(row.last_price_change_at),
    }


@router.get("/listings")
def listings(
    ctx: Ctx,
    sf: StoreQ,
    status: str | None = Query(None, description="live / paused / draft / delisted"),
    keyword: str | None = Query(None, description="SKU / ASIN / MSKU / 标题模糊匹配"),
) -> dict:
    """商品与 Listing 列表：一行 = 一个 SKU 在一个店铺的一次上架。

    `store` 由顶栏切换器注入（见 `deps.get_store_filter`），值可以是店铺编号或名字。
    过滤放在 SQL 侧：`summary` 里的计数就是"这家店"的口径，与列表严格一致——
    过滤放内存里而 summary 忘了改，顶栏切到单店后上方卡片还是全店数，这种不一致
    比数据本身错了更让人不敢相信页面。
    """
    stmt = select(Listing).order_by(Listing.sku)
    if status:
        stmt = stmt.where(Listing.status == status)
    if sf.active:
        stmt = stmt.where(Listing.store_name.in_(sf.names))
    rows = list(ctx.session.execute(stmt).scalars())
    if keyword:
        needle = keyword.strip().upper()
        rows = [
            row
            for row in rows
            if needle in row.sku.upper()
            or needle in (row.asin or "").upper()
            or needle in (row.msku or "").upper()
            or needle in (row.title_en or "").upper()
        ]

    items = []
    for row in rows:
        item = _listing_brief(row)
        item["available_qty"] = _available_qty(ctx.session, row.sku)
        # 上架前提：有货。这里把判断结果直接给前端，避免"按钮可点、点了报错"。
        item["can_go_live"] = item["available_qty"] > 0
        items.append(item)

    summary = {
        "total": len(items),
        "live": sum(1 for item in items if item["status"] == "live"),
        "paused": sum(1 for item in items if item["status"] == "paused"),
        "draft": sum(1 for item in items if item["status"] == "draft"),
        # 「页面待修」= A+ 被驳回或描述为草稿。这是运营每天真正要动手的那一堆。
        "needs_attention": sum(
            1
            for item in items
            if item["a_plus_status"] in ("rejected", "draft") or item["description_status"] == "draft"
        ),
        # 同步滞后：超过 3 天没采集过的 listing，其库存数字不可用于补货判断
        "stale_sync": sum(1 for item in items if item["sync_status"] in ("stale", "failed")),
    }
    return respond(ctx, {"items": items, "summary": summary})


@router.get("/publish-board")
def publish_board(ctx: Ctx) -> dict:
    """刊登管理：按"能不能卖"分组，而不是按状态字段平铺。

    运营打开这一页要回答的是"哪些品今天上不了线、卡在哪一步"，所以分四组：
    可发布（草稿且已有 A+）、待补内容（缺 A+/描述）、已暂停（缺货或违规）、在售。
    """
    rows = list(ctx.session.execute(select(Listing).order_by(Listing.sku)).scalars())
    groups: dict[str, list[dict]] = {"ready": [], "content_missing": [], "paused": [], "live": []}
    for row in rows:
        item = _listing_brief(row)
        item["available_qty"] = _available_qty(ctx.session, row.sku)
        # 内容是否齐备是**跨组**的属性，不是分组依据：在售但 A+ 被驳回是最常见的组合
        # （listing 先上线，A+ 后审核失败）。如果按"在售"直接归入 live 组，
        # 这一批需要人动手的品就会消失在绿色区域里。
        item["needs_content"] = row.a_plus_status in ("rejected", "none", "draft") or row.description_status != "live"
        content_ok = not item["needs_content"]
        if row.status == "live":
            groups["live"].append(item)
        elif row.status == "paused":
            groups["paused"].append(item)
        elif content_ok:
            groups["ready"].append(item)
        else:
            groups["content_missing"].append(item)

    all_items = [item for items in groups.values() for item in items]
    return respond(
        ctx,
        {
            "groups": groups,
            "summary": {
                "ready": len(groups["ready"]),
                "content_missing": len(groups["content_missing"]),
                "paused": len(groups["paused"]),
                "live": len(groups["live"]),
                # 这一项才是运营今天真正要动手的数量，与分组无关
                "needs_content": sum(1 for item in all_items if item["needs_content"]),
            },
        },
    )


class StatusRequest(BaseModel):
    status: str = Field(description="live / paused")
    reason: str = Field(default="", description="下架原因，暂停时至少 4 个字")


@router.post("/listings/{listing_no}/status")
def change_listing_status(listing_no: str, body: StatusRequest, ctx: Ctx) -> dict:
    """上架 / 暂停。上架要求有可用库存，暂停要求写原因。"""
    ctx.require_perm("listing:write")
    row = ctx.session.execute(select(Listing).where(Listing.listing_no == listing_no)).scalar_one_or_none()
    if row is None:
        raise not_found("Listing", listing_no)
    if body.status not in ("live", "paused"):
        raise invalid_argument("状态只能是 live 或 paused", **{"status": body.status})
    if body.status == row.status:
        raise state_conflict(f"{row.sku} 已经是 {body.status} 状态", **{"status": row.status})

    available = _available_qty(ctx.session, row.sku)
    if body.status == "live" and available <= 0:
        raise rule_violation(
            f"{row.sku} 当前可用库存为 0，上架会让客户下单后发不出货",
            **{"rule": "NO_STOCK", "available_qty": available},
        )
    if body.status == "paused" and len(body.reason.strip()) < 4:
        raise invalid_argument("下架必须写原因，至少 4 个字", **{"field": "reason"})

    before = row.status
    row.status = body.status
    if body.status == "live":
        row.online_at = ctx.clock.now()
    ctx.session.flush()

    audit.record(
        ctx,
        "listing_status_changed",
        {
            "listing_no": row.listing_no,
            "sku": row.sku,
            "before": before,
            "after": row.status,
            "reason": body.reason,
            "available_qty": available,
        },
    )
    return respond(ctx, {"listing": _listing_brief(row), "before": before})


class APlusRequest(BaseModel):
    note: str = Field(default="", description="本次提交改了什么")


@router.post("/listings/{listing_no}/a-plus")
def submit_a_plus(listing_no: str, body: APlusRequest, ctx: Ctx) -> dict:
    """提交 A+ 图文。被驳回的可以重提，提交后进入 draft 等平台审核。"""
    ctx.require_perm("listing:write")
    row = ctx.session.execute(select(Listing).where(Listing.listing_no == listing_no)).scalar_one_or_none()
    if row is None:
        raise not_found("Listing", listing_no)
    if row.a_plus_status == "live":
        raise state_conflict("A+ 已在线，无需重复提交", **{"a_plus_status": row.a_plus_status})
    if row.a_plus_status == "draft":
        raise state_conflict("A+ 正在平台审核中，请等结果", **{"a_plus_status": row.a_plus_status})

    before = row.a_plus_status or "none"
    row.a_plus_status = "draft"
    ctx.session.flush()
    audit.record(
        ctx,
        "a_plus_submitted",
        {"listing_no": row.listing_no, "sku": row.sku, "before": before, "note": body.note},
    )
    return respond(
        ctx,
        {
            "listing": _listing_brief(row),
            "note": "已提交，平台审核通常 24–72 小时。审核结果需人工回填，本系统不轮询平台接口。",
        },
    )


@router.post("/listings/{listing_no}/sync")
def sync_listing(listing_no: str, ctx: Ctx) -> dict:
    """记录一次库存采集。

    诚实说明：这里**不会**真的从平台拉数（未接 SP-API）。它把 `synced_at` 推进到
    "此刻"、清掉 stale 标记，并在运营日志里留一条"谁在什么时候采的"。
    页面据此显示"数据截至 X"，补货判断据此决定要不要提醒重新采集。
    """
    ctx.require_perm("listing:write")
    row = ctx.session.execute(select(Listing).where(Listing.listing_no == listing_no)).scalar_one_or_none()
    if row is None:
        raise not_found("Listing", listing_no)

    before = row.sync_status or "idle"
    now = ctx.clock.now()
    row.sync_status = "idle"
    row.synced_at = now
    ctx.session.add(
        OpsLog(
            id=ulid(),
            actor=ctx.actor,
            object_type="listing",
            object_ref=row.sku,
            action="stock_synced",
            summary=f"{row.sku} @ {row.store_name} 完成一次库存采集（人工触发）",
            detail={"listing_no": row.listing_no, "before": before},
            created_at=now,
        )
    )
    ctx.session.flush()
    audit.record(
        ctx,
        "stock_synced",
        {"listing_no": row.listing_no, "sku": row.sku, "before_status": before, "source": "manual"},
    )
    return respond(
        ctx,
        {
            "listing": _listing_brief(row),
            "source": "manual",
            "note": "已记录采集时间。本系统未接平台库存接口，数字仍需人工回填。",
        },
    )


@router.get("/price-tasks")
def price_tasks(ctx: Ctx, sf: StoreQ, status: str | None = Query(None), sku: str | None = Query(None)) -> dict:
    """调价队列：申请 → 审批 → 生效，三步分开。"""
    stmt = select(PriceChangeTask).order_by(PriceChangeTask.created_at.desc(), PriceChangeTask.id.desc())
    if status:
        stmt = stmt.where(PriceChangeTask.status == status)
    if sku:
        stmt = stmt.where(PriceChangeTask.sku == sku)
    if sf.active:
        stmt = stmt.where(PriceChangeTask.store_name.in_(sf.names))
    rows = list(ctx.session.execute(stmt).scalars())
    items = []
    for row in rows:
        delta = float(row.target_price) - float(row.current_price)
        items.append(
            {
                "task_no": row.task_no,
                "sku": row.sku,
                "store_name": row.store_name,
                "market": row.market,
                "current_price": _money(row.current_price),
                "target_price": _money(row.target_price),
                "delta": round(delta, 4),
                # 涨跌幅用当前价做分母：目标价作分母会把 -50% 算成 -100%，方向对但数错
                "change_pct": round(delta / float(row.current_price) * 100, 2) if row.current_price else None,
                "currency": row.currency,
                "reason_code": row.reason_code,
                "reason_text": row.reason_text,
                "status": row.status,
                "requested_by": row.requested_by,
                "decided_by": row.decided_by,
                "decided_at": _iso(row.decided_at),
                "effective_at": _iso(row.effective_at),
                "created_at": _iso(row.created_at),
            }
        )
    summary = {
        "total": len(items),
        "pending": sum(1 for item in items if item["status"] == "pending"),
        "approved": sum(1 for item in items if item["status"] == "approved"),
        "applied": sum(1 for item in items if item["status"] == "applied"),
        "rejected": sum(1 for item in items if item["status"] == "rejected"),
        "expired": sum(1 for item in items if item["status"] == "expired"),
    }
    return respond(ctx, {"items": items, "summary": summary})


class PriceTaskRequest(BaseModel):
    sku: str
    target_price: float = Field(gt=0)
    reason_code: str = Field(default="manual", description="price_war / clearance / promo / cost_up / manual")
    reason_text: str = Field(default="", description="为什么调，至少 4 个字")
    store_name: str | None = None


@router.post("/price-tasks")
def create_price_task(body: PriceTaskRequest, ctx: Ctx) -> dict:
    """新建调价申请。不直接改 listing.price。"""
    ctx.require_perm("listing:write")
    stmt = select(Listing).where(Listing.sku == body.sku)
    if body.store_name:
        stmt = stmt.where(Listing.store_name == body.store_name)
    listing = ctx.session.execute(stmt.limit(1)).scalar_one_or_none()
    if listing is None:
        raise invalid_argument(f"{body.sku} 没有在架 Listing，无法调价", sku=body.sku)

    if len(body.reason_text.strip()) < 4:
        raise invalid_argument("调价原因至少 4 个字，「跟价」这种等于没写", **{"field": "reason_text"})

    target = Decimal(str(body.target_price)).quantize(Decimal("0.0001"))
    if target == listing.price:
        raise rule_violation("目标价与当前价相同，无需调价", **{"rule": "NO_CHANGE", "price": _money(listing.price)})

    cut_ratio = (Decimal(listing.price) - target) / Decimal(listing.price) if listing.price else Decimal(0)
    if cut_ratio > DEEP_CUT_RATIO and body.reason_code not in DEEP_CUT_REASONS:
        raise rule_violation(
            f"降幅 {cut_ratio * 100:.1f}% 超过 {DEEP_CUT_RATIO * 100:.0f}%，原因码必须是清货或促销"
            "——把清货伪装成日常跟价，毛利会在月底才暴露",
            **{"rule": "DEEP_CUT", "cut_pct": round(float(cut_ratio) * 100, 2), "allowed": sorted(DEEP_CUT_REASONS)},
        )

    now = ctx.clock.now()
    task = PriceChangeTask(
        id=ulid(),
        task_no=next_code(ctx.session, "price_change_task", prefix="PC", middle=ctx.clock.today().strftime("%y%m")),
        sku=listing.sku,
        store_name=listing.store_name,
        market=listing.marketplace,
        current_price=listing.price,
        target_price=target,
        currency=listing.currency,
        reason_code=body.reason_code,
        reason_text=body.reason_text.strip(),
        status="pending",
        requested_by=ctx.actor,
        created_at=now,
    )
    ctx.session.add(task)
    ctx.session.flush()
    audit.record(
        ctx,
        "price_task_created",
        {
            "task_no": task.task_no,
            "sku": task.sku,
            "current_price": str(listing.price),
            "target_price": str(target),
            "reason_code": body.reason_code,
        },
    )
    return respond(
        ctx,
        {
            "task_no": task.task_no,
            "status": task.status,
            "current_price": _money(listing.price),
            "target_price": _money(target),
            "change_pct": round((float(target) - float(listing.price)) / float(listing.price) * 100, 2),
        },
    )


class DecideRequest(BaseModel):
    decision: str = Field(description="approve / reject")
    reason: str = Field(default="", description="驳回必须写原因，至少 4 个字")


@router.post("/price-tasks/{task_no}/decide")
def decide_price_task(task_no: str, body: DecideRequest, ctx: Ctx) -> dict:
    """审批调价申请。制单人与审批人不能是同一个账号。"""
    ctx.require_perm("listing:write")
    task = ctx.session.execute(select(PriceChangeTask).where(PriceChangeTask.task_no == task_no)).scalar_one_or_none()
    if task is None:
        raise not_found("调价申请", task_no)
    if task.status != "pending":
        raise state_conflict(f"该申请已是 {task.status} 状态，不能重复决策", **{"status": task.status})
    if task.requested_by == ctx.actor:
        raise rule_violation("不能审批自己提交的调价申请", **{"rule": "SELF_APPROVAL", "requested_by": task.requested_by})
    if body.decision not in ("approve", "reject"):
        raise invalid_argument("decision 只能是 approve 或 reject", **{"decision": body.decision})
    if body.decision == "reject" and len(body.reason.strip()) < 4:
        raise invalid_argument("驳回必须写原因，至少 4 个字", **{"field": "reason"})

    now = ctx.clock.now()
    task.status = "approved" if body.decision == "approve" else "rejected"
    task.decided_by = ctx.actor
    task.decided_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "price_task_decided",
        {"task_no": task.task_no, "decision": body.decision, "reason": body.reason},
    )
    return respond(ctx, {"task_no": task.task_no, "status": task.status, "decided_by": task.decided_by})


@router.post("/price-tasks/{task_no}/apply")
def apply_price_task(task_no: str, ctx: Ctx) -> dict:
    """把已批准的价格写回 Listing。

    写之前重新比对 `current_price`：审批期间如果别人改过价（促销生效、另一个申请生效），
    这次调价的依据已经不成立，必须拒绝并让人重提。这不是防并发的小技巧，
    而是"审批批的是一个具体数字，不是一次改价许可"。
    """
    ctx.require_perm("listing:write")
    task = ctx.session.execute(select(PriceChangeTask).where(PriceChangeTask.task_no == task_no)).scalar_one_or_none()
    if task is None:
        raise not_found("调价申请", task_no)
    if task.status != "approved":
        raise state_conflict(
            f"只有已批准的申请能生效，当前是 {task.status}",
            **{"status": task.status},
        )
    listing = ctx.session.execute(
        select(Listing).where(Listing.sku == task.sku, Listing.store_name == task.store_name)
    ).scalar_one_or_none()
    if listing is None:
        raise state_conflict(f"{task.sku} 的 Listing 已不存在", sku=task.sku)
    if Decimal(listing.price) != Decimal(task.current_price):
        raise state_conflict(
            f"审批后价格已变动（{listing.price} ≠ 申请时的 {task.current_price}），本次调价作废，请重新申请",
            **{"rule": "PRICE_STALE", "now": _money(listing.price), "expected": _money(task.current_price)},
        )

    now = ctx.clock.now()
    before = listing.price
    listing.price = task.target_price
    listing.last_price_change_at = now
    task.status = "applied"
    task.effective_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "price_task_applied",
        {
            "task_no": task.task_no,
            "sku": task.sku,
            "store_name": task.store_name,
            "before": str(before),
            "after": str(task.target_price),
        },
    )
    return respond(
        ctx,
        {
            "task_no": task.task_no,
            "status": task.status,
            "before_price": _money(before),
            "after_price": _money(task.target_price),
            "effective_at": _iso(now),
        },
    )


@router.get("/fba-fee-diff")
def fba_fee_diff(ctx: Ctx) -> dict:
    """FBA 接收差异 → 货值损失 → 索赔窗口。

    这一页回答的是"发出去的货，平台少认了多少，这块钱还能不能要回来"。
    金额用批次成本算，不用售价：售价里含毛利，按售价计会把损失放大 2–3 倍，
    而索赔时亚马逊只认货值。
    """
    lines = list(ctx.session.execute(select(FbaShipmentLine)).scalars())
    shipment_ids = {line.shipment_id for line in lines}
    shipments = {
        row.id: row
        for row in ctx.session.execute(select(FbaShipment).where(FbaShipment.id.in_(shipment_ids))).scalars()
    } if shipment_ids else {}
    claims = {
        row.shipment_id: row
        for row in ctx.session.execute(select(FbaClaim).where(FbaClaim.shipment_id.in_(shipment_ids))).scalars()
    } if shipment_ids else {}

    def unit_cost(sku: str) -> Decimal:
        value = ctx.session.execute(
            select(Batch.unit_cost).where(Batch.sku == sku).order_by(Batch.first_received_at.desc(), Batch.id.desc()).limit(1)
        ).scalar()
        return Decimal(value or 0)

    today = ctx.clock.today()
    items = []
    total_short = 0
    total_loss = Decimal(0)
    for line in lines:
        short = int(line.qty_shipped) - int(line.qty_received)
        if short <= 0:
            continue
        cost = unit_cost(line.sku)
        loss = (cost * short).quantize(Decimal("0.01"))
        shipment = shipments.get(line.shipment_id)
        claim = claims.get(line.shipment_id)
        days_left = (claim.window_end - today).days if claim else None
        total_short += short
        total_loss += loss
        items.append(
            {
                "shipment_no": shipment.shipment_no if shipment else None,
                "sku": line.sku,
                "title": line.product_title,
                "qty_shipped": int(line.qty_shipped),
                "qty_received": int(line.qty_received),
                "qty_short": short,
                "unit_cost": _money(cost),
                "loss_usd": _money(loss),
                "claim_no": claim.claim_no if claim else None,
                "claim_status": claim.status if claim else "none",
                "window_end": claim.window_end.isoformat() if claim else None,
                "days_left": days_left,
                # 没开索赔且窗口在 30 天内 = 这块钱快要静默丢掉
                "urgent": (claim is None) or (days_left is not None and days_left <= 30),
            }
        )
    items.sort(key=lambda item: (item["days_left"] if item["days_left"] is not None else 999))
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "line_count": len(items),
                "total_short_qty": total_short,
                "total_loss_usd": _money(total_loss),
                "urgent_count": sum(1 for item in items if item["urgent"]),
                "no_claim_count": sum(1 for item in items if item["claim_status"] == "none"),
            },
            "basis": "短收数 = 实发 − 平台接收；货值按最新批次成本计，不含毛利与头程",
        },
    )
