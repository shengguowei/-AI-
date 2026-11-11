"""期初库存导入：为什么它不能和"供应商档案"用同一套 upsert。

`Batch` 与 `BatchSegment` 之间有硬约束（不变量 I1）：**每批次剩余量 = 各分段之和**；
快照又有 I2：**快照四量之和 = 批次剩余量之和**。这意味着期初库存不是
"往一张表里写 4 个数"，而是三步必须同时成立的事：

1. 建批次（`Batch`）：数量、成本、**首次入库时间**（决定库龄，写错会让一批货
   凭空变老或变新）；
2. 拆分段（`BatchSegment`）：可售/预留/冻结/不可售四段之和必须精确等于批次剩余量，
   差 1 件就违反 I1；
3. 记台账（`InventoryLedger`）+ 重建快照：期初也是一次库存事件，
   没进台账就没有"为什么这天多了 500 件"的解释；不重建快照则 I2 立刻不成立。

所以 `preview` 在这里比别的导入更重要：它要不写库地把"能不能成立"先算一遍
（SKU/仓库是否存在、批次号是否撞车、四量之和是否为 0），`commit` 只负责执行。

**重复导入的处理**：`batch_no` 是业务主键。同一批次号第二次出现时**报错**，
不做"覆盖更新"——期初数量被静默改掉之后，台账里已经记过的 +500 会与批次对不上，
而这种不一致只会在季度盘点时才暴露。要改数量应该走盘点差异，不是再导一遍。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Batch, BatchSegment, InventoryLedger, ProductMapping, Supplier, Warehouse
from core.domain import snapshot as snapshot_service
from core.ids import ulid

SEGMENT_FIELDS = ("qty_available", "qty_reserved", "qty_frozen", "qty_unsellable")

# CSV 里的四列 → 分段状态
SEGMENT_STATUS = {
    "qty_available": "available",
    "qty_reserved": "reserved",
    "qty_frozen": "frozen",
    "qty_unsellable": "unsellable",
}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def preflight(session: Session, rows: list[dict[str, Any]]) -> tuple[list[dict], list[dict], list[dict]]:
    """不写库的校验。返回 (可执行行, 错误, 提醒)。

    "提醒"是那些不违法但值得人看一眼的情况：例如某批次四量全是 0（传了等于没传）、
    或成本价为 0（会让库存金额与成本报表一起失真）。
    """
    errors: list[dict] = []
    warnings: list[dict] = []
    ok_rows: list[dict] = []

    # SKU 主数据在 product_mapping（sku × marketplace × warehouse），
    # 这里只关心"这个 SKU 在系统里有没有被登记过"，所以去重后取集合。
    skus = {code for (code,) in session.execute(select(ProductMapping.sku).distinct()).all()}
    warehouses = {code for (code,) in session.execute(select(Warehouse.code)).all()}
    suppliers = {code for (code,) in session.execute(select(Supplier.code)).all()}
    existing_batches = {no for (no,) in session.execute(select(Batch.batch_no)).all()}

    seen: dict[str, int] = {}
    for index, row in enumerate(rows, start=2):
        problems: list[tuple[str, str]] = []
        if row["sku"] not in skus:
            problems.append(("sku", f"SKU 不存在：{row['sku']}（需先导入商品主数据）"))
        if row["warehouse_code"] not in warehouses:
            problems.append(("warehouse_code", f"仓库不存在：{row['warehouse_code']}"))
        supplier_code = (row.get("supplier_code") or "").strip()
        if supplier_code and supplier_code not in suppliers:
            problems.append(("supplier_code", f"供应商不存在：{supplier_code}"))

        total = sum(int(row.get(field) or 0) for field in SEGMENT_FIELDS)
        if total <= 0:
            problems.append(("qty_available", "四量之和必须大于 0，否则这条期初没有意义"))
        negative = [field for field in SEGMENT_FIELDS if int(row.get(field) or 0) < 0]
        if negative:
            problems.append((negative[0], "分段数量不能为负；负数请用盘点差异处理"))

        batch_no = row["batch_no"]
        if batch_no in existing_batches:
            problems.append(("batch_no", f"批次号已存在：{batch_no}（期初不覆盖已有批次）"))
        if batch_no in seen:
            problems.append(("batch_no", f"文件内重复：{batch_no}（第 {seen[batch_no]} 行已出现）"))
        else:
            seen[batch_no] = index

        # 库龄来自首次入库时间：晚于今天说明填错了年，会让 age_days 变成 0 并永久掩盖滞销
        received = row["first_received_at"]
        today = datetime.now(UTC).date()
        if received > today:
            problems.append(("first_received_at", f"首次入库日期不能晚于今天：{received}"))
        elif (today - received).days > 3650:
            warnings.append({"row": index, "column": "first_received_at", "reason": "超过 10 年前的日期，请确认没有填错年"})

        if Decimal(str(row.get("unit_cost") or 0)) == 0:
            warnings.append(
                {"row": index, "column": "unit_cost", "reason": "成本为 0：库存金额与成本报表会偏低，建议补上"}
            )

        if problems:
            for column, reason in problems[:5]:
                errors.append({"row": index, "column": column, "value": str(row.get(column))[:40], "reason": reason})
            continue
        ok_rows.append({**row, "total_qty": total, "supplier_code": supplier_code})

    return ok_rows, errors, warnings


def apply(
    session: Session,
    clock,
    rows: list[dict[str, Any]],
    generated_by: str = "opening-import",
) -> dict[str, Any]:
    """落库：批次 + 分段 + 台账 + 重建快照。

    顺序不能改：分段先于批次提交会因为外键指向一个还不存在的批次而失败；
    快照必须在台账之后建，否则快照里的 `snapshot_version` 无法回填到台账行。
    """
    now = _aware(clock.now()) if clock is not None else datetime.now(UTC)
    suppliers = {code: pk for pk, code in session.execute(select(Supplier.id, Supplier.code)).all()}

    created_batches = 0
    created_segments = 0
    total_qty = 0
    total_amount = Decimal("0")
    batch_nos: list[str] = []

    for row in rows:
        received = row["first_received_at"]
        received_at = datetime(received.year, received.month, received.day, tzinfo=UTC)
        batch = Batch(
            id=ulid(),
            batch_no=row["batch_no"],
            sku=row["sku"],
            warehouse_code=row["warehouse_code"],
            first_received_at=received_at,
            qty_received=int(row["total_qty"]),
            qty_remaining=int(row["total_qty"]),
            unit_cost=Decimal(str(row.get("unit_cost") or 0)),
            currency=(row.get("currency") or "USD")[:3],
            supplier_id=suppliers.get(row.get("supplier_code") or ""),
            bin_code=(row.get("bin_code") or None),
            quality_status=row.get("quality_status") or "good",
            created_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.flush()

        for field, status in SEGMENT_STATUS.items():
            qty = int(row.get(field) or 0)
            if qty <= 0:
                # 0 数量的分段不入库：留着会让 I1 之外的核对（"这个批次有没有预留"）
                # 全都命中一堆空行
                continue
            session.add(
                BatchSegment(
                    id=ulid(),
                    batch_id=batch.id,
                    sku=batch.sku,
                    warehouse_code=batch.warehouse_code,
                    sellable_status=status,
                    qty=qty,
                    ref=f"OPENING:{batch.batch_no}",
                    created_at=now,
                )
            )
            created_segments += 1

        session.add(
            InventoryLedger(
                id=ulid(),
                # event_id 唯一：同一批次即使被重复提交也不会二次入账（不变量 I5）
                event_id=f"evt_opening_{batch.batch_no}",
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                batch_id=batch.id,
                event_type="opening",
                qty_delta=int(row["total_qty"]),
                qty_after=int(row["total_qty"]),
                ref_type="opening_import",
                ref_no=batch.batch_no,
                occurred_at=received_at,
                source_system="import:csv",
                snapshot_version=None,
                created_at=now,
            )
        )
        created_batches += 1
        total_qty += int(row["total_qty"])
        total_amount += batch.unit_cost * int(row["total_qty"])
        batch_nos.append(batch.batch_no)

    session.flush()

    # 必须在写完批次之后重建快照：期初导入本身改变了库存，旧快照当场失真，
    # 而 I2（快照 = 批次推导值）一旦不成立，所有 Agent 的结论都会被判定为不可信。
    snapshot = snapshot_service.create_snapshot(session, now, generated_by=generated_by)
    session.execute(
        InventoryLedger.__table__.update()
        .where(InventoryLedger.event_id.in_([f"evt_opening_{no}" for no in batch_nos]))
        .values(snapshot_version=snapshot.snapshot_version)
    )

    return {
        "created_batches": created_batches,
        "created_segments": created_segments,
        "qty_total": total_qty,
        "amount_total": str(total_amount),
        "snapshot_version": snapshot.snapshot_version,
        "batches": batch_nos[:20],
    }
