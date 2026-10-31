"""补货（A1）：风险列表、批量扫描、推演沙盘。"""

from __future__ import annotations

import time
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.calc import InboundEvent, simulate_daily_balance
from core.domain import snapshot as snapshot_service
from core.tools import query as query_tools
from core.tools.action import ActionService
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/replenishment", tags=["replenishment"], dependencies=[Depends(require_any("replenishment:read"))]
)


class ScanRequest(BaseModel):
    warehouse_code: str | None = None
    sku_scope: str = "all"
    level_filter: list[str] = Field(default_factory=lambda: ["red", "yellow"])
    as_of: date | None = None
    create_drafts: bool = True


class SimulateOverride(BaseModel):
    po_no: str | None = None
    qty: int | None = None
    expected_sellable_date: date | None = None


class SimulateRequest(BaseModel):
    sku: str
    warehouse_code: str = "WH-A"
    overrides: list[SimulateOverride] = Field(default_factory=list)
    new_purchase: dict[str, Any] | None = None
    horizon_days: int = 60


@router.get("/risks")
def risks(
    ctx: Ctx,
    level: list[str] | None = Query(None),
    warehouse_code: str | None = None,
    q: str | None = None,
    sort: str = "coverage_days",
) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    rows = query_tools.risk_rows(tool_ctx, warehouse_code)
    if level:
        rows = [row for row in rows if row["level"] in level]
    if q:
        rows = [row for row in rows if q.upper() in row["sku"].upper()]
    if sort == "-coverage_days":
        rows.sort(key=lambda item: -(item["coverage_days"] or 0))
    return respond(ctx, {"items": rows, "total": len(rows)})


@router.post("/scans")
def scans(ctx: Ctx, payload: ScanRequest | None = None) -> dict:
    ctx.require("draft")
    started = time.perf_counter()
    payload = payload or ScanRequest()
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings, agent="inventory_risk")
    rows = query_tools.risk_rows(tool_ctx, payload.warehouse_code)
    red = [row for row in rows if row["level"] == "red"]
    yellow = [row for row in rows if row["level"] == "yellow"]
    green = [row for row in rows if row["level"] == "green"]

    drafts_created = 0
    skipped = 0
    service = ActionService(ctx.session, ctx.clock)
    for row in red:
        if row["sku"] not in payload.level_filter and "red" not in payload.level_filter:
            continue
        if not payload.create_drafts:
            continue
        result = service.create(
            action_type="purchase_request",
            payload={
                "sku": row["sku"],
                "qty": max(int(row["daily_qty"] * 14) // 50 * 50, 50),
                "warehouse_code": row["warehouse_code"],
                "expected_sellable_date": (ctx.clock.today()).isoformat(),
                "source": "scan",
            },
            agent="inventory_risk",
            snapshot_version=snapshot_service.current_version(ctx.session),
            business_key=f"{row['sku']}:{row['warehouse_code']}",
            amount=Decimal("0"),
        )
        if result.get("duplicate"):
            skipped += 1
        else:
            drafts_created += 1
    elapsed = int((time.perf_counter() - started) * 1000)
    return respond(
        ctx,
        {
            "scan_id": f"SC-{ctx.trace_id[:6]}",
            "scanned": len(rows),
            "red": len(red),
            "yellow": len(yellow),
            "green": len(green),
            "elapsed_ms": elapsed,
            "drafts_created": drafts_created,
            "skipped_by_dedup": skipped,
            "as_of": (payload.as_of or ctx.clock.today()).isoformat(),
        },
        elapsed_ms=elapsed,
    )


@router.post("/simulate")
def simulate(ctx: Ctx, payload: SimulateRequest) -> dict:
    """P2 沙盘：拖动到货日/数量实时看缺口。不写库、不生成草稿。"""
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    position = query_tools.get_inventory_position(tool_ctx, payload.sku, payload.warehouse_code)[0]
    velocity = query_tools.get_sales_velocity(tool_ctx, payload.sku, payload.warehouse_code, [7])[0]
    inbound = query_tools.get_inbound_orders(tool_ctx, payload.sku, payload.warehouse_code)[0]

    override_map = {item.po_no: item for item in payload.overrides if item.po_no}
    events: list[InboundEvent] = []
    for item in inbound:
        override = override_map.get(item["po_no"])
        sellable = item["expected_sellable_date"]
        qty = int(item["qty_open"])
        if override:
            sellable = override.expected_sellable_date.isoformat() if override.expected_sellable_date else sellable
            qty = int(override.qty if override.qty is not None else qty)
        if sellable:
            events.append(InboundEvent(date=date.fromisoformat(sellable), qty=qty, po_no=item["po_no"]))
    if payload.new_purchase:
        purchase = payload.new_purchase
        sellable = purchase.get("expected_sellable_date")
        if sellable:
            events.append(
                InboundEvent(
                    date=sellable if isinstance(sellable, date) else date.fromisoformat(str(sellable)),
                    qty=int(purchase.get("qty", 0)),
                    po_no=purchase.get("po_no", "NEW-PO"),
                    note=purchase.get("mode", "normal"),
                )
            )

    horizon = max(1, min(int(payload.horizon_days or 60), 180))
    daily = float(velocity["daily_qty"])
    result = simulate_daily_balance(
        start_qty=position["available_qty"],
        inbound=events,
        daily_demand=[daily] * horizon,
        horizon_days=horizon,
        as_of=ctx.clock.today(),
    )
    return respond(
        ctx,
        {
            "note": "series 为每日日终净库存；as_of 为 day 0",
            "sku": payload.sku,
            "warehouse_code": payload.warehouse_code,
            "available_qty": position["available_qty"],
            "daily_qty": daily,
            "series": [point.model_dump(mode="json") for point in result.series],
            "gap_days": result.gap_days,
            "first_gap_date": result.first_gap_date.isoformat() if result.first_gap_date else None,
            "first_gap_day": result.gap_start_offset,
            "first_gap_qty": result.first_gap_qty,
            "gap_qty_total": result.gap_qty_total,
            "horizon_days": horizon,
            "infeasible": False,
            "conflicts": [],
            "inputs": result.inputs,
        },
    )
