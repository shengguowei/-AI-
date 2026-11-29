"""7 类故障注入。

注入点在世界状态（批次/在途/流水），不在接口返回层 —— 否则审计回放一定对不上。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    Batch,
    BatchSegment,
    InboundOrder,
    InboundOrderLine,
    InventoryLedger,
    MockFault,
    ReturnCase,
)
from core.ids import ulid

FAULT_CODES = [
    "F1_SHORT_RECEIPT",
    "F2_LATE_ARRIVAL",
    "F3_MISPLACE_BIN",
    "F4_RESERVATION_LEAK",
    "F5_DUPLICATE_RECEIPT",
    "F6_NEGATIVE_STOCK",
    "F7_RETURN_NO_QC",
]

FAULT_LABELS = {
    "F1_SHORT_RECEIPT": "短装（实收少于采购）",
    "F2_LATE_ARRIVAL": "晚到（预计可售日后移）",
    "F3_MISPLACE_BIN": "错放库位",
    "F4_RESERVATION_LEAK": "预留泄漏（长期不释放）",
    "F5_DUPLICATE_RECEIPT": "重复入库",
    "F6_NEGATIVE_STOCK": "负库存",
    "F7_RETURN_NO_QC": "退货已回仓未质检",
}


def _enabled(session: Session) -> list[MockFault]:
    return [row for row in session.execute(select(MockFault).where(MockFault.enabled.is_(True))).scalars()]


def _batch(session: Session, batch_no: str | None) -> Batch | None:
    if not batch_no:
        return session.execute(select(Batch).order_by(Batch.first_received_at.desc(), Batch.id.desc())).scalars().first()
    return session.execute(select(Batch).where(Batch.batch_no == batch_no)).scalar_one_or_none()


def apply_faults(session: Session, clock) -> dict[str, object]:
    applied: dict[str, object] = {}
    for fault in _enabled(session):
        params = fault.params or {}
        handler = {
            "F1_SHORT_RECEIPT": _short_receipt,
            "F2_LATE_ARRIVAL": _late_arrival,
            "F3_MISPLACE_BIN": _misplace_bin,
            "F4_RESERVATION_LEAK": _reservation_leak,
            "F5_DUPLICATE_RECEIPT": _duplicate_receipt,
            "F6_NEGATIVE_STOCK": _negative_stock,
            "F7_RETURN_NO_QC": _return_no_qc,
        }.get(fault.code)
        if handler is None:
            continue
        try:
            applied[fault.code] = handler(session, clock, params)
        except Exception as exc:  # noqa: BLE001
            applied[fault.code] = f"failed: {exc}"
    session.flush()
    return applied


def _short_receipt(session: Session, clock, params: dict) -> dict:
    qty = int(params.get("qty", 20))
    batch = _batch(session, params.get("batch_no"))
    if batch is None:
        return {"applied": False}
    segment = session.execute(
        select(BatchSegment).where(BatchSegment.batch_id == batch.id, BatchSegment.sellable_status == "available")
    ).scalars().first()
    if segment is None:
        # 没有可售分段时不动：扣了总会让 I1（分段之和 = 批次剩余）当场失效，
        # 而 I1 一失效所有 Agent 都会拒答，故障仿真就变成了"什么都跑不了"。
        return {"applied": False}
    # 上限必须同时受「批次剩余」和「这一段实际有多少」约束。
    # 只按批次剩余扣的话，当 qty > available（例如货被预留了一半）时，
    # 分段被扣到 0、批次却多扣了，I1 当场破裂——故障应该是"数量不对"，
    # 不该是"账面自相矛盾"。
    take = min(qty, int(batch.qty_remaining), int(segment.qty))
    if take <= 0:
        return {"applied": False}
    segment.qty = int(segment.qty) - take
    batch.qty_remaining -= take
    session.add(
        InventoryLedger(
            id=ulid(),
            event_id=f"evt_{ulid()}",
            sku=batch.sku,
            warehouse_code=batch.warehouse_code,
            batch_id=batch.id,
            event_type="receipt",
            qty_delta=-take,
            qty_after=batch.qty_remaining,
            ref_type="po",
            ref_no=params.get("po_no", "PO-2026-0801"),
            occurred_at=clock.now(),
            source_system="wms:mock",
            snapshot_version=None,
            created_at=datetime.now(UTC),
        )
    )
    return {"applied": True, "batch_no": batch.batch_no, "short_qty": take}


def _late_arrival(session: Session, clock, params: dict) -> dict:
    days = int(params.get("days", 6))
    stmt = select(InboundOrderLine).where(InboundOrderLine.status.in_(["open", "in_transit"]))
    # 多 SKU 演示库下，"最早可售日的在途行"会随机落到别的 SKU 上，
    # 破坏那个 SKU 已校准好的覆盖天数；给 params.sku 即可钉住作用对象。
    if params.get("sku"):
        stmt = stmt.where(InboundOrderLine.sku == params["sku"])
    if params.get("po_no"):
        stmt = stmt.join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id).where(
            InboundOrder.po_no == params["po_no"]
        )
    line = session.execute(stmt.order_by(InboundOrderLine.expected_sellable_date, InboundOrderLine.id)).scalars().first()
    if line is None:
        return {"applied": False}
    if line.expected_sellable_date:
        line.expected_sellable_date = line.expected_sellable_date + timedelta(days=days)
    if line.expected_arrival_date:
        line.expected_arrival_date = line.expected_arrival_date + timedelta(days=days)
    line.updated_at = datetime.now(UTC)
    return {"applied": True, "delay_days": days, "new_sellable": line.expected_sellable_date.isoformat() if line.expected_sellable_date else None}


def _misplace_bin(session: Session, clock, params: dict) -> dict:
    batch = _batch(session, params.get("batch_no"))
    if batch is None:
        return {"applied": False}
    original = batch.bin_code
    batch.bin_code = params.get("bin_code", "A-09-99")
    return {"applied": True, "batch_no": batch.batch_no, "from": original, "to": batch.bin_code}


def _reservation_leak(session: Session, clock, params: dict) -> dict:
    qty = int(params.get("qty", 40))
    batch = _batch(session, params.get("batch_no"))
    if batch is None:
        return {"applied": False}
    segment = session.execute(
        select(BatchSegment).where(BatchSegment.batch_id == batch.id, BatchSegment.sellable_status == "reserved")
    ).scalars().first()
    available = session.execute(
        select(BatchSegment).where(BatchSegment.batch_id == batch.id, BatchSegment.sellable_status == "available")
    ).scalars().first()
    # 无论有没有预留分段，都必须从可售里挪过来：总量不变，才守得住 I1。
    # 早先的写法是"有 reserved 分段就直接返回 applied=True"，那是个假成功——
    # 报表上写着"已注入预留泄漏"，实际一条数据都没动，排障时会往完全错误的方向找。
    if available is None or int(available.qty) < qty:
        return {"applied": False, "reason": "可售不足，无法造出预留泄漏"}
    available.qty = int(available.qty) - qty
    if segment is not None:
        segment.qty = int(segment.qty) + qty
    else:
        session.add(
            BatchSegment(
                id=ulid(),
                batch_id=batch.id,
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                sellable_status="reserved",
                qty=qty,
                ref=f"RSV-LEAK-{batch.batch_no}",
                created_at=datetime.now(UTC),
            )
        )
    return {"applied": True, "reserved_qty": qty, "batch_no": batch.batch_no, "note": "预留超过 24h 未释放"}


def _duplicate_receipt(session: Session, clock, params: dict) -> dict:
    qty = int(params.get("qty", 10))
    batch = _batch(session, params.get("batch_no"))
    if batch is None:
        return {"applied": False}
    batch.qty_remaining += qty
    session.add(
        BatchSegment(
            id=ulid(),
            batch_id=batch.id,
            sku=batch.sku,
            warehouse_code=batch.warehouse_code,
            sellable_status="available",
            qty=qty,
            ref="DUP-RECEIPT",
            created_at=datetime.now(UTC),
        )
    )
    session.add(
        InventoryLedger(
            id=ulid(),
            event_id=f"evt_{ulid()}",
            sku=batch.sku,
            warehouse_code=batch.warehouse_code,
            batch_id=batch.id,
            event_type="receipt",
            qty_delta=qty,
            qty_after=batch.qty_remaining,
            ref_type="po",
            ref_no=params.get("po_no", "PO-2026-0712"),
            occurred_at=clock.now() - timedelta(hours=2),
            source_system="wms:mock",
            snapshot_version=None,
            created_at=datetime.now(UTC),
        )
    )
    return {"applied": True, "duplicate_qty": qty, "batch_no": batch.batch_no}


def _negative_stock(session: Session, clock, params: dict) -> dict:
    qty = int(params.get("qty", 5))
    batch = _batch(session, params.get("batch_no"))
    if batch is None:
        return {"applied": False}
    session.add(
        InventoryLedger(
            id=ulid(),
            event_id=f"evt_{ulid()}",
            sku=batch.sku,
            warehouse_code=batch.warehouse_code,
            batch_id=batch.id,
            event_type="issue",
            qty_delta=-qty,
            qty_after=-qty,
            ref_type="order",
            ref_no=params.get("ref_no", "ORD-2026-NEG"),
            occurred_at=clock.now() - timedelta(hours=1),
            source_system="wms:mock",
            snapshot_version=None,
            created_at=datetime.now(UTC),
        )
    )
    return {"applied": True, "negative_qty": qty, "batch_no": batch.batch_no}


def _return_no_qc(session: Session, clock, params: dict) -> dict:
    case = session.execute(select(ReturnCase)).scalars().first()
    if case is None:
        return {"applied": False}
    case.physical_status = "received"
    case.qc_status = "pending"
    case.received_at = case.received_at or clock.now()
    case.updated_at = datetime.now(UTC)
    return {"applied": True, "rma_no": case.rma_no, "qc_status": case.qc_status, "note": "已回仓但未质检，可售不得增加"}


def toggle(session: Session, items: list[dict]) -> list[dict]:
    from datetime import datetime as _dt

    ensure_rows(session)
    for item in items:
        row = session.execute(select(MockFault).where(MockFault.code == item["code"])).scalar_one_or_none()
        if row is None:
            continue
        row.enabled = bool(item.get("enabled", False))
        row.params = item.get("params", {}) or {}
        row.updated_at = _dt.now(UTC)
    session.flush()
    return snapshot_rows(session)


def snapshot_rows(session: Session) -> list[dict]:
    ensure_rows(session)
    rows = session.execute(select(MockFault).order_by(MockFault.code)).scalars().all()
    return [
        {
            "code": row.code,
            "label": FAULT_LABELS.get(row.code, ""),
            "enabled": row.enabled,
            "params": row.params or {},
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in rows
    ]


def ensure_rows(session: Session) -> None:
    existing = {row.code for row in session.execute(select(MockFault)).scalars().all()}
    for code in FAULT_CODES:
        if code not in existing:
            session.add(MockFault(id=ulid(), code=code, enabled=False, params={}, updated_at=datetime.now(UTC)))
    session.flush()


def reset_fault_rows(session: Session) -> None:
    for row in session.execute(select(MockFault)).scalars():
        row.enabled = False
        row.params = {}
        row.updated_at = datetime.now(UTC)
    session.flush()
