"""库存快照服务：四量的唯一来源。

快照 = 某一时刻所有批次的可用/预留/冻结/不可售分解。所有业务数字都从快照读，
这样「可售 300」能点回一行（`v_inventory_position`），证据链才闭合。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    Batch,
    BatchSegment,
    InboundOrder,
    InboundOrderLine,
    InventorySnapshot,
    InventorySnapshotLine,
)
from core.ids import ulid


def current_snapshot(session: Session) -> InventorySnapshot | None:
    return session.execute(
        select(InventorySnapshot)
        .order_by(
            InventorySnapshot.as_of.desc(),
            InventorySnapshot.created_at.desc(),
            InventorySnapshot.id.desc(),
        )
        .limit(1)
    ).scalar_one_or_none()


def current_version(session: Session) -> str:
    snapshot = current_snapshot(session)
    return snapshot.snapshot_version if snapshot else ""


def _next_version(session: Session, as_of: datetime) -> str:
    count = session.execute(select(func.count(InventorySnapshot.id))).scalar_one()
    stamp = as_of.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"S{stamp}-{count + 1:04d}"


def in_transit_map(session: Session) -> dict[tuple[str, str], int]:
    """在途 = 未收货的采购行数量，按 (sku, warehouse) 归集。"""
    rows = session.execute(
        select(InboundOrderLine.sku, InboundOrder.warehouse_code, InboundOrderLine.qty_open, InboundOrderLine.status)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .where(InboundOrderLine.status.in_(["open", "in_transit", "arrived"]))
    ).all()
    result: dict[tuple[str, str], int] = {}
    for sku, warehouse_code, qty_open, _status in rows:
        key = (sku, warehouse_code)
        result[key] = result.get(key, 0) + int(qty_open or 0)
    return result


def segment_map(session: Session) -> dict[str, dict[str, int]]:
    rows = session.execute(select(BatchSegment.batch_id, BatchSegment.sellable_status, BatchSegment.qty)).all()
    result: dict[str, dict[str, int]] = {}
    for batch_id, status, qty in rows:
        bucket = result.setdefault(batch_id, {"available": 0, "reserved": 0, "frozen": 0, "unsellable": 0})
        bucket[status] = bucket.get(status, 0) + int(qty or 0)
    return result


def _aware(value: datetime) -> datetime:
    """统一成带时区的 UTC。

    SQLite 的 DATETIME 列读回来是 naive，而刚构造出来的对象是 aware；
    两者直接比大小会抛 `can't compare offset-naive and offset-aware`。
    这个错只在"同一批里既有已提交的老批次、又有本次插入的新批次"时出现，
    也就是期初导入这种场景——所以归一化必须在这里做，而不是靠调用方自觉。
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def create_snapshot(
    session: Session,
    as_of: datetime,
    generated_by: str = "manual",
    scope_sku: str | None = None,
    scope_warehouse: str | None = None,
) -> InventorySnapshot:
    as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=UTC)
    version = _next_version(session, as_of)
    snapshot_id = ulid()

    stmt = select(Batch).where(Batch.qty_remaining >= 0)
    if scope_sku:
        stmt = stmt.where(Batch.sku == scope_sku)
    if scope_warehouse:
        stmt = stmt.where(Batch.warehouse_code == scope_warehouse)
    batches = session.execute(stmt.order_by(Batch.first_received_at, Batch.id)).scalars().all()

    segments = segment_map(session)
    transit = in_transit_map(session)
    latest_batch_by_sku: dict[tuple[str, str], Batch] = {}
    for batch in batches:
        key = (batch.sku, batch.warehouse_code)
        current = latest_batch_by_sku.get(key)
        if current is None or _aware(batch.first_received_at) > _aware(current.first_received_at):
            latest_batch_by_sku[key] = batch

    # 快照是 append-only 表：row_count 必须随首插写入，不能事后 UPDATE
    lines: list[InventorySnapshotLine] = []
    for batch in batches:
        seg = segments.get(batch.id, {})
        first_received = batch.first_received_at
        if first_received.tzinfo is None:
            first_received = first_received.replace(tzinfo=UTC)
        age_days = max((as_of.date() - first_received.date()).days, 0)
        in_transit = 0
        key = (batch.sku, batch.warehouse_code)
        if latest_batch_by_sku.get(key) is batch:
            in_transit = transit.get((batch.sku, batch.warehouse_code), 0)
        lines.append(
            InventorySnapshotLine(
                id=ulid(),
                snapshot_id=snapshot_id,
                batch_id=batch.id,
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                available_qty=int(seg.get("available", 0)),
                reserved_qty=int(seg.get("reserved", 0)),
                unsellable_qty=int(seg.get("unsellable", 0)),
                frozen_qty=int(seg.get("frozen", 0)),
                in_transit_qty=in_transit,
                age_days=age_days,
                age_days_platform=max(age_days - 3, 0) if age_days else 0,
                first_received_at=first_received,
                amount=batch.unit_cost * int(batch.qty_remaining),
                currency=batch.currency,
                quality_flag="ok",
                created_at=datetime.now(UTC),
            )
        )

    snapshot = InventorySnapshot(
        id=snapshot_id,
        snapshot_version=version,
        as_of=as_of,
        scope_sku=scope_sku,
        scope_warehouse=scope_warehouse,
        generated_by=generated_by,
        row_count=len(lines),
        created_at=datetime.now(UTC),
    )
    session.add(snapshot)
    session.flush()

    for line in lines:
        session.add(line)
    session.flush()
    return snapshot


