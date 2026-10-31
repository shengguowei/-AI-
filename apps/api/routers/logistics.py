"""物流部：在途批次、ETA 变更、入仓及时率。

物流域没有独立的运输表，在途信息的载体是 `inbound_order_line`：一张采购单
按 SKU 拆行，每行带 `mode` / `expected_arrival_date` / `qty_shipped` / `qty_received`。
这在业务上是对的——"在途"本来就是"采购单里已发未到的那部分"，另建一张
shipment 表会立刻产生两张表谁是真值的问题。

因此这个模块**只读聚合 + 一个有约束的写操作（改 ETA）**，不加新表。
ETA 变更必须留痕：它是断货推演的关键输入，被人随手改掉而没人知道，
补货建议就会连续几天给出错误结论。
"""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import ActionLog, InboundOrder, InboundOrderLine, Supplier
from core.db.sequence import next_code
from core.errors import invalid_argument, not_found
from core.ids import ulid
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/logistics", tags=["logistics"], dependencies=[Depends(require_any("logistics:read"))]
)

MODE_LABELS = {
    "sea": "海运整柜",
    "air": "空运",
    "express": "快递",
    "rail": "铁路",
    "truck": "陆运",
}

# 在途超过这个天数视为"长尾"，需要单独盯：正常海运 35 天，60 天还没到
# 基本就是甩柜、清关扣货或者单据问题，不是"再等等"能解决的。
LONG_TRANSIT_DAYS = 60


class EtaRequest(BaseModel):
    expected_arrival_date: date = Field(description="新的预计到货日")
    reason: str = Field(min_length=3, description="变更原因，必填")


def _risk_rows_by_sku(ctx: Ctx) -> dict[tuple[str, str], dict]:
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    return {(row["sku"], row["warehouse_code"]): row for row in query_tools.risk_rows(tool_ctx)}


@router.get("/shipments")
def shipments(
    ctx: Ctx,
    status: str | None = Query(None, description="按行状态过滤：open / in_transit / received"),
    mode: str | None = None,
) -> dict:
    """在途批次明细。一行 = 一张采购单的一个 SKU。"""
    ctx.require("read")
    stmt = (
        select(InboundOrderLine, InboundOrder, Supplier)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .outerjoin(Supplier, Supplier.id == InboundOrder.supplier_id)
        .order_by(InboundOrderLine.expected_arrival_date)
    )
    if mode:
        stmt = stmt.where(InboundOrderLine.mode == mode)
    if status:
        stmt = stmt.where(InboundOrderLine.status == status)
    today = ctx.clock.today()
    risks = _risk_rows_by_sku(ctx)
    items = []
    for line, order, supplier in ctx.session.execute(stmt).all():
        eta = line.expected_arrival_date
        etd = order.created_at.date()
        open_qty = line.qty_ordered - line.qty_received
        delay_days = max(0, (today - eta).days) if eta and eta < today and line.status != "received" else 0
        transit_days = (today - etd).days
        risk = risks.get((line.sku, order.warehouse_code))
        # 到货日晚于缺口日 → 这批货救不了这次断货，需要另外的动作（调拨/加急空运）。
        # 只显示"在途 500 件"而不说"但它赶不上"，是物流页面最常见的误导。
        covers_gap = True
        if risk and risk.get("gap_date") and eta:
            covers_gap = eta.isoformat() <= risk["gap_date"]
        items.append(
            {
                "line_id": line.id,
                "po_no": order.po_no,
                "sku": line.sku,
                "warehouse_code": order.warehouse_code,
                "supplier": {"code": supplier.code if supplier else None, "name": supplier.name if supplier else None},
                "mode": line.mode,
                "mode_label": MODE_LABELS.get(line.mode, line.mode),
                "status": line.status,
                "order_status": order.status,
                "qty_ordered": line.qty_ordered,
                "qty_shipped": line.qty_shipped,
                "qty_received": line.qty_received,
                "qty_open": open_qty,
                "etd": etd.isoformat(),
                "eta": eta.isoformat() if eta else None,
                "expected_sellable_date": line.expected_sellable_date.isoformat()
                if line.expected_sellable_date
                else None,
                "transit_days": transit_days,
                "delay_days": delay_days,
                "long_transit": transit_days > LONG_TRANSIT_DAYS and line.status != "received",
                "covers_gap": covers_gap,
                "gap_date": risk.get("gap_date") if risk else None,
                "coverage_days": risk.get("coverage_days") if risk else None,
                "level": risk.get("level") if risk else None,
            }
        )
    delayed = [item for item in items if item["delay_days"] > 0]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "line_count": len(items),
                "in_transit_qty": sum(item["qty_open"] for item in items),
                "delayed_count": len(delayed),
                "max_delay_days": max((item["delay_days"] for item in items), default=0),
                "cannot_cover_gap": len([item for item in items if not item["covers_gap"]]),
            },
        },
    )


