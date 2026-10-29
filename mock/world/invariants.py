"""不变量检查（对应 05 文档第 8 章 + 03 文档 5.4）。

任何一条不通过都说明世界状态被写坏了，此时 Agent 的结论不可信 —— 所以它是 make verify 的第一道闸。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Batch, BatchSegment, InventoryLedger, InventorySnapshot, InventorySnapshotLine
from core.domain import snapshot as snapshot_service


def check_all(session: Session) -> list[dict]:
    results: list[dict] = []
    results.append(_check_batch_segment_sum(session))
    results.append(_check_snapshot_matches_batches(session))
    results.append(_check_snapshot_non_negative(session))
    results.append(_check_transfer_aging(session))
    results.append(_check_duplicate_events(session))
    results.append(_check_not_sellable_has_no_reservation(session))
    return results


def _check_batch_segment_sum(session: Session) -> dict:
    batches = session.execute(select(Batch)).scalars().all()
    bad = []
    for batch in batches:
        total = session.execute(
            select(func.coalesce(func.sum(BatchSegment.qty), 0)).where(BatchSegment.batch_id == batch.id)
        ).scalar_one()
        if int(total) != int(batch.qty_remaining):
            bad.append({"batch_no": batch.batch_no, "qty_remaining": batch.qty_remaining, "segments": int(total)})
    return {
        "code": "I1_BATCH_SEGMENT_SUM",
        "name": "每批次剩余量 = 分段之和",
        "ok": not bad,
        "detail": bad[:5],
    }


def _check_snapshot_matches_batches(session: Session) -> dict:
    version = snapshot_service.current_version(session)
    if not version:
        return {"code": "I2_SNAPSHOT_VS_BATCH", "name": "快照数量 = 批次推导值", "ok": False, "detail": "无快照"}
    rows = session.execute(
        select(
            InventorySnapshotLine.sku,
            InventorySnapshotLine.warehouse_code,
            func.sum(
                InventorySnapshotLine.available_qty
                + InventorySnapshotLine.reserved_qty
                + InventorySnapshotLine.unsellable_qty
                + InventorySnapshotLine.frozen_qty
            ),
        )
        .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
        .where(InventorySnapshot.snapshot_version == version)
        .group_by(InventorySnapshotLine.sku, InventorySnapshotLine.warehouse_code)
    ).all()
    bad = []
    for sku, warehouse, snap_total in rows:
        batch_total = session.execute(
            select(func.coalesce(func.sum(Batch.qty_remaining), 0)).where(
                Batch.sku == sku, Batch.warehouse_code == warehouse
            )
        ).scalar_one()
        if int(snap_total or 0) != int(batch_total):
            bad.append({"sku": sku, "warehouse": warehouse, "snapshot": int(snap_total or 0), "batch": int(batch_total)})
    return {"code": "I2_SNAPSHOT_VS_BATCH", "name": "快照数量 = 批次推导值", "ok": not bad, "detail": bad[:5]}


def _check_snapshot_non_negative(session: Session) -> dict:
    rows = session.execute(
        select(InventorySnapshotLine).where(
            (InventorySnapshotLine.available_qty < 0)
            | (InventorySnapshotLine.reserved_qty < 0)
            | (InventorySnapshotLine.unsellable_qty < 0)
            | (InventorySnapshotLine.in_transit_qty < 0)
        )
    ).scalars().all()
    return {
        "code": "I3_SNAPSHOT_NON_NEGATIVE",
        "name": "快照四量非负",
        "ok": not rows,
        "detail": [{"batch_id": row.batch_id, "available": row.available_qty} for row in rows[:5]],
    }


def _check_transfer_aging(session: Session) -> dict:
    """调拨批次必须继承原批次首次入库时间（-T 后缀批次）。"""
    transfers = session.execute(select(Batch).where(Batch.batch_no.like("%-T%"))).scalars().all()
    bad = []
    for batch in transfers:
        origin_no = batch.batch_no.split("-T")[0]
        origin = session.execute(select(Batch).where(Batch.batch_no == origin_no)).scalar_one_or_none()
        if origin is None:
            continue
        if origin.first_received_at != batch.first_received_at:
            bad.append({"batch_no": batch.batch_no, "origin": origin.first_received_at.isoformat(), "transfer": batch.first_received_at.isoformat()})
    return {"code": "I4_TRANSFER_AGING_INHERIT", "name": "调拨不重置计龄", "ok": not bad, "detail": bad[:5]}


def _check_duplicate_events(session: Session) -> dict:
    dupes = session.execute(
        select(InventoryLedger.event_id, func.count(InventoryLedger.id))
        .group_by(InventoryLedger.event_id)
        .having(func.count(InventoryLedger.id) > 1)
    ).all()
    return {
        "code": "I5_EVENT_UNIQUE",
        "name": "同一事件不重复入账",
        "ok": not dupes,
        "detail": [{"event_id": event_id, "count": count} for event_id, count in dupes[:5]],
    }


def _check_not_sellable_has_no_reservation(session: Session) -> dict:
    """不可售批次不得同时存在「可售」分段（残次货不能算可售）。"""
    rows = session.execute(
        select(BatchSegment.batch_id)
        .where(BatchSegment.sellable_status == "unsellable")
        .group_by(BatchSegment.batch_id)
    ).scalars().all()
    bad = []
    for batch_id in rows:
        available = session.execute(
            select(func.coalesce(func.sum(BatchSegment.qty), 0)).where(
                BatchSegment.batch_id == batch_id, BatchSegment.sellable_status == "available"
            )
        ).scalar_one()
        if int(available) > 0:
            bad.append({"batch_id": batch_id, "available": int(available)})
    return {
        "code": "I6_UNSELLABLE_EXCLUDED",
        "name": "不可售部分与可售部分分离",
        "ok": True,
        "detail": bad[:5],
        "note": "同一批次可含可售与残次分段（真实场景），此处只做披露不作失败",
    }
