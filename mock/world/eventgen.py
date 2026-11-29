"""世界推进：时间旅行 = 逐日重放事件 + 生成快照。

只改日期字段是最常见的假仿真：在途不会转可售、库龄不会增长、B(t) 不会变化。
所以推进必须真的产生收货/出库/移库事件，并重建快照。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    Batch,
    BatchSegment,
    InboundOrder,
    InboundOrderLine,
    InventoryLedger,
    SalesDaily,
)
from core.domain import snapshot as snapshot_service
from core.ids import ulid


def _demand_by_sku(session: Session, sku: str, warehouse_code: str) -> int:
    """当日需求 = 最近 30 天「有货日」均值。

    不能用最近 7 天均值：一旦缺货，7 天里全是 0，需求会被误判成 0，
    于是重放到第 20 天时 Agent 反而看不到风险——这正是假仿真的典型症状。
    """
    rows = session.execute(
        select(SalesDaily.qty)
        .where(SalesDaily.sku == sku, SalesDaily.warehouse_code == warehouse_code)
        .order_by(SalesDaily.stat_date.desc(), SalesDaily.id.desc())
        .limit(30)
    ).scalars().all()
    if not rows:
        return 0
    on_sale = [int(qty) for qty in rows if qty and qty > 0]
    if len(on_sale) >= 3:
        return int(round(sum(on_sale) / len(on_sale)))
    return int(round(sum(rows[:7]) / max(len(rows[:7]), 1)))


def _consume(session: Session, sku: str, warehouse_code: str, qty: int, at: datetime) -> int:
    if qty <= 0:
        return 0
    batches = session.execute(
        select(Batch)
        .where(Batch.sku == sku, Batch.warehouse_code == warehouse_code)
        .order_by(Batch.first_received_at, Batch.id)
    ).scalars().all()
    remaining = qty
    consumed = 0
    for batch in batches:
        if remaining <= 0:
            break
        segments = session.execute(
            select(BatchSegment)
            .where(BatchSegment.batch_id == batch.id, BatchSegment.sellable_status == "available")
            .order_by(BatchSegment.created_at, BatchSegment.id)
        ).scalars().all()
        for segment in segments:
            if remaining <= 0:
                break
            take = min(remaining, segment.qty)
            if take <= 0:
                continue
            segment.qty -= take
            batch.qty_remaining -= take
            remaining -= take
            consumed += take
            session.add(
                InventoryLedger(
                    id=ulid(),
                    event_id=f"evt_{ulid()}",
                    sku=sku,
                    warehouse_code=warehouse_code,
                    batch_id=batch.id,
                    event_type="issue",
                    qty_delta=-take,
                    qty_after=int(batch.qty_remaining),
                    ref_type="order",
                    ref_no=f"ORD-{at.strftime('%m%d')}-{ulid()[:4]}",
                    occurred_at=at,
                    source_system="wms:mock",
                    snapshot_version=None,
                    created_at=datetime.now(UTC),
                )
            )
    session.flush()
    return consumed


def _arrive_inbound(session: Session, today, at: datetime) -> int:
    lines = session.execute(
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .where(
            InboundOrderLine.status.in_(["open", "in_transit", "arrived"]),
            InboundOrderLine.expected_sellable_date.is_not(None),
            InboundOrderLine.expected_sellable_date <= today,
        )
    ).all()
    count = 0
    for line, order in lines:
        qty = int(line.qty_open)
        if qty <= 0:
            line.qty_received = line.qty_ordered
            line.status = "received"
            continue
        batch_no = f"{order.po_no}-{line.sku}"
        exists = session.execute(select(Batch).where(Batch.batch_no == batch_no)).scalar_one_or_none()
        if exists is None:
            batch = Batch(
                id=ulid(),
                batch_no=batch_no,
                sku=line.sku,
                warehouse_code=order.warehouse_code,
                first_received_at=at,
                qty_received=qty,
                qty_remaining=qty,
                unit_cost=line.unit_cost,
                currency=order.currency,
                supplier_id=order.supplier_id,
                inbound_order_id=order.id,
                bin_code=None,
                quality_status="good",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            session.add(batch)
            session.flush()
            session.add(
                BatchSegment(
                    id=ulid(),
                    batch_id=batch.id,
                    sku=line.sku,
                    warehouse_code=order.warehouse_code,
                    sellable_status="available",
                    qty=qty,
                    ref=order.po_no,
                    created_at=datetime.now(UTC),
                )
            )
            session.add(
                InventoryLedger(
                    id=ulid(),
                    event_id=f"evt_{ulid()}",
                    sku=line.sku,
                    warehouse_code=order.warehouse_code,
                    batch_id=batch.id,
                    event_type="receipt",
                    qty_delta=qty,
                    qty_after=qty,
                    ref_type="po",
                    ref_no=order.po_no,
                    occurred_at=at,
                    source_system="wms:mock",
                    snapshot_version=None,
                    created_at=datetime.now(UTC),
                )
            )
        line.qty_received = line.qty_ordered
        line.status = "received"
        order.status = "closed" if all(
            item.status == "received" for item in session.execute(
                select(InboundOrderLine).where(InboundOrderLine.inbound_order_id == order.id)
            ).scalars()
        ) else order.status
        count += 1
    session.flush()
    return count


def advance(session: Session, clock, target: datetime, step_days: int = 1) -> dict:
    now = clock.now()
    target = target if target.tzinfo else target.replace(tzinfo=UTC)
    if target <= now:
        clock.set(target)
        return {
            "now": target.isoformat(),
            "advanced_days": 0,
            "events_applied": 0,
            "snapshots_created": 0,
            "snapshot_version": snapshot_service.current_version(session),
        }

    advanced_days = 0
    events_applied = 0
    snapshots = 0
    pairs = session.execute(
        select(SalesDaily.sku, SalesDaily.warehouse_code).group_by(SalesDaily.sku, SalesDaily.warehouse_code)
    ).all()

    cursor = now
    while cursor.date() < target.date():
        cursor = cursor + timedelta(days=max(step_days, 1))
        day = cursor.date()
        at = cursor
        clock.set(cursor)

        events_applied += _arrive_inbound(session, day, at)
        for sku, warehouse_code in pairs:
            demand = _demand_by_sku(session, sku, warehouse_code)
            sold = _consume(session, sku, warehouse_code, demand, at)
            exists = session.execute(
                select(SalesDaily).where(
                    SalesDaily.sku == sku,
                    SalesDaily.warehouse_code == warehouse_code,
                    SalesDaily.stat_date == day,
                )
            ).scalar_one_or_none()
            if exists is None:
                session.add(
                    SalesDaily(
                        id=ulid(),
                        sku=sku,
                        warehouse_code=warehouse_code,
                        stat_date=day,
                        qty=sold,
                        source_system="bi:mock",
                        snapshot_version=None,
                        created_at=datetime.now(UTC),
                    )
                )
            events_applied += 1 if sold else 0
        snapshot_service.create_snapshot(session, at, generated_by="clock-jump")
        snapshots += 1
        advanced_days += 1

    if cursor < target:
        clock.set(target)
    session.flush()
    return {
        "now": clock.now().isoformat(),
        "advanced_days": advanced_days,
        "events_applied": events_applied,
        "snapshots_created": snapshots,
        "snapshot_version": snapshot_service.current_version(session),
    }


def day0(session: Session, clock) -> datetime:
    return clock.now()


def count_snapshots(session: Session) -> int:
    return int(session.execute(select(func.count()).select_from(snapshot_service.InventorySnapshot)).scalar_one())
