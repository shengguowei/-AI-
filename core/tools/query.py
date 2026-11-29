"""查询类工具实现：所有读库逻辑集中在这里。

业务模块（modules/**）不允许 import `core.db`，只能调用本文件的工具 → 换库/加缓存
只改这一层，第二个业务模块接入时不会碰到底座。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from core.adapters.base import get_adapter
from core.db.models import (
    Batch,
    BatchSegment,
    DiscrepancyCase,
    DiscrepancyHypothesis,
    InboundOrder,
    InboundOrderLine,
    InventoryLedger,
    InventorySnapshot,
    InventorySnapshotLine,
    ProductMapping,
    PromotionPlan,
    QcTask,
    ReturnCase,
    SalesDaily,
    Supplier,
    SupplierLeadtime,
)
from core.domain import snapshot as snapshot_service
from core.money import q4
from core.tools.spec import SourceMeta, ToolContext


def _src(ctx: ToolContext, system: str = "core:local", quality: str = "ok") -> SourceMeta:
    return SourceMeta(
        source_system=system,
        snapshot_version=snapshot_service.current_version(ctx.session),
        as_of=ctx.clock.now(),
        quality_flag=quality,  # type: ignore[arg-type]
    )


def primary_warehouse(session) -> str:
    row = session.execute(select(ProductMapping.warehouse_code).limit(1)).scalar_one_or_none()
    return row or "WH-A"


def resolve_warehouse(ctx: ToolContext, warehouse_code: str | None) -> tuple[str, bool]:
    """把仓库参数收敛到范围内。所有工具取数都经过这里，隔离只写一处。"""
    from core.auth.data_scope import ShopScope, require_warehouse

    scope = getattr(ctx, "shop_scope", None) or ShopScope(None, "unrestricted")
    if warehouse_code:
        require_warehouse(scope, warehouse_code)
        return warehouse_code, False
    default = primary_warehouse(ctx.session)
    # 默认仓不在白名单里时，改用白名单里的第一个仓，而不是直接拒绝：
    # 调用方只是"没指定"，不是"要越权访问默认仓"。
    if scope.warehouses is not None and default not in scope.warehouses:
        if not scope.warehouses:
            require_warehouse(scope, default)  # 空集 = 明确无权，拒绝并给出可读原因
        default = sorted(scope.warehouses)[0]
    return default, True


# ---------------------------------------------------------------------------
# A1 补货
# ---------------------------------------------------------------------------
def get_inventory_position(ctx: ToolContext, sku: str, warehouse_code: str | None = None) -> tuple[dict, SourceMeta]:
    warehouse, defaulted = resolve_warehouse(ctx, warehouse_code)
    summary = snapshot_service.position_summary(ctx.session, sku, warehouse)
    summary["warehouse_defaulted"] = defaulted
    mapping = ctx.session.execute(
        select(ProductMapping).where(ProductMapping.sku == sku, ProductMapping.warehouse_code == warehouse)
    ).scalar_one_or_none()
    summary["box_qty"] = int(mapping.box_qty) if mapping else 50
    latest_batch = ctx.session.execute(
        select(Batch).where(Batch.sku == sku).order_by(Batch.first_received_at.desc(), Batch.id.desc())
    ).scalars().first()
    summary["unit_cost"] = f"{q4(latest_batch.unit_cost):.4f}" if latest_batch else "0.0000"
    summary["transfer_capacity"] = int(
        ctx.session.execute(
            select(func.coalesce(func.sum(BatchSegment.qty), 0)).where(
                BatchSegment.sku == sku,
                BatchSegment.warehouse_code != warehouse,
                BatchSegment.sellable_status == "available",
            )
        ).scalar_one()
        or 0
    )
    quality = "ok" if summary["batch_count"] else "missing"
    return summary, _src(ctx, "wms:mock", quality)


def get_sales_velocity(
    ctx: ToolContext, sku: str, warehouse_code: str | None = None, windows: list[int] | None = None
) -> tuple[list[dict], SourceMeta]:
    """销量速度。**必须剔除缺货日**：零销量既可能是没需求，也可能是没货卖。

    直接把 stockout 日的 0 计入分母，会得出"缺货后需求归零"的假结论——时间旅行演示里
    最典型的翻车点。口径：
      1. 分母优先用「有货日」（qty > 0 的天数），把缺货日视为需求被截断而非需求消失；
      2. 若窗口内有货日太少（< max(3, 窗口×30%)），说明该窗口已被缺货污染，
         回退到更长窗口的有效基准；
      3. 同时保留 `daily_qty_raw`（按自然日数除）供对账。
    """
    warehouse, _ = resolve_warehouse(ctx, warehouse_code)
    windows = windows or [7, 14, 30]
    today = ctx.clock.today()
    longest = max(windows)
    since_longest = today - timedelta(days=longest - 1)
    raw_rows = ctx.session.execute(
        select(SalesDaily.stat_date, SalesDaily.qty).where(
            SalesDaily.sku == sku,
            SalesDaily.warehouse_code == warehouse,
            SalesDaily.stat_date >= since_longest,
            SalesDaily.stat_date <= today,
        )
    ).all()
    by_date = {row[0]: int(row[1] or 0) for row in raw_rows}

    stats: list[dict] = []
    for window in windows:
        start = today - timedelta(days=window - 1)
        vals = [qty for day, qty in by_date.items() if start <= day <= today]
        total = sum(vals)
        non_zero = sum(1 for qty in vals if qty > 0)
        stats.append(
            {
                "window_days": window,
                "total_qty": total,
                "non_zero_days": non_zero,
                "sample_days": len(vals),
                "daily_qty_raw": round(total / window, 2),
                "censored_days": window - non_zero,
            }
        )

    basis = 0.0
    for item in sorted(stats, key=lambda entry: -entry["window_days"]):
        if item["non_zero_days"] and item["non_zero_days"] >= max(3, item["window_days"] * 0.3):
            basis = item["total_qty"] / item["non_zero_days"]
            break

    rows: list[dict] = []
    for item in stats:
        window = item["window_days"]
        if item["non_zero_days"] and item["non_zero_days"] >= max(3, window * 0.3):
            item["daily_qty"] = round(item["total_qty"] / item["non_zero_days"], 2)
            item["basis"] = "on_sale_days"
        else:
            item["daily_qty"] = round(basis, 2)
            item["basis"] = "fallback_longer_window" if basis else "no_sample"
        rows.append(
            {
                "window_days": window,
                "daily_qty": item["daily_qty"],
                "daily_qty_raw": item["daily_qty_raw"],
                "basis": item["basis"],
                "non_zero_days": item["non_zero_days"],
                "censored_days": item["censored_days"],
                "sample_days": item["sample_days"],
                "total_qty": item["total_qty"],
            }
        )
    quality = "ok" if rows and rows[0]["sample_days"] > 0 else "missing"
    return rows, _src(ctx, "bi:mock", quality)


def get_inbound_orders(
    ctx: ToolContext, sku: str, warehouse_code: str | None = None, include_received: bool = False
) -> tuple[list[dict], SourceMeta]:
    stmt = (
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .where(InboundOrderLine.sku == sku)
    )
    if warehouse_code:
        stmt = stmt.where(InboundOrder.warehouse_code == warehouse_code)
    if not include_received:
        stmt = stmt.where(InboundOrderLine.status.in_(["open", "in_transit", "arrived"]))
    rows = ctx.session.execute(stmt.order_by(InboundOrderLine.expected_sellable_date, InboundOrderLine.id)).all()
    data = [
        {
            "po_no": order.po_no,
            "line_id": line.id,
            "qty_ordered": line.qty_ordered,
            "qty_open": line.qty_open,
            "unit_cost": f"{q4(line.unit_cost):.4f}",
            "expected_arrival_date": line.expected_arrival_date.isoformat() if line.expected_arrival_date else None,
            "expected_sellable_date": line.expected_sellable_date.isoformat() if line.expected_sellable_date else None,
            "mode": line.mode,
            "status": line.status,
            "currency": order.currency,
        }
        for line, order in rows
    ]
    return data, _src(ctx, "erp:mock", "ok" if data else "missing")


def get_supplier_leadtime(ctx: ToolContext, sku: str, supplier_id: str | None = None) -> tuple[dict, SourceMeta]:
    stmt = (
        select(SupplierLeadtime, Supplier)
        .join(Supplier, Supplier.id == SupplierLeadtime.supplier_id)
        .where((SupplierLeadtime.sku == sku) | (SupplierLeadtime.sku.is_(None)))
        .order_by(SupplierLeadtime.effective_from.desc(), SupplierLeadtime.id.desc())
    )
    if supplier_id:
        stmt = stmt.where(SupplierLeadtime.supplier_id == supplier_id)
    row = ctx.session.execute(stmt.limit(1)).first()
    if row is None:
        return (
            {"mean_days": None, "p90_days": None, "on_time_rate": None, "source": "missing", "supplier_code": None},
            _src(ctx, "scm:mock", "missing"),
        )
    leadtime, supplier = row
    return (
        {
            "supplier_id": supplier.id,
            "supplier_code": supplier.code,
            "mean_days": float(leadtime.mean_days),
            "p90_days": float(leadtime.p90_days or 0),
            "on_time_rate": float(supplier.on_time_rate or 0),
            "moq": int(supplier.moq or 0),
            "source": leadtime.source,
            "effective_from": leadtime.effective_from.isoformat(),
        },
        _src(ctx, "scm:mock"),
    )


def get_promotion_plan(ctx: ToolContext, sku: str, horizon_days: int = 60) -> tuple[list[dict], SourceMeta]:
    today = ctx.clock.today()
    rows = ctx.session.execute(
        select(PromotionPlan).where(
            PromotionPlan.sku == sku,
            PromotionPlan.end_date >= today,
            PromotionPlan.start_date <= today + timedelta(days=horizon_days),
        )
    ).scalars().all()
    data = [
        {
            "start": row.start_date.isoformat(),
            "end": row.end_date.isoformat(),
            "uplift_ratio": float(row.uplift_ratio),
            "status": row.status,
        }
        for row in rows
    ]
    return data, _src(ctx, "scm:mock", "ok" if data else "partial")


# ---------------------------------------------------------------------------
# A2 差异
# ---------------------------------------------------------------------------
def get_stock_snapshot(
    ctx: ToolContext, sku: str, warehouse_code: str | None = None, batch_id: str | None = None
) -> tuple[dict, SourceMeta]:
    warehouse, _ = resolve_warehouse(ctx, warehouse_code)
    rows = snapshot_service.position_rows(ctx.session, sku, warehouse)
    if batch_id:
        rows = [row for row in rows if row["batch_id"] == batch_id]
    available = sum(row["available_qty"] for row in rows)
    reserved = sum(row["reserved_qty"] for row in rows)
    unsellable = sum(row["unsellable_qty"] for row in rows)
    batch_ids = [row["batch_id"] for row in rows]
    unit_cost = Decimal("0")
    if batch_ids:
        cost = ctx.session.execute(
            select(Batch).where(Batch.id == batch_ids[0])
        ).scalar_one_or_none()
        if cost is not None:
            unit_cost = cost.unit_cost
    data = {
        "sku": sku,
        "warehouse_code": warehouse,
        "batch_id": batch_id,
        "wms_qty": available + reserved,
        "available_qty": available,
        "reserved_qty": reserved,
        "unsellable_qty": unsellable,
        "unit_cost": f"{q4(unit_cost):.4f}",
        "lines": [
            {
                "batch_id": row["batch_id"],
                "available_qty": row["available_qty"],
                "reserved_qty": row["reserved_qty"],
                "unsellable_qty": row["unsellable_qty"],
                "age_days": row["age_days"],
            }
            for row in rows
        ],
    }
    return data, _src(ctx, "wms:mock", "ok" if rows else "missing")


def get_ledger_events(
    ctx: ToolContext, sku: str, batch_id: str | None = None, window_days: int = 7
) -> tuple[list[dict], SourceMeta]:
    since = ctx.clock.now() - timedelta(days=window_days)
    stmt = select(InventoryLedger).where(InventoryLedger.sku == sku, InventoryLedger.occurred_at >= since)
    if batch_id:
        stmt = stmt.where(InventoryLedger.batch_id == batch_id)
    rows = ctx.session.execute(stmt.order_by(InventoryLedger.occurred_at, InventoryLedger.id)).scalars().all()
    data = [
        {
            "id": row.id,
            "event_id": row.event_id,
            "event_type": row.event_type,
            "qty_delta": row.qty_delta,
            "qty_after": row.qty_after,
            "ref_type": row.ref_type,
            "ref_no": row.ref_no,
            "occurred_at": row.occurred_at.isoformat(),
        }
        for row in rows
    ]
    return data, _src(ctx, "wms:mock", "ok" if data else "partial")


def get_operation_logs(
    ctx: ToolContext, sku: str, batch_id: str | None = None, window_days: int = 7
) -> tuple[list[dict], SourceMeta]:
    wms = get_adapter("wms")
    ds = wms.get_operation_logs(ctx, sku=sku, batch_id=batch_id, window_days=window_days)
    return ds.data or [], SourceMeta(
        source_system=ds.source_system,
        snapshot_version=ds.snapshot_version,
        as_of=ds.as_of,
        quality_flag=ds.quality_flag,
    )


def get_sync_logs(ctx: ToolContext, sku: str, window_days: int = 7) -> tuple[list[dict], SourceMeta]:
    oms = get_adapter("oms")
    ds = oms.get_sync_logs(ctx, sku=sku, window_days=window_days)
    return ds.data or [], SourceMeta(
        source_system=ds.source_system,
        snapshot_version=ds.snapshot_version,
        as_of=ds.as_of,
        quality_flag=ds.quality_flag,
    )


def get_count_result(
    ctx: ToolContext,
    count_task_id: str = "",
    sku: str | None = None,
    warehouse_code: str | None = None,
) -> tuple[dict, SourceMeta]:
    """盘点结果事件。

    **必须按 sku（及仓）过滤**：库里可能同时存在多个 SKU 的 count.completed，
    只取"最新一条"会让 A2 拿着 SKU-A 的 120/108 去诊断 SKU-G，
    对账口径与金额全错（金额还会用成别的 SKU 的单价）。
    """
    from core.db.models import EventInbox

    stmt = select(EventInbox).where(EventInbox.type == "count.completed")
    if sku:
        stmt = stmt.where(EventInbox.sku == sku)
    if warehouse_code:
        stmt = stmt.where(EventInbox.warehouse_code == warehouse_code)
    rows = ctx.session.execute(stmt.order_by(EventInbox.occurred_at.desc(), EventInbox.id.desc())).scalars().all()
    if count_task_id:
        rows = [row for row in rows if ((row.payload or {}).get("count_task_id") == count_task_id)]
    row = rows[0] if rows else None
    if row is None:
        return {"found": False}, _src(ctx, "wms:mock", "missing")
    payload = row.payload or {}
    return (
        {
            "found": True,
            "event_id": row.event_id,
            "sku": row.sku,
            "warehouse_code": row.warehouse_code,
            "batch_id": row.batch_id,
            "actual_qty": row.qty,
            "book_qty": payload.get("book_qty"),
            "count_task_id": payload.get("count_task_id"),
            "occurred_at": row.occurred_at.isoformat(),
        },
        _src(ctx, "wms:mock"),
    )


# ---------------------------------------------------------------------------
# A3 库龄
# ---------------------------------------------------------------------------
def get_batch_aging(
    ctx: ToolContext,
    sku: str | None = None,
    warehouse_code: str | None = None,
    threshold_days: int = 90,
) -> tuple[list[dict], SourceMeta]:
    rows = snapshot_service.position_rows(ctx.session, sku, warehouse_code)
    ids = [row["batch_id"] for row in rows]
    codes: dict[str, str] = {}
    if ids:
        codes = dict(ctx.session.execute(select(Batch.id, Batch.batch_no).where(Batch.id.in_(ids))).all())
    data = [
        {
            "batch_id": row["batch_id"],
            "batch_no": codes.get(row["batch_id"]),
            "sku": row["sku"],
            "warehouse_code": row["warehouse_code"],
            "qty": row["available_qty"] + row["reserved_qty"] + row["unsellable_qty"] + row["frozen_qty"],
            "available_qty": row["available_qty"],
            "reserved_qty": row["reserved_qty"],
            "unsellable_qty": row["unsellable_qty"],
            "age_days": row["age_days"],
            "age_days_platform": row["age_days_platform"],
            "first_received_at": row["first_received_at"].isoformat() if row["first_received_at"] else None,
            "amount": f"{q4(row['amount']):.4f}",
            "currency": row["currency"],
            "over_threshold": row["age_days"] > threshold_days,
        }
        for row in rows
    ]
    return data, _src(ctx, "wms:mock", "ok" if data else "missing")


def get_sellable_status(ctx: ToolContext, batch_ids: list[str]) -> tuple[list[dict], SourceMeta]:
    if not batch_ids:
        return [], _src(ctx, "wms:mock", "missing")
    rows = ctx.session.execute(select(BatchSegment).where(BatchSegment.batch_id.in_(batch_ids))).scalars().all()
    grouped: dict[str, list[BatchSegment]] = {}
    for row in rows:
        grouped.setdefault(row.batch_id, []).append(row)
    data = []
    for batch_id in batch_ids:
        segments = grouped.get(batch_id, [])
        unsellable = sum(seg.qty for seg in segments if seg.sellable_status == "unsellable")
        available = sum(seg.qty for seg in segments if seg.sellable_status == "available")
        data.append(
            {
                "batch_id": batch_id,
                "available_qty": available,
                "unsellable_qty": unsellable,
                "status": "unsellable" if unsellable and not available else ("partial" if unsellable else "available"),
                "reason": "含残次/待质检库存，禁止进入促销池" if unsellable else "",
            }
        )
    return data, _src(ctx, "wms:mock")


def get_demand_signal(ctx: ToolContext, sku: str, warehouse_code: str | None = None) -> tuple[dict, SourceMeta]:
    velocity, source = get_sales_velocity(ctx, sku, warehouse_code, [7, 14, 30])
    daily_7 = velocity[0]["daily_qty"] if velocity else 0
    daily_30 = velocity[-1]["daily_qty"] if velocity else 0
    trend = "flat"
    if daily_30 and daily_7 > daily_30 * 1.1:
        trend = "up"
    elif daily_30 and daily_7 < daily_30 * 0.9:
        trend = "down"
    head = velocity[0] if velocity else {}
    return {
        "daily_qty": daily_7,
        "trend": trend,
        "basis": head.get("basis", "no_sample"),
        "stockout_days": head.get("censored_days", 0),
        "source": "bi:mock",
        "windows": velocity,
    }, source


def get_listing_status(ctx: ToolContext, sku: str) -> tuple[dict, SourceMeta]:
    mapping = ctx.session.execute(select(ProductMapping).where(ProductMapping.sku == sku).limit(1)).scalar_one_or_none()
    if mapping is None:
        return {"listing_state": "unknown", "variant_state": "unknown", "buybox_rate": 0}, _src(
            ctx, "erp:mock", "missing"
        )
    state = "active" if mapping.status == "active" else mapping.status
    return (
        {
            "listing_state": state,
            "variant_state": "complete" if mapping.variant_group else "single",
            "buybox_rate": 0.92 if state == "active" else 0.0,
            "marketplace": mapping.marketplace,
        },
        _src(ctx, "erp:mock"),
    )


def get_return_reasons(ctx: ToolContext, sku: str, days: int = 30) -> tuple[list[dict], SourceMeta]:
    since = ctx.clock.now() - timedelta(days=days)
    rows = ctx.session.execute(
        select(ReturnCase.reason_code, func.count(ReturnCase.id))
        .where(ReturnCase.sku == sku, ReturnCase.created_at >= since)
        .group_by(ReturnCase.reason_code)
    ).all()
    data = [{"reason_code": code or "UNKNOWN", "count": int(count)} for code, count in rows]
    return data, _src(ctx, "oms:mock", "ok" if data else "partial")


# ---------------------------------------------------------------------------
# A4 退货
# ---------------------------------------------------------------------------
def get_return_case(ctx: ToolContext, rma_no: str | None = None, case_id: str | None = None) -> tuple[dict, SourceMeta]:
    stmt = select(ReturnCase)
    if case_id:
        stmt = stmt.where(ReturnCase.id == case_id)
    else:
        stmt = stmt.where(ReturnCase.rma_no == rma_no)
    row = ctx.session.execute(stmt).scalar_one_or_none()
    if row is None:
        return {"found": False}, _src(ctx, "oms:mock", "missing")
    qc = ctx.session.execute(
        select(QcTask).where(QcTask.return_case_id == row.id).order_by(QcTask.created_at.desc(), QcTask.id.desc())
    ).scalars().first()
    return (
        {
            "found": True,
            "case_id": row.id,
            "rma_no": row.rma_no,
            "order_no": row.order_no,
            "sku": row.sku,
            "warehouse_code": row.warehouse_code,
            "batch_id": row.batch_id,
            "qty": row.qty,
            "refund_status": row.refund_status,
            "physical_status": row.physical_status,
            "qc_status": row.qc_status,
            "reason_code": row.reason_code,
            "reason_text_masked": row.reason_text_masked,
            "image_score": float(row.image_score) if row.image_score is not None else None,
            "image_score_source": row.image_score_source,
            "proposed_grading": row.proposed_grading,
            "final_grading": row.final_grading,
            "net_recovery": f"{q4(row.net_recovery):.4f}" if row.net_recovery is not None else None,
            "currency": row.currency,
            "qc_task": {"id": qc.id, "status": qc.status} if qc else None,
            "received_at": row.received_at.isoformat() if row.received_at else None,
        },
        _src(ctx, "oms:mock"),
    )


def analyze_return_image(ctx: ToolContext, case_id: str, images: list[str] | None = None) -> tuple[dict, SourceMeta]:
    """外观图像辅助分。MVP 用数据集里的 mock 分，接口与真实视觉模型一致（可插拔）。"""
    row = ctx.session.execute(select(ReturnCase).where(ReturnCase.id == case_id)).scalar_one_or_none()
    if row is None:
        return {"found": False, "score": None, "labels": []}, _src(ctx, "vision:mock", "missing")
    score = float(row.image_score) if row.image_score is not None else 0.5
    labels = []
    if score >= 0.75:
        labels = ["外观完好", "原包装完整"]
    elif score >= 0.55:
        labels = ["包装破损", "配件齐全"]
    else:
        labels = ["外观明显破损", "疑似功能异常"]
    return (
        {
            "found": True,
            "case_id": case_id,
            "score": round(score, 2),
            "labels": labels,
            "source": row.image_score_source or "mock",
            "images": images or [],
            "requires_manual_check": score < 0.65,
        },
        _src(ctx, "vision:mock"),
    )


def get_return_reason_text(ctx: ToolContext, case_id: str) -> tuple[dict, SourceMeta]:
    row = ctx.session.execute(select(ReturnCase).where(ReturnCase.id == case_id)).scalar_one_or_none()
    if row is None:
        return {"found": False}, _src(ctx, "oms:mock", "missing")
    return (
        {
            "found": True,
            "reason_code": row.reason_code,
            "reason_text_masked": row.reason_text_masked,
            "pii_free": True,
        },
        _src(ctx, "oms:mock"),
    )


# ---------------------------------------------------------------------------
# 派生查询（工作台 / 补货风险列表）
# ---------------------------------------------------------------------------
def latest_discrepancy_cases(ctx: ToolContext, limit: int = 20) -> list[dict]:
    rows = ctx.session.execute(
        select(DiscrepancyCase).order_by(DiscrepancyCase.detected_at.desc(), DiscrepancyCase.id.desc()).limit(limit)
    ).scalars().all()
    return [
        {
            "case_id": row.id,
            "case_no": row.case_no,
            "sku": row.sku,
            "warehouse_code": row.warehouse_code,
            "batch_id": row.batch_id,
            "diff_qty": row.diff_qty,
            "diff_amount": f"{q4(row.diff_amount):.4f}",
            "currency": row.currency,
            "duration_days": row.duration_days,
            "status": row.status,
            "trust_score": float(row.trust_score) if row.trust_score is not None else None,
        }
        for row in rows
    ]


def discrepancy_detail(ctx: ToolContext, case_id: str) -> dict | None:
    row = ctx.session.execute(select(DiscrepancyCase).where(DiscrepancyCase.id == case_id)).scalar_one_or_none()
    if row is None:
        return None
    hypotheses = ctx.session.execute(
        select(DiscrepancyHypothesis)
        .where(DiscrepancyHypothesis.case_id == case_id)
        .order_by(DiscrepancyHypothesis.rank_no)
    ).scalars().all()
    segments = ctx.session.execute(select(BatchSegment).where(BatchSegment.batch_id == row.batch_id)).scalars().all()
    reserved = sum(seg.qty for seg in segments if seg.sellable_status == "reserved")
    return {
        "case_id": row.id,
        "case_no": row.case_no,
        "sku": row.sku,
        "warehouse_code": row.warehouse_code,
        "batch_id": row.batch_id,
        "book_qty": row.book_qty,
        "actual_qty": row.actual_qty,
        "diff_qty": row.diff_qty,
        "diff_amount": {"amount": f"{q4(row.diff_amount):.4f}", "currency": row.currency},
        "duration_days": row.duration_days,
        "calibers": {"platform": row.book_qty, "wms": row.actual_qty, "oms": row.book_qty, "om_reserved": reserved},
        "trust_score": float(row.trust_score) if row.trust_score is not None else None,
        "status": row.status,
        "resolution": row.resolution,
        "detected_at": row.detected_at.isoformat(),
        "snapshot_version": row.snapshot_version,
        "hypotheses": [
            {
                "rank": hyp.rank_no,
                "code": hyp.code,
                "statement": hyp.statement,
                "score": float(hyp.score),
                "support": hyp.support_refs or [],
                "falsify_if": hyp.falsify_if,
            }
            for hyp in hypotheses
        ],
    }


def risk_rows(ctx: ToolContext, warehouse_code: str | None = None) -> list[dict]:
    """补货风险扫描：每个 (sku, 仓) 一行。确定性计算，不含 LLM。"""
    from core.calc import calc_coverage_days, simulate_daily_balance

    # snapshot_version 在 WHERE 里已经锁定成当前版本，所以不必再 SELECT + GROUP BY。
    # 原来把它放进 select 却漏在 group_by 里：SQLite 允许（它按"取值随便挑一行"处理），
    # PG 直接报 GroupingError。这类"单库能跑、换库就炸"的写法，靠读代码很难发现。
    version = snapshot_service.current_version(ctx.session)
    rows = ctx.session.execute(
        select(InventorySnapshotLine.sku, InventorySnapshotLine.warehouse_code)
        .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
        .where(InventorySnapshot.snapshot_version == version)
        .group_by(InventorySnapshotLine.sku, InventorySnapshotLine.warehouse_code)
    ).all()
    output: list[dict] = []
    for sku, warehouse in rows:
        if warehouse_code and warehouse != warehouse_code:
            continue
        summary = snapshot_service.position_summary(ctx.session, sku, warehouse)
        velocity, _ = get_sales_velocity(ctx, sku, warehouse, [7])
        daily = velocity[0]["daily_qty"] if velocity else 0
        coverage = calc_coverage_days(summary["available_qty"], daily, window_days=7)
        inbound, _ = get_inbound_orders(ctx, sku, warehouse)
        events = [
            {
                "date": date.fromisoformat(item["expected_sellable_date"]),
                "qty": item["qty_open"],
                "po_no": item["po_no"],
            }
            for item in inbound
            if item["expected_sellable_date"]
        ]
        from core.calc.balance import InboundEvent

        balance = simulate_daily_balance(
            start_qty=summary["available_qty"],
            inbound=[InboundEvent(**event) for event in events],
            daily_demand=[daily] * 60,
            horizon_days=60,
            as_of=ctx.clock.today(),
        )
        level = "green"
        if coverage.value is not None and coverage.value <= 14:
            level = "red"
        elif coverage.value is not None and coverage.value <= 30:
            level = "yellow"
        output.append(
            {
                "sku": sku,
                "warehouse_code": warehouse,
                "available_qty": summary["available_qty"],
                "in_transit_qty": summary["in_transit_qty"],
                "daily_qty": daily,
                "coverage_days": coverage.value,
                "gap_date": balance.first_gap_date.isoformat() if balance.first_gap_date else None,
                "gap_qty": balance.first_gap_qty,
                "level": level,
                "snapshot_version": version,
            }
        )
    output.sort(key=lambda item: (item["coverage_days"] is None, item["coverage_days"] or 10**6))
    return output


def trust_score(ctx: ToolContext) -> float:
    """库存可信度：有未闭环差异则扣分，权重简单可解释。"""
    total = ctx.session.execute(select(func.count(DiscrepancyCase.id))).scalar_one()
    open_cases = ctx.session.execute(
        select(func.count(DiscrepancyCase.id)).where(DiscrepancyCase.status.in_(["open", "reviewing"]))
    ).scalar_one()
    if total == 0:
        return 0.95
    return round(max(0.5, 1 - 0.25 * open_cases), 2)


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value else None


def decimal_str(value: Decimal | float | int | None) -> str:
    return f"{q4(value or 0):.4f}"


__all__: list[str] = [
    "Batch",
    "analyze_return_image",
    "get_batch_aging",
    "get_count_result",
    "get_demand_signal",
    "get_inbound_orders",
    "get_inventory_position",
    "get_ledger_events",
    "get_listing_status",
    "get_operation_logs",
    "get_promotion_plan",
    "get_return_case",
    "get_return_reason_text",
    "get_return_reasons",
    "get_sales_velocity",
    "get_sellable_status",
    "get_stock_snapshot",
    "get_supplier_leadtime",
    "latest_discrepancy_cases",
    "discrepancy_detail",
    "risk_rows",
    "trust_score",
]