def position_rows(session: Session, sku: str | None = None, warehouse_code: str | None = None) -> list[dict]:
    version = current_version(session)
    if not version:
        return []
    stmt = select(InventorySnapshotLine).join(
        InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id
    ).where(InventorySnapshot.snapshot_version == version)
    if sku:
        stmt = stmt.where(InventorySnapshotLine.sku == sku)
    if warehouse_code:
        stmt = stmt.where(InventorySnapshotLine.warehouse_code == warehouse_code)
    lines = session.execute(stmt.order_by(InventorySnapshotLine.age_days.desc())).scalars().all()
    return [
        {
            "batch_id": line.batch_id,
            "sku": line.sku,
            "warehouse_code": line.warehouse_code,
            "available_qty": line.available_qty,
            "reserved_qty": line.reserved_qty,
            "unsellable_qty": line.unsellable_qty,
            "frozen_qty": line.frozen_qty,
            "in_transit_qty": line.in_transit_qty,
            "age_days": line.age_days,
            "age_days_platform": line.age_days_platform,
            "first_received_at": line.first_received_at,
            "amount": line.amount,
            "currency": line.currency,
            "quality_flag": line.quality_flag,
            "snapshot_version": version,
        }
        for line in lines
    ]


def position_summary(session: Session, sku: str, warehouse_code: str) -> dict:
    rows = position_rows(session, sku, warehouse_code)
    version = current_version(session)
    return {
        "sku": sku,
        "warehouse_code": warehouse_code,
        "available_qty": sum(row["available_qty"] for row in rows),
        "reserved_qty": sum(row["reserved_qty"] for row in rows),
        "unsellable_qty": sum(row["unsellable_qty"] for row in rows),
        "frozen_qty": sum(row["frozen_qty"] for row in rows),
        "in_transit_qty": sum(row["in_transit_qty"] for row in rows),
        "on_hand_qty": sum(row["available_qty"] + row["reserved_qty"] + row["unsellable_qty"] + row["frozen_qty"] for row in rows),
        "amount": sum((row["amount"] for row in rows), start=0),
        "snapshot_version": version,
        "as_of": current_snapshot(session).as_of if version else None,
        "batch_count": len(rows),
        "min_age_days": min((row["age_days"] for row in rows), default=0),
        "max_age_days": max((row["age_days"] for row in rows), default=0),
    }


def ensure_snapshot(session: Session, clock) -> InventorySnapshot:
    snapshot = current_snapshot(session)
    if snapshot is None:
        snapshot = create_snapshot(session, clock.now(), generated_by="bootstrap")
    return snapshot


def as_of_date(session: Session, clock) -> date:
    snapshot = current_snapshot(session)
    if snapshot and snapshot.as_of:
        value = snapshot.as_of
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).date()
    return clock.today()