@router.get("/eta-risk")
def eta_risk(ctx: Ctx) -> dict:
    """ETA 变更对断货日的影响：按 SKU × 仓给出"靠这批货能不能接上"。"""
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    risks = query_tools.risk_rows(tool_ctx)
    items = []
    for risk in risks:
        inbound = query_tools.get_inbound_orders(tool_ctx, risk["sku"], risk["warehouse_code"])[0]
        arrivals = [
            {
                "po_no": row["po_no"],
                "eta": row.get("expected_sellable_date") or row.get("expected_arrival_date"),
                "qty_open": row["qty_open"],
            }
            for row in inbound
        ]
        first = min((item["eta"] for item in arrivals if item["eta"]), default=None)
        verdict = "no_inbound"
        if first and risk.get("gap_date"):
            verdict = "covers" if first <= risk["gap_date"] else "too_late"
        elif first:
            verdict = "no_gap"
        elif not risk.get("gap_date"):
            verdict = "no_gap"
        items.append(
            {
                "sku": risk["sku"],
                "warehouse_code": risk["warehouse_code"],
                "level": risk["level"],
                "available_qty": risk["available_qty"],
                "daily_qty": risk["daily_qty"],
                "coverage_days": risk["coverage_days"],
                "gap_date": risk["gap_date"],
                "gap_qty": risk["gap_qty"],
                "first_eta": first,
                "inbound_qty": sum(item["qty_open"] for item in arrivals),
                "arrivals": arrivals,
                "verdict": verdict,
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "too_late": len([item for item in items if item["verdict"] == "too_late"]),
                "no_inbound": len([item for item in items if item["verdict"] == "no_inbound"]),
                "covers": len([item for item in items if item["verdict"] == "covers"]),
            },
        },
    )


@router.post("/shipments/{line_id}/eta")
def update_eta(ctx: Ctx, line_id: str, payload: EtaRequest) -> dict:
    """登记 ETA 变更。这是物流部唯一能写的位置，改的是"预计到货"，不是"已到货"。"""
    ctx.require("draft")
    ctx.require_perm("logistics:track")
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("在途批次", line_id)
    if line.status == "received":
        raise invalid_argument("该批次已收货，不能再改预计到货日", line_id=line_id)
    before = line.expected_arrival_date
    if before == payload.expected_arrival_date:
        raise invalid_argument("新的预计到货日与当前一致", eta=payload.expected_arrival_date.isoformat())
    line.expected_arrival_date = payload.expected_arrival_date
    line.expected_sellable_date = payload.expected_arrival_date + timedelta(days=3)
    line.updated_at = ctx.clock.now()
    ctx.session.flush()
    ctx.session.add(
        ActionLog(
            id=ulid(),
            log_no=next_code(ctx.session, "action_log", prefix="ALOG", width=6),
            decision="eta_updated",
            decision_by=ctx.actor,
            decision_at=ctx.clock.now(),
            evidence={
                "line_id": line_id,
                "sku": line.sku,
                "before": before.isoformat() if before else None,
                "after": payload.expected_arrival_date.isoformat(),
                "reason": payload.reason,
            },
            trace_id=ctx.trace_id,
            created_at=ctx.clock.now(),
        )
    )
    return respond(
        ctx,
        {
            "line_id": line_id,
            "sku": line.sku,
            "before": before.isoformat() if before else None,
            "eta": line.expected_arrival_date.isoformat(),
            "expected_sellable_date": line.expected_sellable_date.isoformat(),
            "delay_days": max(0, (ctx.clock.today() - line.expected_arrival_date).days),
            "note": "ETA 变更已记入审计；补货建议下次计算会采用新日期",
        },
    )


@router.get("/inbound-performance")
def inbound_performance(ctx: Ctx) -> dict:
    """入仓及时率：按供应商与运输方式，看"承诺的"和"实际到的"差多少。"""
    ctx.require("read")
    today = ctx.clock.today()
    rows = ctx.session.execute(
        select(InboundOrderLine, InboundOrder, Supplier)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .outerjoin(Supplier, Supplier.id == InboundOrder.supplier_id)
    ).all()
    buckets: dict[str, dict] = {}
    for line, _order, supplier in rows:
        key = supplier.code if supplier else "UNKNOWN"
        bucket = buckets.setdefault(
            key,
            {
                "supplier_code": key,
                "supplier_name": supplier.name if supplier else "未知供应商",
                "total": 0,
                "delayed": 0,
                "received": 0,
                "qty_open": 0,
            },
        )
        bucket["total"] += 1
        bucket["qty_open"] += max(0, line.qty_ordered - line.qty_received)
        if line.status == "received":
            bucket["received"] += 1
        elif line.expected_arrival_date and line.expected_arrival_date < today:
            bucket["delayed"] += 1
    items = []
    for bucket in buckets.values():
        on_time = bucket["total"] - bucket["delayed"]
        items.append(
            {
                **bucket,
                "on_time_rate": round(on_time / bucket["total"], 3) if bucket["total"] else 0,
            }
        )
    items.sort(key=lambda item: item["on_time_rate"])
    by_mode = {
        MODE_LABELS.get(mode, mode): {
            "lines": int(count),
            "qty_open": int(qty or 0),
        }
        for mode, count, qty in ctx.session.execute(
            select(
                InboundOrderLine.mode,
                func.count(InboundOrderLine.id),
                func.coalesce(func.sum(InboundOrderLine.qty_ordered - InboundOrderLine.qty_received), 0),
            ).group_by(InboundOrderLine.mode)
        ).all()
    }
    return respond(ctx, {"items": items, "by_mode": by_mode})
