"""财务部：库存估值、持有成本、采购敞口、金额审批台账。

财务域的关键约束是**只读**：`fin_analyst` 在能力表里没有 `draft` / `decide`，
所有接口都是 GET。这不是权限没配好，而是刻意的——财务在系统里做的是"核对与
记账"，改库存、批采购都属于业务侧，财务一旦能直接改，账实差异就再也查不清是谁改的。

金额一律按快照口径：`inventory_snapshot_line.amount` 是"数量 × 批次单位成本"的
物化结果，不用实时价，才有"同一份快照给出同一个数"的可复核性。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import (
    Approval,
    InboundOrder,
    InboundOrderLine,
    InventorySnapshot,
    InventorySnapshotLine,
)
from core.domain import snapshot as snapshot_service

router = APIRouter(
    prefix="/finance", tags=["finance"], dependencies=[Depends(require_any("finance:read"))]
)

# 年化持有成本率。28% 来自行业经验值（资金成本 + 仓储 + 保险 + 跌价），
# 写死在代码里而不是配置里，是因为它同时出现在 A3 库龄 Agent 与本模块，
# 两处口径必须一致；要改就一起改，不给"页面上写 28%、Agent 算 25%"留口子。
ANNUAL_HOLDING_RATE = Decimal("0.28")


def _age_bucket(days: int) -> str:
    if days <= 30:
        return "0-30 天"
    if days <= 90:
        return "31-90 天"
    if days <= 180:
        return "91-180 天"
    return "180 天以上"


def _lines(ctx: Ctx) -> list[InventorySnapshotLine]:
    version = snapshot_service.current_version(ctx.session)
    if not version:
        return []
    return list(
        ctx.session.execute(
            select(InventorySnapshotLine)
            .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
            .where(InventorySnapshot.snapshot_version == version)
        ).scalars().all()
    )


@router.get("/valuation")
def valuation(ctx: Ctx, group_by: str = Query("sku", pattern="^(sku|warehouse|warehouse_sku)$")) -> dict:
    """库存估值：按 SKU、按仓、或按 SKU×仓 拆开看资金占用。"""
    ctx.require("read")
    rows = _lines(ctx)
    if not rows:
        return respond(ctx, {"groups": [], "totals": {"amount": "0.0000", "qty": 0, "currency": "USD"}})

    buckets: dict[str, dict] = {}
    age_mix: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        if group_by == "sku":
            key = row.sku
        elif group_by == "warehouse":
            key = row.warehouse_code
        else:
            key = f"{row.sku}@{row.warehouse_code}"
        qty = row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        group = buckets.setdefault(
            key,
            {
                "key": key,
                "sku": row.sku,
                "warehouse_code": row.warehouse_code,
                "qty": 0,
                "available_qty": 0,
                "unsellable_qty": 0,
                "amount": Decimal("0"),
                "currency": row.currency,
                "max_age_days": 0,
            },
        )
        group["qty"] += qty
        group["available_qty"] += row.available_qty
        group["unsellable_qty"] += row.unsellable_qty
        group["amount"] += Decimal(str(row.amount or 0))
        group["max_age_days"] = max(group["max_age_days"], row.age_days)
        age_mix[key][_age_bucket(row.age_days)] += Decimal(str(row.amount or 0))

    total_amount = sum((group["amount"] for group in buckets.values()), Decimal("0"))
    groups = []
    for group in buckets.values():
        share = float(group["amount"] / total_amount) if total_amount else 0
        groups.append(
            {
                **{key: value for key, value in group.items() if key != "amount" and key != "currency"},
                "amount": {"amount": f"{group['amount']:.4f}", "currency": group["currency"]},
                "share": round(share, 4),
                "age_mix": {bucket: f"{value:.2f}" for bucket, value in age_mix[group["key"]].items()},
            }
        )
    groups.sort(key=lambda item: Decimal(item["amount"]["amount"]), reverse=True)
    return respond(
        ctx,
        {
            "group_by": group_by,
            "groups": groups,
            "totals": {
                "amount": {"amount": f"{total_amount:.4f}", "currency": "USD"},
                "qty": sum(group["qty"] for group in buckets.values()),
                "sku_count": len({row.sku for row in rows}),
            },
        },
    )


@router.get("/holding-cost")
def holding_cost(ctx: Ctx, days: int = Query(30, ge=1, le=365)) -> dict:
    """持有成本：按 SKU 分摊，天数越长的批次贡献越大。"""
    ctx.require("read")
    rows = _lines(ctx)
    buckets: dict[str, dict] = {}
    for row in rows:
        qty = row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        # 用"从入库到今天"的实际占用天数算，而不是一律按 days：一件放了 200 天的货
        # 和一件昨天到的货，占用资金的时间不是一回事，摊一样的成本等于掩盖问题。
        held_days = max(1, min(row.age_days, days))
        cost = Decimal(str(row.amount or 0)) * ANNUAL_HOLDING_RATE * Decimal(held_days) / Decimal(365)
        bucket = buckets.setdefault(
            row.sku,
            {"sku": row.sku, "qty": 0, "amount": Decimal("0"), "cost": Decimal("0"), "age_days": 0, "currency": row.currency},
        )
        bucket["qty"] += qty
        bucket["amount"] += Decimal(str(row.amount or 0))
        bucket["cost"] += cost
        bucket["age_days"] = max(bucket["age_days"], row.age_days)
    items = [
        {
            "sku": bucket["sku"],
            "qty": bucket["qty"],
            "amount": {"amount": f"{bucket['amount']:.4f}", "currency": bucket["currency"]},
            "holding_cost": {"amount": f"{bucket['cost']:.4f}", "currency": bucket["currency"]},
            "cost_ratio": round(float(bucket["cost"] / bucket["amount"]), 4) if bucket["amount"] else 0,
            "max_age_days": bucket["age_days"],
        }
        for bucket in buckets.values()
    ]
    items.sort(key=lambda item: Decimal(item["holding_cost"]["amount"]), reverse=True)
    total = sum((Decimal(item["holding_cost"]["amount"]) for item in items), Decimal("0"))
    return respond(
        ctx,
        {
            "window_days": days,
            "annual_rate": float(ANNUAL_HOLDING_RATE),
            "items": items,
            "total": {"amount": f"{total:.4f}", "currency": "USD"},
            "note": "按「占用金额 × 年化 28% × 实际库龄 ÷ 365」计算，库龄超过窗口天数按窗口上限计",
        },
    )


@router.get("/purchase-exposure")
def purchase_exposure(ctx: Ctx) -> dict:
    """采购敞口：已下单未到货的金额，按供应商与状态拆开。"""
    ctx.require("read")
    rows = ctx.session.execute(
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .where(InboundOrder.status.notin_(["received", "closed", "cancelled"]))
    ).all()
    by_status: dict[str, dict] = {}
    by_supplier: dict[str, dict] = {}
    total = Decimal("0")
    today = ctx.clock.today()
    for line, order in rows:
        amount = Decimal(str(line.unit_cost or 0)) * max(0, line.qty_ordered - line.qty_received)
        total += amount
        status = by_status.setdefault(order.status, {"status": order.status, "lines": 0, "amount": Decimal("0")})
        status["lines"] += 1
        status["amount"] += amount
        supplier = by_supplier.setdefault(
            order.supplier_id, {"supplier_id": order.supplier_id, "lines": 0, "amount": Decimal("0"), "overdue_lines": 0}
        )
        supplier["lines"] += 1
        supplier["amount"] += amount
        if line.expected_arrival_date and line.expected_arrival_date < today:
            supplier["overdue_lines"] += 1
    return respond(
        ctx,
        {
            "total": {"amount": f"{total:.4f}", "currency": "USD"},
            "by_status": [
                {**item, "amount": {"amount": f"{item['amount']:.4f}", "currency": "USD"}}
                for item in sorted(by_status.values(), key=lambda value: value["amount"], reverse=True)
            ],
            "by_supplier": [
                {**item, "amount": {"amount": f"{item['amount']:.4f}", "currency": "USD"}}
                for item in sorted(by_supplier.values(), key=lambda value: value["amount"], reverse=True)
            ],
        },
    )


@router.get("/approval-ledger")
def approval_ledger(ctx: Ctx, status: str | None = None) -> dict:
    """金额审批台账：所有带金额的审批单，按状态与月份归集。

    财务不批单，但必须能回答"这个月有多少钱在等批、有多少被驳回"。
    """
    ctx.require("read")
    stmt = select(Approval).where(Approval.amount.is_not(None)).order_by(Approval.requested_at.desc())
    if status:
        stmt = stmt.where(Approval.status == status)
    rows = ctx.session.execute(stmt).scalars().all()
    now = ctx.clock.now()
    by_month: dict[str, dict] = {}
    items = []
    for row in rows:
        amount = Decimal(str(row.amount or 0))
        month = row.requested_at.strftime("%Y-%m")
        bucket = by_month.setdefault(month, {"month": month, "count": 0, "amount": Decimal("0"), "pending": 0})
        bucket["count"] += 1
        bucket["amount"] += amount
        if row.status == "pending":
            bucket["pending"] += 1
        # SQLite 取出来的时间是 naive，直接和业务时钟比较会 TypeError。
        # 统一按 UTC 补齐，而不是放宽成"只比日期"——过期是小时级的事实。
        expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
        items.append(
            {
                "approval_no": row.approval_no,
                "biz_type": row.biz_type,
                "status": row.status,
                "requested_by": row.requested_by,
                "requested_at": row.requested_at.isoformat(),
                "decided_by": row.decided_by,
                "decided_at": row.decided_at.isoformat() if row.decided_at else None,
                "amount": {"amount": f"{amount:.4f}", "currency": row.currency or "USD"},
                "reject_reason": row.reject_reason,
                "expired": row.status == "pending" and expires < now,
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "by_month": [
                {**bucket, "amount": {"amount": f"{bucket['amount']:.4f}", "currency": "USD"}}
                for bucket in sorted(by_month.values(), key=lambda value: value["month"], reverse=True)
            ],
            "totals": {
                "count": len(items),
                "pending_amount": {
                    "amount": f"{sum((Decimal(item['amount']['amount']) for item in items if item['status'] == 'pending'), Decimal('0')):.4f}",
                    "currency": "USD",
                },
            },
        },
    )
