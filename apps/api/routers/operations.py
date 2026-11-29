"""运营部：促销方案、页面健康、清货候选。

运营的核心不是"有没有一个促销列表"，而是三个判断：
这个 SKU 现在能不能推、推了会不会断货、这个页面对得起它的库存吗。
所以 `/listing-health` 把所有已知信号（断货风险、库龄、退货率、Listing 状态）
汇到一个可解释的健康分上，而不是让运营自己去四个页面里拼图。

`promotion_plan` 表本来就存在（A3 库龄 Agent 会读它判断"这批货有没有促销承接"），
这里的写入接口让运营能真正往这张表里放东西——之前它是只读的种子数据，
Agent 读到的"无促销计划"永远为真，库龄建议因此缺了半条腿。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import Batch, ProductMapping, PromotionPlan, ReturnCase
from core.errors import invalid_argument, not_found, rule_violation, state_conflict
from core.ids import ulid
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/operations", tags=["operations"], dependencies=[Depends(require_any("promotion:read", "listing:read"))]
)

STATUS_FLOW = {
    "planned": {"active", "cancelled"},
    "active": {"ended", "cancelled"},
    # `running` 是数据集里的历史写法，语义等同 active。不认它，这些方案
    # 永远结束不了，会在"进行中"列表里挂到天荒地老。
    "running": {"ended", "cancelled", "active"},
    "ended": set(),
    "cancelled": set(),
}
# 统计"进行中"时必须把 running 一起算：否则表格里两条绿标、KPI 写着 1 个，
# 评审第一眼就会问"到底几个在跑"。
ACTIVE_STATES = ("active", "running")
STATUS_LABELS = {
    "planned": "待启动",
    "active": "进行中",
    "running": "进行中",
    "ended": "已结束",
    "cancelled": "已取消",
}


class PromotionRequest(BaseModel):
    sku: str
    start_date: date
    end_date: date
    uplift_ratio: Decimal = Field(default=Decimal("1.2"), ge=Decimal("1.0"), le=Decimal("3.0"))
    marketplace: str = "US"
    note: str = ""


class StatusRequest(BaseModel):
    status: str
    reason: str = ""


def _sku_signal(ctx: Ctx, sku: str) -> dict:
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    demand, _ = query_tools.get_demand_signal(tool_ctx, sku)
    position, _ = query_tools.get_inventory_position(tool_ctx, sku)
    listing, _ = query_tools.get_listing_status(tool_ctx, sku)
    reasons, _ = query_tools.get_return_reasons(tool_ctx, sku, days=30)
    return {"demand": demand, "position": position, "listing": listing, "reasons": reasons}


@router.get("/promotions")
def promotions(ctx: Ctx, status: str | None = None) -> dict:
    """促销方案列表。让利按成本口径测算，不含毛利——没有售价数据就不编售价。"""
    ctx.require("read")
    stmt = select(PromotionPlan).order_by(PromotionPlan.start_date.desc(), PromotionPlan.id.desc())
    if status:
        stmt = stmt.where(PromotionPlan.status == status)
    rows = ctx.session.execute(stmt).scalars().all()
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    today = ctx.clock.today()
    items = []
    for row in rows:
        cost_row = ctx.session.execute(
            select(Batch.unit_cost).where(Batch.sku == row.sku).order_by(Batch.first_received_at.desc(), Batch.id.desc()).limit(1)
        ).first()
        unit_cost = Decimal(str(cost_row[0] or 0)) if cost_row else Decimal("0")
        demand, _ = query_tools.get_demand_signal(tool_ctx, row.sku)
        position, _ = query_tools.get_inventory_position(tool_ctx, row.sku)
        days = (row.end_date - row.start_date).days + 1
        base_qty = float(demand.get("daily_qty") or 0) * days
        incremental = base_qty * (float(row.uplift_ratio) - 1)
        # 增量件数不能超过可售库存：乘出来的量超过了，说明方案本身就落不了地。
        capped = min(incremental, float(position.get("available_qty") or 0))
        items.append(
            {
                "plan_id": row.id,
                "sku": row.sku,
                "marketplace": row.marketplace,
                "start_date": row.start_date.isoformat(),
                "end_date": row.end_date.isoformat(),
                "days": days,
                "status": row.status,
                "status_label": STATUS_LABELS.get(row.status, row.status),
                "uplift_ratio": float(row.uplift_ratio),
                "daily_qty": demand.get("daily_qty"),
                "available_qty": position.get("available_qty"),
                "coverage_days": round(float(position.get("available_qty") or 0) / float(demand.get("daily_qty") or 1), 1)
                if demand.get("daily_qty")
                else None,
                "incremental_qty": int(round(capped)),
                "incremental_amount": {"amount": f"{unit_cost * Decimal(int(round(capped))):.4f}", "currency": "USD"},
                "risk": "断货风险：促销期销量提升会压缩覆盖天数"
                if demand.get("daily_qty") and position.get("available_qty") is not None
                and float(position.get("available_qty")) / float(demand.get("daily_qty") or 1) < days * float(row.uplift_ratio)
                else None,
                "is_current": row.start_date <= today <= row.end_date,
                "note": row.source_system,
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "active": len([item for item in items if item["status"] in ACTIVE_STATES]),
                "planned": len([item for item in items if item["status"] == "planned"]),
                "current": len([item for item in items if item["is_current"]]),
            },
        },
    )


@router.post("/promotions")
def create_promotion(ctx: Ctx, payload: PromotionRequest) -> dict:
    """新建促销方案。

    两条硬约束，都不给"强制"开关：
    1. 不可售库存不能靠促销出货——那是清货/报废的路径，不是促销；
    2. 促销期超过当前可售能支撑的天数时拒绝：放行等于批准一个必然断货的方案。
    """
    ctx.require("draft")
    ctx.require_perm("promotion:draft")
    if payload.end_date < payload.start_date:
        raise invalid_argument("结束日期不能早于开始日期", start=payload.start_date.isoformat(), end=payload.end_date.isoformat())
    if (payload.end_date - payload.start_date).days > 60:
        raise invalid_argument("单次促销不得超过 60 天，长期折扣请拆成多期", days=(payload.end_date - payload.start_date).days)

    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    position, _ = query_tools.get_inventory_position(tool_ctx, payload.sku)
    if not position.get("batch_count"):
        raise not_found("SKU", payload.sku)
    available = int(position.get("available_qty") or 0)
    unsellable = int(position.get("unsellable_qty") or 0)
    if available <= 0:
        raise rule_violation(
            "该 SKU 没有可售库存，不能进入促销池",
            rule="AGING-UNSELLABLE-PROMO",
            sku=payload.sku,
            available_qty=available,
            unsellable_qty=unsellable,
        )
    demand, _ = query_tools.get_demand_signal(tool_ctx, payload.sku)
    days = (payload.end_date - payload.start_date).days + 1
    needed = float(demand.get("daily_qty") or 0) * days * float(payload.uplift_ratio)
    if needed > available:
        raise rule_violation(
            f"促销期预计出货 {needed:.0f} 件，超过可售 {available} 件，方案不可行",
            rule="PROMO-STOCK",
            needed=round(needed, 1),
            available_qty=available,
            suggestion="缩短促销期、下调提升系数，或先补货再排期",
        )

    plan = PromotionPlan(
        id=ulid(),
        sku=payload.sku,
        marketplace=payload.marketplace,
        start_date=payload.start_date,
        end_date=payload.end_date,
        uplift_ratio=payload.uplift_ratio,
        status="planned",
        source_system=f"ops:{ctx.actor}",
        created_at=ctx.clock.now(),
    )
    ctx.session.add(plan)
    ctx.session.flush()
    return respond(
        ctx,
        {
            "plan_id": plan.id,
            "sku": plan.sku,
            "status": plan.status,
            "start_date": plan.start_date.isoformat(),
            "end_date": plan.end_date.isoformat(),
            "uplift_ratio": float(plan.uplift_ratio),
            "expected_qty": round(needed, 1),
            "available_qty": available,
            "note": payload.note or "方案已建，启动前请确认补货在途",
        },
    )


@router.post("/promotions/{plan_id}/status")
def set_status(ctx: Ctx, plan_id: str, payload: StatusRequest) -> dict:
    ctx.require("draft")
    ctx.require_perm("promotion:draft")
    plan = ctx.session.get(PromotionPlan, plan_id)
    if plan is None:
        raise not_found("促销方案", plan_id)
    allowed = STATUS_FLOW.get(plan.status, set())
    if payload.status not in allowed:
        raise state_conflict(
            f"促销方案不能从 {STATUS_LABELS.get(plan.status, plan.status)} 直接变为 "
            f"{STATUS_LABELS.get(payload.status, payload.status)}",
            current=plan.status,
            allowed=sorted(allowed),
        )
    before = plan.status
    plan.status = payload.status
    ctx.session.flush()
    # 促销启停不是"改个字段"：`promotion_plan` 是 A3 库龄 Agent 判断"这批货有没有
    # 促销承接"的输入。启动方案会让 Agent 下次诊断的结论从"建议做促销"变成
    # "按方案推进"，这个因果链必须在审计里留下起点，否则结论变了却查不出为什么。
    audit.record(
        ctx,
        "promotion_status_changed",
        {
            "plan_id": plan.id,
            "sku": plan.sku,
            "marketplace": plan.marketplace,
            "start_date": plan.start_date.isoformat(),
            "end_date": plan.end_date.isoformat(),
            "before": before,
            "after": payload.status,
            "reason": payload.reason,
        },
    )
    return respond(ctx, {"plan_id": plan.id, "before": before, "status": plan.status, "reason": payload.reason})


@router.get("/listing-health")
def listing_health(ctx: Ctx, limit: int = Query(50, ge=1, le=200)) -> dict:
    """页面健康度：一个 SKU 一条，分数由四项可解释的扣分组成。"""
    ctx.require("read")
    ctx.require_perm("listing:read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    risks = {(row["sku"], row["warehouse_code"]): row for row in query_tools.risk_rows(tool_ctx)}
    skus = [
        row[0]
        for row in ctx.session.execute(
            select(ProductMapping.sku).group_by(ProductMapping.sku).order_by(ProductMapping.sku).limit(limit)
        ).all()
    ]
    since = ctx.clock.now() - timedelta(days=30)
    items = []
    for sku in skus:
        mapping = ctx.session.execute(
            select(ProductMapping).where(ProductMapping.sku == sku).limit(1)
        ).scalar_one_or_none()
        position, _ = query_tools.get_inventory_position(tool_ctx, sku)
        demand, _ = query_tools.get_demand_signal(tool_ctx, sku)
        listing, _ = query_tools.get_listing_status(tool_ctx, sku)
        return_count = ctx.session.execute(
            select(func.coalesce(func.sum(ReturnCase.qty), 0)).where(
                ReturnCase.sku == sku, ReturnCase.created_at >= since
            )
        ).scalar_one()
        sold_30d = float(demand.get("daily_qty") or 0) * 30
        return_rate = float(return_count) / sold_30d if sold_30d else 0
        coverage = risk = None
        sku_risk = next((value for (key, _), value in risks.items() if key == sku), None)
        if sku_risk:
            coverage = sku_risk["coverage_days"]
            risk = sku_risk["level"]

        issues: list[str] = []
        score = 100.0
        if risk == "red":
            score -= 40
            issues.append("14 天内断货")
        elif risk == "yellow":
            score -= 20
            issues.append("30 天内可能断货")
        if return_rate > 0.12:
            score -= 20
            issues.append(f"近 30 天退货率 {return_rate:.1%}")
        if listing.get("listing_state") != "active":
            score -= 30
            issues.append(f"Listing 状态 {listing.get('listing_state')}")
        if position.get("unsellable_qty"):
            share = float(position["unsellable_qty"]) / max(1, float(position.get("on_hand_qty") or 1))
            if share > 0.2:
                score -= 10
                issues.append(f"不可售占比 {share:.0%}")
        items.append(
            {
                "sku": sku,
                "title": mapping.title_cn if mapping else None,
                "marketplace": listing.get("marketplace") or (mapping.marketplace if mapping else None),
                "listing_state": listing.get("listing_state"),
                "variant_state": listing.get("variant_state"),
                "buybox_rate": listing.get("buybox_rate"),
                "available_qty": position.get("available_qty"),
                "coverage_days": coverage,
                "daily_qty": demand.get("daily_qty"),
                "trend": demand.get("trend"),
                "return_rate": round(return_rate, 3),
                "health_score": max(0, round(score, 1)),
                "issues": issues,
            }
        )
    items.sort(key=lambda item: item["health_score"])
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "sku_count": len(items),
                "at_risk": len([item for item in items if item["health_score"] < 60]),
                "avg_score": round(sum(item["health_score"] for item in items) / len(items), 1) if items else 0,
            },
        },
    )


@router.get("/clearance-candidates")
def clearance(ctx: Ctx, min_age_days: int = 90) -> dict:
    """清货候选：库龄超阈值且仍有可售的批次，按资金占用排序。"""
    ctx.require("read")
    ctx.require_perm("promotion:read")
    cutoff = ctx.clock.today() - timedelta(days=min_age_days)
    rows = ctx.session.execute(
        select(Batch).where(func.date(Batch.first_received_at) <= cutoff, Batch.qty_remaining > 0)
    ).scalars().all()
    buckets: dict[str, dict] = {}
    for batch in rows:
        age = (ctx.clock.today() - batch.first_received_at.date()).days
        bucket = buckets.setdefault(
            batch.sku,
            {"sku": batch.sku, "batches": 0, "qty": 0, "amount": Decimal("0"), "max_age_days": 0, "currency": batch.currency},
        )
        bucket["batches"] += 1
        bucket["qty"] += batch.qty_remaining
        bucket["amount"] += Decimal(str(batch.unit_cost or 0)) * batch.qty_remaining
        bucket["max_age_days"] = max(bucket["max_age_days"], age)
    items = [
        {
            **bucket,
            "amount": {"amount": f"{bucket['amount']:.4f}", "currency": bucket["currency"]},
            "suggestion": "优先走清货渠道" if bucket["max_age_days"] > 180 else "先做折扣促销",
            "urgency": "high" if bucket["max_age_days"] > 180 else "medium",
        }
        for bucket in buckets.values()
    ]
    items.sort(key=lambda item: Decimal(item["amount"]["amount"]), reverse=True)
    return respond(ctx, {"items": items, "threshold_days": min_age_days})
