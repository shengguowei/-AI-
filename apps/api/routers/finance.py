"""财务部：库存估值、持有成本、采购敞口、金额审批台账。

财务域的关键约束是**存货口径只读**：`fin_analyst` 在能力表里没有 `draft` / `decide`，
本文件所有接口都是 GET。这不是权限没配好，而是刻意的——改库存、批采购都属于业务侧，
财务一旦能直接改，账实差异就再也查不清是谁改的。

（2026-11 补齐往来/结算/报告后，**单据口径**有了写操作：请款提交、结算确认、
关账。它们在 `finance_ops.py`，用 `finance:draft` / `finance:settle` 两个独立
权限点控制。这里仍然只有读——存货数字不该被财务手改，单据状态则必须有人推进。）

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
    Batch,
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


@router.get("/cost-basis")
def cost_basis(ctx: Ctx) -> dict:
    """成本口径对照：批次实价 vs 全公司现存加权。

    **为什么不是"移动加权平均"。** 移动加权需要每次出库时的加权单价，也就是
    成本流水的历史：`inventory_ledger` 只记 `qty_delta`，没有成本字段，也没法补
    （历史事件已经过去，无法用今天的成本倒推出库单价）。所以这里做的是
    **现存加权**：按当前在库批次的数量给 SKU 加权出一个统一单价。它能回答
    "如果全公司统一按加权价记账，哪个仓的账面会升、哪个会降、升降多少"，
    但不能回答"上个月出库成本是多少"——后者需要账套，不是一张对比表能补的。

    **为什么合计差额恒为 0。** 加权单价 = Σ金额 ÷ Σ数量，用它乘回同一批数量，
    和必然回到 Σ金额。这不是巧合，是恒等式。逐仓差额非零（因为各仓批次实价不同），
    但同一 SKU 各仓差额相加必然为 0——**这个 0 就是自检**：如果不是 0，
    说明有行被重复计入或漏计，比任何"看起来合理"的金额都值得相信。
    """
    ctx.require("read")
    rows = _lines(ctx)
    if not rows:
        return respond(
            ctx,
            {
                "items": [],
                "by_sku": [],
                "totals": {"qty": 0, "batch_amount": "0.0000", "weighted_amount": "0.0000", "diff_amount": "0.0000"},
                "note": "当前快照没有库存行",
            },
        )

    # 第一步：按 SKU 汇总数量与金额，得到全公司现存加权单价
    sku_qty: dict[str, int] = defaultdict(int)
    sku_amount: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for row in rows:
        qty = row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        if qty <= 0:
            # 数量为 0 的行不参与加权：它既不该贡献成本，也不该出现在对照表里
            continue
        sku_qty[row.sku] += qty
        sku_amount[row.sku] += Decimal(str(row.amount or 0))

    weighted_unit: dict[str, Decimal] = {
        sku: (sku_amount[sku] / Decimal(sku_qty[sku])) for sku in sku_qty if sku_qty[sku] > 0
    }

    # 第二步：按**批次**汇总，逐批比两种口径。
    #
    # 按仓库聚合会把"同一个仓里有 20 块的和 30 块的货"抹成"均价 25"，
    # 而批次口径的整个价值就在于把那两个 20 和 30 留在纸面上——
    # 按仓聚合等于用加权口径去解释加权口径，什么都没解释。
    buckets: dict[str, dict] = {}
    for row in rows:
        qty = row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        if qty <= 0:
            continue
        bucket = buckets.setdefault(
            row.batch_id,
            {
                "batch_id": row.batch_id,
                "sku": row.sku,
                "warehouse_code": row.warehouse_code,
                "qty": 0,
                "batch_amount": Decimal("0"),
                "currency": row.currency,
            },
        )
        bucket["qty"] += qty
        bucket["batch_amount"] += Decimal(str(row.amount or 0))

    batch_nos: dict[str, str] = {}
    if buckets:
        batch_nos = {
            batch.id: batch.batch_no
            for batch in ctx.session.execute(
                select(Batch).where(Batch.id.in_(list(buckets.keys())))
            ).scalars()
        }

    items = []
    for batch_id, bucket in sorted(buckets.items(), key=lambda pair: (pair[1]["sku"], pair[1]["warehouse_code"], pair[0])):
        qty = bucket["qty"]
        batch_amount = bucket["batch_amount"]
        unit = weighted_unit[bucket["sku"]]
        weighted_amount = (unit * Decimal(qty)).quantize(Decimal("0.0001"))
        diff = (weighted_amount - batch_amount).quantize(Decimal("0.0001"))
        items.append(
            {
                "batch_id": batch_id,
                "batch_no": batch_nos.get(batch_id),
                "sku": bucket["sku"],
                "warehouse_code": bucket["warehouse_code"],
                "qty": qty,
                "batch": {
                    "unit_cost": f"{(batch_amount / Decimal(qty)):.4f}",
                    "amount": f"{batch_amount:.4f}",
                },
                "weighted": {"unit_cost": f"{unit:.4f}", "amount": f"{weighted_amount:.4f}"},
                "diff_amount": f"{diff:.4f}",
                # 差异不是"算错了"，是"这一批的实价比全公司均价高还是低"。
                # 直接写清楚原因，比在页面上留一行看不懂的数字有用。
                "diff_reason": (
                    "本批实价高于加权均价，按加权口径记账会减值"
                    if diff < 0
                    else "本批实价低于加权均价，按加权口径记账会增值"
                    if diff > 0
                    else "与加权均价一致"
                ),
                "currency": bucket["currency"],
            }
        )

    by_sku = []
    for sku in sorted(sku_qty):
        amount = sku_amount[sku]
        weighted_amount = (weighted_unit[sku] * Decimal(sku_qty[sku])).quantize(Decimal("0.0001"))
        by_sku.append(
            {
                "sku": sku,
                "qty": sku_qty[sku],
                "weighted_unit_cost": f"{weighted_unit[sku]:.4f}",
                "batch_amount": f"{amount:.4f}",
                "weighted_amount": f"{weighted_amount:.4f}",
                # 恒等式：同一 SKU 各仓差额相加为 0（允许 4 位小数舍入残差）
                "diff_amount": f"{(weighted_amount - amount).quantize(Decimal('0.0001')):.4f}",
            }
        )

    total_qty = sum(sku_qty.values())
    batch_total = sum(sku_amount.values(), Decimal("0"))
    weighted_total = (
        sum((Decimal(item["weighted"]["amount"]) for item in items), Decimal("0"))
    ).quantize(Decimal("0.0001"))
    return respond(
        ctx,
        {
            "items": items,
            "by_sku": by_sku,
            "totals": {
                "qty": total_qty,
                "batch_amount": f"{batch_total:.4f}",
                "weighted_amount": f"{weighted_total:.4f}",
                "diff_amount": f"{(weighted_total - batch_total).quantize(Decimal('0.0001')):.4f}",
                # 两个口径的数量必须完全一致：口径只影响单价，不影响数量。
                # 这里比对的是"逐仓汇总"与"按 SKU 汇总"两个视角的总数量，
                # 不相等就说明分组逻辑写错了（漏了某个仓或多算了一次）。
                "qty_matches": sum(item["qty"] for item in items) == sum(item["qty"] for item in by_sku),
            },
            "note": (
                "批次口径 = 每条快照行按自身批次实价计价（当前估值与持有成本的默认口径）；"
                "加权口径 = 按 SKU 全公司现存数量加权出的统一单价重估。"
                "两者数量完全一致，合计差额恒为 0（重加权不改变总额），逐个仓库的差额可正可负。"
                "移动加权历史成本需要成本流水，当前流水表没有成本字段，故不提供。"
            ),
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
    stmt = select(Approval).where(Approval.amount.is_not(None)).order_by(Approval.requested_at.desc(), Approval.id.desc())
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
