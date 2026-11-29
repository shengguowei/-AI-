"""运营域取数：销量诊断的唯一数据入口。

和 `core/tools/finance.py` 同样的理由存在——业务模块不许 import `core.db`。
但这个文件还多承担一件事：**把「查不到」写成结构化的结果，而不是省略**。

比如「期内有没有断货」，本系统答不上来：`inventory_ledger.qty_after` 是批次级快照、
事件稀疏、与 `qty_delta` 不自洽，`inventory_snapshot` 又只有当前版本。
工具照样返回这个维度，只是 `verdict="unable"` 并附上旁证——
让上层能明说"判不了"，比悄悄不提更有用。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from core.calc.sales import (
    THRESHOLDS,
    ExclusionTable,
    PromoObserved,
    WindowCompare,
    WindowStat,
    exclusion_table,
    promotion_uplift,
    window_compare,
)
from core.db.models import (
    ChannelOrder,
    InventoryLedger,
    InventorySnapshotLine,
    Listing,
    PriceChangeTask,
    PromotionPlan,
    SalesDaily,
)
from core.money import dec
from core.tools.spec import SourceMeta, ToolContext

Z = Decimal("0")


def _src(ctx: ToolContext, quality: str = "ok") -> SourceMeta:
    return SourceMeta(
        source_system="core:sales",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag=quality,
    )


def windows(today: date, window_days: int) -> tuple[tuple[date, date], tuple[date, date]]:
    """(近窗口, 基窗口) 起止日期。两个窗口等长且首尾相接，不重叠。

    首尾相接而不是留空档，是因为留空档会漏掉变化发生的那几天；
    重叠则会让同一批销量被算两次、把变化幅度压平。
    """
    window_days = max(2, min(int(window_days), 30))
    near_end = today
    near_start = today - timedelta(days=window_days - 1)
    far_end = near_start - timedelta(days=1)
    far_start = far_end - timedelta(days=window_days - 1)
    return (near_start, near_end), (far_start, far_end)


def _series(session, sku: str) -> dict[date, int]:
    """该 SKU 的逐日销量。多仓求和——诊断按 SKU 看，不分仓。"""
    out: dict[date, int] = defaultdict(int)
    for row in session.execute(select(SalesDaily).where(SalesDaily.sku == sku)).scalars():
        out[row.stat_date] += row.qty
    return dict(out)


def _first_record(series: dict[date, int]) -> date | None:
    return min(series) if series else None


def _window_stat(
    series: dict[date, int], start: date, end: date, label: str, first: date | None
) -> WindowStat:
    """切一个窗口。

    计入天数用 `min(窗口天数, 从首条记录到窗口末的天数)`：
    SKU 上架前的日子不计入（否则凭空造出跌幅），上架后的空白日照常计入 0
    （那可能是真没卖，也可能断货，两种情况都不该让分母变小）。
    """
    span = (end - start).days + 1
    if span <= 0:
        return WindowStat(label=label, start=start, end=end, first_record=first)
    if first is None or first > end:
        days = 0
    else:
        days = min(span, (end - first).days + 1)
    qty = sum(value for day, value in series.items() if start <= day <= end)
    covered = sum(1 for day in series if start <= day <= end)
    return WindowStat(
        label=label,
        start=start,
        end=end,
        qty=qty,
        days=max(days, 0),
        covered_days=covered,
        first_record=first,
    )


def _compare(session, sku: str, today: date, window_days: int) -> tuple[WindowCompare, dict[date, int]]:
    near_span, far_span = windows(today, window_days)
    series = _series(session, sku)
    first = _first_record(series)
    near = _window_stat(series, near_span[0], near_span[1], f"近 {window_days} 天", first)
    far = _window_stat(series, far_span[0], far_span[1], f"前 {window_days} 天", first)
    return window_compare(near, far), series


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def list_sku_sales(ctx: ToolContext, window_days: int = 7) -> tuple[dict, SourceMeta]:
    """所有 SKU 的窗口对比。用来回答"哪个 SKU 最该看"，也用来在不指定 SKU 时挑目标。"""
    today = ctx.clock.today()
    skus = sorted({row.sku for row in ctx.session.execute(select(SalesDaily)).scalars()})
    rows = []
    for sku in skus:
        compare, _series_map = _compare(ctx.session, sku, today, window_days)
        rows.append(
            {
                "sku": sku,
                "near_avg": compare.near.get("avg_daily"),
                "far_avg": compare.far.get("avg_daily"),
                "delta_daily": compare.delta_daily,
                "change_rate": compare.change_rate,
                "sufficient": compare.sufficient,
            }
        )
    # 跌得最多的排前面；算不出比例的（基期日均太小）用差额排，排在比例之后
    rows.sort(key=lambda item: (item["change_rate"] is None, item["change_rate"] if item["change_rate"] is not None else 0.0))
    return (
        {
            "today": today.isoformat(),
            "window_days": window_days,
            "skus": rows,
            "decliners": [row["sku"] for row in rows if (row["change_rate"] or 0) < -THRESHOLDS["min_change_pct"] / 100],
        },
        _src(ctx),
    )


def get_sales_window(ctx: ToolContext, sku: str, window_days: int = 7) -> tuple[dict, SourceMeta]:
    """单个 SKU 的逐日销量与两窗口对比。"""
    today = ctx.clock.today()
    compare, series = _compare(ctx.session, sku, today, window_days)
    near_span, far_span = windows(today, window_days)
    payload = compare.model_dump(mode="json", exclude={"computed_at"})
    payload.update(
        {
            "sku": sku,
            "today": today.isoformat(),
            "window_days": window_days,
            "windows": {
                "near": [near_span[0].isoformat(), near_span[1].isoformat()],
                "far": [far_span[0].isoformat(), far_span[1].isoformat()],
            },
            # 逐日序列给全：诊断里"逐日看"和"看均值"经常得出相反结论，
            # 只给聚合数会让人无法复核。
            "daily": [{"date": day.isoformat(), "qty": series[day]} for day in sorted(series)],
        }
    )
    # partial 而不是 ok：样本天数不够时数据本身还是真的，只是不足以支撑比例结论。
    # quality_flag 只有 ok/stale/partial/missing 四个值，别自造第五个。
    return payload, _src(ctx, "ok" if compare.sufficient else "partial")


def get_promotion_state(ctx: ToolContext, sku: str, window_days: int = 7) -> tuple[dict, SourceMeta]:
    """活动计划 + 实测倍数（含逐日 uplift）。

    `near_days_covered` / `far_days_covered` 是判"活动结束回落"的关键：
    基窗口有活动覆盖、近窗口没有，那基期的量本来就是被活动抬起来的，
    拿它当基准去比，回落是算术上的必然，不是经营恶化。
    """
    today = ctx.clock.today()
    near_span, far_span = windows(today, window_days)
    series = _series(ctx.session, sku)
    first = _first_record(series)
    plans = list(
        ctx.session.execute(
            select(PromotionPlan).where(PromotionPlan.sku == sku).order_by(PromotionPlan.start_date, PromotionPlan.id)
        ).scalars()
    )

    def covered(plan: PromotionPlan, span: tuple[date, date]) -> int:
        start = max(plan.start_date, span[0])
        end = min(plan.end_date, span[1])
        return max(0, (end - start).days + 1)

    plan_rows = []
    for plan in plans:
        plan_rows.append(
            {
                "sku": plan.sku,
                "marketplace": plan.marketplace,
                "start": plan.start_date.isoformat(),
                "end": plan.end_date.isoformat(),
                "uplift_ratio": float(plan.uplift_ratio or 1),
                "status": plan.status,
                "discount_price": float(plan.discount_price) if plan.discount_price else None,
                "near_days_covered": covered(plan, near_span),
                "far_days_covered": covered(plan, far_span),
                "phase": (
                    "planned"
                    if plan.start_date > today
                    else ("ended" if plan.end_date < today else "running")
                ),
            }
        )

    near_covered = sum(row["near_days_covered"] for row in plan_rows)
    far_covered = sum(row["far_days_covered"] for row in plan_rows)

    # 实测倍数只算"已经开始、且与窗口有交集"的那个活动。
    # 同时有多个时取最近开始的——更早的那个已经结束，它的效果体现在基期里了。
    started = [plan for plan in plans if plan.start_date <= today and plan.end_date >= far_span[0]]
    observed: PromoObserved | None = None
    if started and first:
        plan = started[-1]
        base_end = plan.start_date - timedelta(days=1)
        base_start = base_end - timedelta(days=window_days - 1)
        base_days = [
            day for day in series if base_start <= day <= base_end and (first is None or day >= first)
        ]
        base_qty = sum(series[day] for day in base_days)
        baseline_days = len(base_days)
        baseline_daily = round(base_qty / baseline_days, 4) if baseline_days else None
        during_end = min(plan.end_date, today)
        during = sorted((day, series[day]) for day in series if plan.start_date <= day <= during_end)
        observed = promotion_uplift(
            baseline_daily,
            baseline_days,
            during,
            float(plan.uplift_ratio or 1),
            sku=sku,
            plan_start=plan.start_date,
            plan_end=plan.end_date,
            status=plan.status,
        )

    payload: dict[str, Any] = {
        "sku": sku,
        "today": today.isoformat(),
        "window_days": window_days,
        "plans": plan_rows,
        "near_days_covered": near_covered,
        "far_days_covered": far_covered,
        "observed": observed.model_dump(mode="json", exclude={"computed_at"}) if observed else None,
        "observed_uplift": observed.observed_uplift if observed else None,
        "planned_uplift": float(observed.planned_uplift) if observed and observed.planned_uplift else None,
        "met": observed.met if observed else None,
        "decaying": observed.decaying if observed else False,
        "first_uplift": observed.first_uplift if observed else None,
        "last_uplift": observed.last_uplift if observed else None,
        "decay_ratio": observed.decay_ratio if observed else None,
        "notes": (
            ["该 SKU 没有任何促销计划，活动节奏不参与本次诊断"]
            if not plan_rows
            else [f"活动期 {plan['start']}~{plan['end']} 计划 {plan['uplift_ratio']} 倍（{plan['phase']}）" for plan in plan_rows]
        ),
    }
    return payload, _src(ctx)


def get_listing_price_state(ctx: ToolContext, sku: str) -> tuple[dict, SourceMeta]:
    """Listing 状态、现价，以及最近一张调价单是否真的落地。

    "已生效"是调价单自己的状态，"页面价有没有变"是另一件事。
    两者对不上时必须说出来：这时候运营以为价格已经改了，实际客户看到的还是旧价。
    """
    listing = ctx.session.execute(select(Listing).where(Listing.sku == sku)).scalars().first()
    task = (
        ctx.session.execute(
            select(PriceChangeTask)
            .where(PriceChangeTask.sku == sku)
            .order_by(PriceChangeTask.created_at.desc(), PriceChangeTask.id.desc())
        )
        .scalars()
        .first()
    )

    listing_price = float(listing.price) if listing and listing.price is not None else None
    target = float(task.target_price) if task and task.target_price is not None else None
    landed: bool | None = None
    if task and task.status == "applied" and target is not None and listing_price is not None:
        landed = abs(listing_price - target) <= THRESHOLDS["price_landed_tolerance"]

    return (
        {
            "sku": sku,
            "listing": {
                "listing_no": listing.listing_no if listing else None,
                "store": listing.store_name if listing else None,
                "marketplace": listing.marketplace if listing else None,
                "status": listing.status if listing else None,
                "price": listing_price,
                "currency": listing.currency if listing else None,
                "sync_status": listing.sync_status if listing else None,
                "last_price_change_at": (
                    listing.last_price_change_at.isoformat() if listing and listing.last_price_change_at else None
                ),
                "a_plus_status": listing.a_plus_status if listing else None,
            },
            "price_task": (
                {
                    "task_no": task.task_no,
                    "status": task.status,
                    "from_price": float(task.current_price) if task.current_price is not None else None,
                    "target_price": target,
                    "reason_code": task.reason_code,
                    "applied_at": task.effective_at.isoformat() if task.effective_at else None,
                }
                if task
                else None
            ),
            "landed": landed,
            "note": (
                "landed 只在调价单状态为 applied 时有意义：True 表示 Listing 现价已经等于目标价"
                if task
                else "该 SKU 没有调价单，价格未参与本次诊断"
            ),
        },
        _src(ctx),
    )


def get_stock_movement(ctx: ToolContext, sku: str, days: int = 14) -> tuple[dict, SourceMeta]:
    """期内的出入库事件，以及"能不能据此判断断货"的明确回答。

    **这个工具刻意不返回「缺货天数」。** `qty_after` 是批次级快照，事件稀疏，
    跨批次加总不等于可售总量，硬算出来的天数会是一串看着很专业的假数。
    返回 `can_infer_stockout=False` 加原因，让上层能明说"判不了"。
    """
    today = ctx.clock.today()
    start = today - timedelta(days=max(1, days) - 1)
    rows = list(
        ctx.session.execute(
            select(InventoryLedger)
            .where(InventoryLedger.sku == sku, InventoryLedger.occurred_at >= start)
            .order_by(InventoryLedger.occurred_at, InventoryLedger.id)
        ).scalars()
    )
    counts: dict[str, int] = defaultdict(int)
    events = []
    for row in rows:
        counts[row.event_type] += 1
        events.append(
            {
                "occurred_at": row.occurred_at.isoformat(),
                "event_type": row.event_type,
                "qty_delta": row.qty_delta,
                "warehouse": row.warehouse_code,
                "ref_no": row.ref_no,
            }
        )

    current_qty = None
    warehouses = set(
        ctx.session.execute(
            select(InventorySnapshotLine.warehouse_code).where(InventorySnapshotLine.sku == sku).distinct()
        ).scalars()
    )
    if warehouses:
        from core.domain import snapshot as snapshot_service

        current_qty = sum(
            snapshot_service.position_summary(ctx.session, sku, warehouse)["available_qty"]
            for warehouse in warehouses
        )

    ledger_start = ctx.session.execute(
        select(InventoryLedger.occurred_at).order_by(InventoryLedger.occurred_at, InventoryLedger.id)
    ).scalars().first()

    return (
        {
            "sku": sku,
            "window": [start.isoformat(), today.isoformat()],
            "events": events,
            "receipts": counts.get("receipt", 0),
            "scraps": counts.get("scrap", 0),
            "transfers": counts.get("transfer_out", 0),
            "issues": counts.get("issue", 0),
            "current_available_qty": current_qty,
            "ledger_start": ledger_start.isoformat() if ledger_start else None,
            "can_infer_stockout": False,
            "reason": (
                "库存流水的 qty_after 是批次级快照，事件稀疏（无变动的日子没有行），"
                "跨批次加总不等于可售总量；快照表只有当前版本，没有历史每日可售。"
                "因此「期内哪几天断货」在现有数据里判不了，只能给期内出入库事件作旁证。"
            ),
        },
        _src(ctx, "partial"),
    )


def get_refund_window(ctx: ToolContext, sku: str, window_days: int = 7) -> tuple[dict, SourceMeta]:
    """两个窗口的订单量与退款率。

    退款不直接从 `sales_daily.qty` 里扣（那张表记的是成交量），
    所以退款率是**旁证**：它说明链接口碑在恶化，但不等于当期少卖了几件。
    """
    today = ctx.clock.today()
    near_span, far_span = windows(today, window_days)

    def agg(span: tuple[date, date]) -> dict:
        rows = list(
            ctx.session.execute(
                select(ChannelOrder).where(
                    ChannelOrder.sku == sku,
                    ChannelOrder.ordered_at >= span[0],
                    ChannelOrder.ordered_at < span[1] + timedelta(days=1),
                )
            ).scalars()
        )
        amount = sum((dec(row.item_amount) for row in rows), Z)
        refund = sum((dec(row.refund_amount) for row in rows), Z)
        return {
            "orders": len(rows),
            "qty": sum(row.qty for row in rows),
            "amount": f"{amount:.4f}",
            "refund_amount": f"{refund:.4f}",
            "refund_rate": round(float(refund / amount), 4) if amount else None,
        }

    near = agg(near_span)
    far = agg(far_span)
    delta_pp = (
        round((near["refund_rate"] - far["refund_rate"]) * 100, 4)
        if near["refund_rate"] is not None and far["refund_rate"] is not None
        else None
    )
    return (
        {
            "sku": sku,
            "near": near,
            "far": far,
            "near_rate": near["refund_rate"],
            "far_rate": far["refund_rate"],
            "delta_pp": delta_pp,
            "note": "退款率 = 退款额 / 成交额。它不直接扣 sales_daily 的销量，只作口碑旁证。",
        },
        _src(ctx, "ok" if near["orders"] >= 3 and far["orders"] >= 3 else "partial"),
    )


def _pick_sku(ctx: ToolContext, window_days: int) -> tuple[str, list[str]]:
    """没指定 SKU 时挑一个最该看的。

    规则：下跌最多、且两个窗口都够天数、基期日均至少 1 件。
    基期日均太小的时候比例会放大成几百个百分点，那种 SKU 看起来最惊悚，
    但它的变化只有零点几件，把注意力引过去是浪费。
    """
    notes: list[str] = []
    today = ctx.clock.today()
    skus = sorted({row.sku for row in ctx.session.execute(select(SalesDaily)).scalars()})
    best: tuple[float, str] | None = None
    fallback: tuple[float, str] | None = None
    for sku in skus:
        compare, _ = _compare(ctx.session, sku, today, window_days)
        delta = compare.delta_daily
        if delta is None:
            continue
        if fallback is None or delta < fallback[0]:
            fallback = (delta, sku)
        far_avg = compare.far.get("avg_daily") or 0
        if not compare.sufficient or far_avg < 1.0:
            continue
        rate = compare.change_rate if compare.change_rate is not None else 0.0
        if best is None or rate < best[0]:
            best = (rate, sku)
    if best is not None:
        notes.append(f"未指定 SKU，自动选择变化最大的 {best[1]}（{round(best[0] * 100, 1)}%）")
        return best[1], notes
    if fallback is not None:
        notes.append(f"未指定 SKU，自动选择日均变化最大的 {fallback[1]}（基期日均不足 1 件，比例不可信）")
        return fallback[1], notes
    raise ValueError("系统内没有任何销售日记录，无法诊断")


def calc_sales_diagnosis(
    ctx: ToolContext,
    sku: str | None = None,
    window_days: int = 7,
) -> tuple[dict, SourceMeta]:
    """综合诊断：窗口变化 + 逐项排除 + 剩余无法解释的部分。"""
    notes: list[str] = []
    target = (sku or "").strip()
    if not target:
        target, picked = _pick_sku(ctx, window_days)
        notes.extend(picked)

    compare, _ = _compare(ctx.session, target, ctx.clock.today(), window_days)
    near_span, far_span = windows(ctx.clock.today(), window_days)
    listing_price, _ = get_listing_price_state(ctx, target)
    promo, _ = get_promotion_state(ctx, target, window_days)
    stock, _ = get_stock_movement(ctx, target, days=window_days * 2)
    refund, _ = get_refund_window(ctx, target, window_days)

    facts = {
        "sku": target,
        "near": compare.near,
        "far": compare.far,
        "delta_daily": compare.delta_daily,
        # 比例和差额一起传：判"这是不是噪声"看比例，折算"能解释多少件"看差额
        "change_rate": compare.change_rate,
        "listing": listing_price["listing"],
        "price": {
            **(listing_price["price_task"] or {}),
            "landed": listing_price["landed"],
            "listing_price": listing_price["listing"]["price"],
        },
        "promotion": {
            "near_days_covered": promo["near_days_covered"],
            "far_days_covered": promo["far_days_covered"],
            "observed_uplift": promo["observed_uplift"],
            "planned_uplift": promo["planned_uplift"],
            "met": promo["met"],
            "decaying": promo["decaying"],
            "first_uplift": promo["first_uplift"],
            "last_uplift": promo["last_uplift"],
            "decay_ratio": promo["decay_ratio"],
        },
        "stock": {
            "receipts": stock["receipts"],
            "scraps": stock["scraps"],
            "transfers": stock["transfers"],
            "issues": stock["issues"],
            "current_qty": stock["current_available_qty"],
        },
        "refund": {
            "near_rate": refund["near_rate"],
            "far_rate": refund["far_rate"],
            "delta_pp": refund["delta_pp"],
            # 订单数一起传下去：两个窗口各不到 3 单时，退款率的一笔波动就有几十个点，
            # 判定层要据此把这一项降成"不可比"，而不是当成信号。
            "near_orders": refund["near"]["orders"],
            "far_orders": refund["far"]["orders"],
        },
        "data": {
            "near_days": compare.near.get("days"),
            "far_days": compare.far.get("days"),
            "near_covered": compare.near.get("covered_days"),
            "far_covered": compare.far.get("covered_days"),
            "first_record": compare.near.get("first_record"),
        },
    }
    table: ExclusionTable = exclusion_table(facts)

    payload = table.model_dump(mode="json", exclude={"computed_at"})
    payload.update(
        {
            "sku": target,
            "today": ctx.clock.today().isoformat(),
            "window_days": window_days,
            "windows": {
                "near": [near_span[0].isoformat(), near_span[1].isoformat()],
                "far": [far_span[0].isoformat(), far_span[1].isoformat()],
            },
            # 两窗口摊平到顶层：调用方（前端表格、Agent 的 fallback 句）都要直接取日均，
            # 埋在 compare 里会让每处都写一层 .get("compare", {}).get(...)。
            "near": compare.near,
            "far": compare.far,
            "delta_daily": compare.delta_daily,
            "change_rate": compare.change_rate,
            "sufficient": compare.sufficient,
            "compare": compare.model_dump(mode="json", exclude={"computed_at"}),
            "listing": listing_price["listing"],
            "price_task": listing_price["price_task"],
            "price_landed": listing_price["landed"],
            "promotion": promo,
            "stock": stock,
            "refund": refund,
            "notes": [*notes, *compare.notes],
        }
    )
    # partial 而不是 ok：样本天数不够时数据本身还是真的，只是不足以支撑比例结论。
    # quality_flag 只有 ok/stale/partial/missing 四个值，别自造第五个。
    return payload, _src(ctx, "ok" if compare.sufficient else "partial")
