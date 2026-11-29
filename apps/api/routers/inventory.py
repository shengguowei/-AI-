"""库存查询：持仓、流水、批次、快照。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import Batch, InventoryLedger, InventorySnapshot
from core.domain import snapshot as snapshot_service

router = APIRouter(
    prefix="/inventory", tags=["inventory"], dependencies=[Depends(require_any("inventory:read"))]
)


@router.get("/positions")
def positions(
    ctx: Ctx,
    sku: str | None = None,
    warehouse_code: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> dict:
    ctx.require("read")
    rows = snapshot_service.position_rows(ctx.session, sku, warehouse_code)
    total = len(rows)
    start = (page - 1) * page_size
    items = rows[start : start + page_size]
    summary = None
    if sku and warehouse_code:
        summary = snapshot_service.position_summary(ctx.session, sku, warehouse_code)
    return respond(
        ctx,
        {
            "items": [
                {
                    "batch_id": row["batch_id"],
                    "sku": row["sku"],
                    "warehouse_code": row["warehouse_code"],
                    "available_qty": row["available_qty"],
                    "reserved_qty": row["reserved_qty"],
                    "unsellable_qty": row["unsellable_qty"],
                    "frozen_qty": row["frozen_qty"],
                    "in_transit_qty": row["in_transit_qty"],
                    "age_days": row["age_days"],
                    "age_days_platform": row["age_days_platform"],
                    "first_received_at": row["first_received_at"].isoformat() if row["first_received_at"] else None,
                    "amount": f"{row['amount']:.4f}",
                    "currency": row["currency"],
                    "evidence_pk": f"{row['sku']}|{row['warehouse_code']}",
                }
                for row in items
            ],
            "summary": summary,
            "page": page,
            "page_size": page_size,
            "total": total,
        },
    )


@router.get("/ledger")
def ledger(
    ctx: Ctx,
    sku: str | None = None,
    batch_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    ctx.require("read")
    stmt = select(InventoryLedger)
    if sku:
        stmt = stmt.where(InventoryLedger.sku == sku)
    if batch_id:
        stmt = stmt.where(InventoryLedger.batch_id == batch_id)
    rows = ctx.session.execute(
        stmt.order_by(InventoryLedger.occurred_at.desc(), InventoryLedger.id.desc()).limit(limit)
    ).scalars().all()
    return respond(
        ctx,
        [
            {
                "id": row.id,
                "event_id": row.event_id,
                "event_type": row.event_type,
                "sku": row.sku,
                "batch_id": row.batch_id,
                "qty_delta": row.qty_delta,
                "qty_after": row.qty_after,
                "ref_type": row.ref_type,
                "ref_no": row.ref_no,
                "occurred_at": row.occurred_at.isoformat(),
                "source_system": row.source_system,
            }
            for row in rows
        ],
    )


@router.get("/batches")
def batches(ctx: Ctx, sku: str | None = None, warehouse_code: str | None = None) -> dict:
    ctx.require("read")
    stmt = select(Batch)
    if sku:
        stmt = stmt.where(Batch.sku == sku)
    if warehouse_code:
        stmt = stmt.where(Batch.warehouse_code == warehouse_code)
    rows = ctx.session.execute(stmt.order_by(Batch.first_received_at, Batch.id)).scalars().all()
    return respond(
        ctx,
        [
            {
                "batch_id": row.id,
                "batch_no": row.batch_no,
                "sku": row.sku,
                "warehouse_code": row.warehouse_code,
                "first_received_at": row.first_received_at.isoformat(),
                "qty_received": row.qty_received,
                "qty_remaining": row.qty_remaining,
                "unit_cost": f"{row.unit_cost:.4f}",
                "bin_code": row.bin_code,
                "quality_status": row.quality_status,
            }
            for row in rows
        ],
    )


@router.get("/snapshots")
def snapshots(ctx: Ctx, limit: int = Query(20, ge=1, le=100)) -> dict:
    ctx.require("read")
    rows = ctx.session.execute(
        select(InventorySnapshot).order_by(InventorySnapshot.as_of.desc(), InventorySnapshot.id.desc()).limit(limit)
    ).scalars().all()
    current = snapshot_service.current_version(ctx.session)
    return respond(
        ctx,
        [
            {
                "version": row.snapshot_version,
                "as_of": row.as_of.isoformat(),
                "row_count": row.row_count,
                "generated_by": row.generated_by,
                "current": row.snapshot_version == current,
            }
            for row in rows
        ],
    )
