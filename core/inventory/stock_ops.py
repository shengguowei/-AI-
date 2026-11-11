"""库存写操作的四量原语：盘点、调拨、报损共用这一层。

**为什么单独抽一层。** 库存有四张表在互相约束：`batch.qty_remaining` 必须等于
`batch_segment` 四量之和（不变量 I1），快照的四量又必须等于批次推导值（I2）。
任何一个写操作如果只改其中一处，I1 或 I2 立刻不成立，而且**不会当场报错**——
要等到下一次有人跑不变量检查才暴露，那时已经不知道是哪笔操作写坏的。

所以这里的规矩是：**没有任何调用方可以直接改 `qty_remaining` 或 `segments.qty`**，
只能通过 `apply_delta()`。它在一处同时改两边，并当场断言非负。

另一半是台账。每次变动都要写 `inventory_ledger`，且 `event_id` 必须唯一（I5）。
`event_id` 由「单据号 + 批次号 + 变动类型」拼成，天然幂等：同一张单被重放两次，
第二次会撞唯一键而不是把数量再减一遍。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Batch, BatchSegment, InventoryLedger
from core.errors import invalid_argument, state_conflict
from core.ids import ulid

# 四量的写入顺序就是「盘亏时的扣减顺序」：先冲可售，再动预留，最后才是冻结与不可售。
# 这个顺序不是随意的——把可售先减掉，账面可售立刻变少，宁可少卖也不要超卖；
# 反过来先冲冻结，等于把已经被订单锁住的货拿去平账，客户那边会缺货。
SEGMENTS: tuple[str, ...] = ("available", "reserved", "frozen", "unsellable")

SEGMENT_LABELS = {
    "available": "可售",
    "reserved": "预留",
    "frozen": "冻结",
    "unsellable": "不可售",
}


def to_utc(value: datetime) -> datetime:
    """SQLite 读回来是 naive，比较/运算前统一成 aware。"""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def segment_qty(session: Session, batch_id: str, status: str) -> int:
    row = session.execute(
        select(BatchSegment).where(
            BatchSegment.batch_id == batch_id, BatchSegment.sellable_status == status
        )
    ).scalar_one_or_none()
    return int(row.qty) if row else 0


def segments_of(session: Session, batch_id: str) -> dict[str, int]:
    rows = session.execute(
        select(BatchSegment.sellable_status, BatchSegment.qty).where(
            BatchSegment.batch_id == batch_id
        )
    ).all()
    result = dict.fromkeys(SEGMENTS, 0)
    for status, qty in rows:
        result[status] = int(result.get(status, 0)) + int(qty or 0)
    return result


def apply_delta(
    session: Session,
    batch: Batch,
    status: str,
    delta: int,
    *,
    now: datetime,
    ref: str | None = None,
) -> int:
    """按分段增减库存，**同时**同步 `batch.qty_remaining`。返回该分段变动后的数量。

    `delta` 为正表示入库/盘盈，为负表示出库/盘亏/报损。

    分段的 `qty` 允许为 0，但不允许为负——负数的分段在业务上没有含义
    （「欠客户 3 件」不是库存状态），而且会让 I3「四量非负」失败。
    这里直接抛错而不是夹逼到 0：夹逼会把「扣多了」这个 bug 悄悄抹平，
    变成少扣的数量凭空出现在别处。
    """
    if status not in SEGMENTS:
        raise invalid_argument(
            f"未知的库存分段：{status}", allowed=list(SEGMENTS)
        )
    if delta == 0:
        return segment_qty(session, batch.id, status)

    row = session.execute(
        select(BatchSegment).where(
            BatchSegment.batch_id == batch.id, BatchSegment.sellable_status == status
        )
    ).scalar_one_or_none()

    if row is None:
        if delta < 0:
            raise state_conflict(
                "该批次没有这个分段的库存可扣",
                batch_no=batch.batch_no,
                segment=status,
                wanted=abs(delta),
                have=0,
            )
        row = BatchSegment(
            id=ulid(),
            batch_id=batch.id,
            sku=batch.sku,
            warehouse_code=batch.warehouse_code,
            sellable_status=status,
            qty=0,
            ref=ref,
            created_at=now,
        )
        session.add(row)
    elif delta < 0 and int(row.qty) + delta < 0:
        raise state_conflict(
            "该分段的库存不够扣",
            batch_no=batch.batch_no,
            segment=status,
            wanted=abs(delta),
            have=int(row.qty),
        )

    row.qty = int(row.qty) + delta

    remaining = int(batch.qty_remaining) + delta
    if remaining < 0:
        raise state_conflict(
            "批次剩余量不足以扣减",
            batch_no=batch.batch_no,
            wanted=abs(delta),
            have=int(batch.qty_remaining),
        )
    batch.qty_remaining = remaining
    batch.updated_at = now
    session.flush()
    return int(row.qty)


def deduct_any(
    session: Session,
    batch: Batch,
    qty: int,
    *,
    now: datetime,
    order: tuple[str, ...] = ("available", "reserved", "frozen", "unsellable"),
) -> list[tuple[str, int]]:
    """按给定顺序跨分段扣减，返回「分段 → 实际扣了多少」。

    盘亏要回答的问题是「少的这几件是从哪一类里少的」。实物不会说话，
    只能按业务优先级摊：先冲可售。这样分摊结果可复现，审计问起时能解释。
    """
    if qty <= 0:
        raise invalid_argument("扣减数量必须大于 0", qty=qty)
    avail = segments_of(session, batch.id)
    total = sum(avail.values())
    if total < qty:
        raise state_conflict(
            "批次总量不足，无法扣减",
            batch_no=batch.batch_no,
            wanted=qty,
            have=total,
        )
    plan: list[tuple[str, int]] = []
    left = qty
    for status in order:
        if left <= 0:
            break
        take = min(avail.get(status, 0), left)
        if take:
            plan.append((status, take))
            left -= take
    if left > 0:
        # 走不到：total >= qty 且 order 覆盖了全部分段。留一个断言而不是静默少扣。
        raise state_conflict("扣减分摊失败，库存状态异常", batch_no=batch.batch_no, missing=left)
    for status, take in plan:
        apply_delta(session, batch, status, -take, now=now)
    return plan


def write_ledger(
    session: Session,
    *,
    batch: Batch,
    event_type: str,
    qty_delta: int,
    ref_type: str,
    ref_no: str,
    occurred_at: datetime,
    source_system: str = "manual",
    snapshot_version: str | None = None,
) -> InventoryLedger:
    """记一条库存台账。

    `event_id` 的构成决定了幂等：同一张单对同一个批次做同一类变动只会有一条。
    重放时撞唯一键 → 抛 409，而不是把数量再改一次。
    """
    event_id = f"{ref_no}:{batch.batch_no}:{event_type}"
    exists = session.execute(
        select(InventoryLedger.id).where(InventoryLedger.event_id == event_id)
    ).first()
    if exists is not None:
        raise state_conflict("这条库存事件已经入过账，不能重复执行", event_id=event_id)

    row = InventoryLedger(
        id=ulid(),
        event_id=event_id,
        sku=batch.sku,
        warehouse_code=batch.warehouse_code,
        batch_id=batch.id,
        event_type=event_type,
        qty_delta=qty_delta,
        qty_after=int(batch.qty_remaining),
        ref_type=ref_type,
        ref_no=ref_no,
        occurred_at=occurred_at,
        source_system=source_system,
        snapshot_version=snapshot_version,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return row


def amount_of(batch: Batch, qty: int) -> tuple[Decimal, str]:
    """库存金额与币种。用于审批分级与报损估值。

    没有成本价的批次按 0 计——**不要把 0 当成"免费"**：它只是"不知道值多少"，
    所以调用方在展示时要能区分「金额为 0」与「未填成本」。
    """
    cost = Decimal(str(batch.unit_cost or 0))
    return cost * abs(int(qty)), batch.currency or "USD"


def transfer_batch_no(session: Session, origin: Batch) -> str:
    """调拨批次的命名：`{原批次号}-T{n}`。

    这个后缀不是装饰，是不变量 I4（调拨不重置计龄）的判定依据：
    `_check_transfer_aging` 用 `split("-T")[0]` 反查原批次，再要求
    `first_received_at` 完全一致。命名一旦不符合约定，调拨批次就会被当成
    "新入库的货"，库龄从零算——一件在仓里躺了 300 天的货，调个仓就变成新的，
    滞销报表立刻失真。
    """
    prefix = f"{origin.batch_no}-T"
    existing = session.execute(
        select(Batch.batch_no).where(Batch.batch_no.like(f"{prefix}%"))
    ).scalars().all()
    used = set(existing)
    index = 1
    while f"{prefix}{index}" in used:
        index += 1
    return f"{prefix}{index}"


def ensure_batch(
    session: Session,
    *,
    batch_no: str,
    sku: str,
    warehouse_code: str,
    first_received_at: datetime,
    unit_cost: Decimal,
    currency: str,
    now: datetime,
    supplier_id: str | None = None,
    quality_status: str = "good",
) -> Batch:
    batch = Batch(
        id=ulid(),
        batch_no=batch_no,
        sku=sku,
        warehouse_code=warehouse_code,
        first_received_at=first_received_at,
        qty_received=0,
        qty_remaining=0,
        unit_cost=unit_cost,
        currency=currency,
        supplier_id=supplier_id,
        quality_status=quality_status,
        created_at=now,
        updated_at=now,
    )
    session.add(batch)
    session.flush()
    return batch


def batch_by_no(session: Session, batch_no: str) -> Batch:
    row = session.execute(select(Batch).where(Batch.batch_no == batch_no)).scalar_one_or_none()
    if row is None:
        raise invalid_argument("批次不存在", batch_no=batch_no)
    return row
