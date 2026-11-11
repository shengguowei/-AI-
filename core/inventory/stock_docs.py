"""盘点 / 调拨 / 报损：三类库存写单据，共用一套骨架与一条执行路径。

**为什么这三个必须一起做。** 在此之前，库存模块只有四个 GET（positions / ledger /
batches / snapshots）——库存只能看，不能动。所有数量都来自仿真世界一次性生成，
于是「不变量全部成立」有一半是因为**没有任何操作能破坏它**。真实仓库每天都会发生的
盘点差异、仓间调拨、破损报废，一条链路都没有。文档里却已经在说「改数量请走盘点差异」，
指向一个不存在的功能。

**共同骨架**：创建 →（盘点还要逐批录数）→ 提交审批 → 审批通过 → 执行落库。
执行阶段只调用 `core.inventory.stock_ops` 的原语，绝不直接改 `qty_remaining`
或 `segments.qty`——否则 I1（分段之和 = 批次剩余）会静默失效。

**为什么必须过审批。** 这三个动作都能凭空改变账面库存。一个人能在没人知道的情况下
把库存改掉，账就不可信了；而"库存账不可信"会让本系统所有 Agent 结论一起作废，
因为它们的输入就是库存。所以三个单据统一走 `approval` 门禁，且**发起人不能批自己**
（`core.gate.approval` 的用户校验）。

**执行必须幂等。** 审批决定接口可能在网络重试下被调用两次。台账 `event_id` 唯一
（I5）是最后一道闸：第二次执行会撞唯一键而抛 409，不会把数量再减一遍。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    Approval,
    Batch,
    InventoryLedger,
    StockCount,
    StockCountLine,
    StockScrap,
    StockTransfer,
    Warehouse,
)
from core.db.sequence import next_code
from core.domain import snapshot as snapshot_service
from core.errors import invalid_argument, not_found, state_conflict
from core.gate import approval as approval_gate
from core.ids import ulid
from core.inventory.stock_ops import (
    SEGMENT_LABELS,
    SEGMENTS,
    amount_of,
    apply_delta,
    batch_by_no,
    deduct_any,
    ensure_batch,
    segment_qty,
    to_utc,
    transfer_batch_no,
    write_ledger,
)

BIZ_COUNT = "stock_count"
BIZ_TRANSFER = "stock_transfer"
BIZ_SCRAP = "stock_scrap"

BIZ_LABELS = {
    BIZ_COUNT: "库存盘点",
    BIZ_TRANSFER: "仓间调拨",
    BIZ_SCRAP: "库存报损",
}


# ---------------------------------------------------------------- 单号


# 前缀 → (表, 单号列)。按前缀分派比多传一个 model 参数少一处能传错的地方。
_DOC_COLUMNS: dict[str, tuple[type, str]] = {
    "CT": (StockCount, "count_no"),
    "TR": (StockTransfer, "transfer_no"),
    "SC": (StockScrap, "scrap_no"),
}


def _next_no(session: Session, name: str, prefix: str, *, width: int = 4) -> str:
    """分配单号，撞号就往后取。

    序列计数器不知道库里已经有什么号（重置后从 1 开始），所以必须自己确认唯一，
    否则重置一次库就会让"建盘点单"直接 500。
    """
    model, attr = _DOC_COLUMNS[prefix]
    column = getattr(model, attr)
    for _ in range(200):
        candidate = next_code(session, name, prefix=prefix, width=width)
        if session.execute(select(model.id).where(column == candidate)).first() is None:
            return candidate
    raise state_conflict("单号号段已被占满，无法分配单号", prefix=prefix)


def _check_warehouse(session: Session, code: str) -> None:
    if session.execute(select(Warehouse.id).where(Warehouse.code == code)).first() is None:
        raise invalid_argument("仓库不存在", warehouse_code=code)


# ---------------------------------------------------------------- 盘点


def open_count(
    session: Session,
    *,
    warehouse_code: str,
    scope_sku: str | None,
    note: str | None,
    created_by: str,
    now: datetime,
) -> StockCount:
    """建盘点单：按当前批次生成账面数，一行一个批次。

    账面数在**建单那一刻**固化，而不是每次查询实时算。理由：盘点期间业务还在跑，
    如果账面数跟着实时库存变，人正数着货、账面数在跳，"差异"就成了一个移动靶。
    真实仓库的做法是"冻结时点"，这里用建单时的快照版本记录那个时点。
    """
    _check_warehouse(session, warehouse_code)
    stmt = select(Batch).where(Batch.warehouse_code == warehouse_code, Batch.qty_remaining >= 0)
    if scope_sku:
        stmt = stmt.where(Batch.sku == scope_sku)
    batches = session.execute(stmt.order_by(Batch.sku, Batch.first_received_at)).scalars().all()
    if not batches:
        raise invalid_argument(
            "该范围内没有库存批次可盘",
            warehouse_code=warehouse_code,
            scope_sku=scope_sku or "",
        )

    count = StockCount(
        id=ulid(),
        count_no=_next_no(session, "stock_count", "CT"),
        warehouse_code=warehouse_code,
        scope_sku=scope_sku or None,
        status="counting",
        book_qty=sum(int(batch.qty_remaining) for batch in batches),
        counted_qty=0,
        diff_qty=0,
        diff_amount=Decimal("0"),
        currency=batches[0].currency or "USD",
        snapshot_version=snapshot_service.current_version(session),
        created_by=created_by,
        note=note,
        created_at=now,
    )
    session.add(count)
    session.flush()

    for batch in batches:
        session.add(
            StockCountLine(
                id=ulid(),
                count_id=count.id,
                batch_id=batch.id,
                batch_no=batch.batch_no,
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                book_qty=int(batch.qty_remaining),
                counted_qty=None,
                diff_qty=0,
                created_at=now,
            )
        )
    session.flush()
    return count


def count_lines(session: Session, count_id: str) -> list[StockCountLine]:
    return list(
        session.execute(
            select(StockCountLine)
            .where(StockCountLine.count_id == count_id)
            .order_by(StockCountLine.sku, StockCountLine.batch_no)
        )
        .scalars()
        .all()
    )


def get_count(session: Session, count_no: str) -> StockCount:
    row = session.execute(
        select(StockCount).where(StockCount.count_no == count_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("盘点单", count_no)
    return row


def record_counts(
    session: Session,
    count: StockCount,
    entries: list[dict[str, Any]],
    *,
    now: datetime,
) -> dict[str, Any]:
    """录实盘数。可反复调用（分批盘、改错数），只在 `counting` 状态下允许。

    提交后就不能改：审批人看的是提交那一刻的数，提交之后还能改等于
    "审批批的是一份已经变了的东西"。
    """
    if count.status != "counting":
        raise state_conflict(
            "盘点单已提交审批，不能再改实盘数", count_no=count.count_no, status=count.status
        )
    lines = {line.batch_no: line for line in count_lines(session, count.id)}
    unknown = [entry["batch_no"] for entry in entries if entry["batch_no"] not in lines]
    if unknown:
        raise invalid_argument(
            "这些批次不在本盘点单范围内", batch_nos=unknown[:10], count_no=count.count_no
        )

    for entry in entries:
        line = lines[entry["batch_no"]]
        counted = int(entry["counted_qty"])
        if counted < 0:
            raise invalid_argument("实盘数不能为负", batch_no=line.batch_no, counted_qty=counted)
        line.counted_qty = counted
        # 差异记账口径：盘盈为正、盘亏为负
        line.diff_qty = counted - int(line.book_qty)
        if entry.get("note"):
            line.note = str(entry["note"])[:200]
    session.flush()
    return recalc_count(session, count, now=now)


def recalc_count(session: Session, count: StockCount, *, now: datetime) -> dict[str, Any]:
    """重算单据汇总。未盘行不计入差异——它们是"还没数"，不是"数为 0"。"""
    lines = count_lines(session, count.id)
    counted = [line for line in lines if line.counted_qty is not None]
    diff_qty = sum(int(line.diff_qty) for line in counted)

    diff_amount = Decimal("0")
    for line in counted:
        if not line.diff_qty:
            continue
        batch = session.get(Batch, line.batch_id)
        if batch is not None:
            value, _currency = amount_of(batch, int(line.diff_qty))
            # 盘盈为负的金额差（账上多出来），盘亏为正的损失，方向要与 diff_qty 一致
            diff_amount += value if line.diff_qty > 0 else -value

    count.counted_qty = sum(int(line.counted_qty or 0) for line in counted)
    count.diff_qty = diff_qty
    count.diff_amount = diff_amount
    session.flush()
    return {
        "count_no": count.count_no,
        "total_lines": len(lines),
        "counted_lines": len(counted),
        "pending_lines": len(lines) - len(counted),
        "book_qty": int(count.book_qty),
        "counted_qty": int(count.counted_qty),
        "diff_qty": int(count.diff_qty),
        "diff_amount": str(count.diff_amount),
        "diff_lines": sum(1 for line in counted if line.diff_qty),
    }


# ---------------------------------------------------------------- 调拨


def open_transfer(
    session: Session,
    *,
    batch_no: str,
    to_warehouse: str,
    qty: int,
    reason: str | None,
    created_by: str,
    now: datetime,
) -> StockTransfer:
    """建调拨单。只校验、不扣货——扣货发生在审批通过之后。

    审批期间不预占：如果提交时就扣掉，驳回之后还得记得加回来，而"加回来"这一步
    一旦失败，货就凭空少了。宁可审批期间允许这批复用，执行时再校验一次余量
    （见 `_execute_transfer`），也不能留下一个需要人工补偿的中间态。
    """
    batch = batch_by_no(session, batch_no)
    if qty <= 0:
        raise invalid_argument("调拨数量必须大于 0", qty=qty)
    if batch.warehouse_code == to_warehouse:
        raise invalid_argument(
            "调出仓与调入仓相同，不需要调拨", warehouse_code=to_warehouse
        )
    _check_warehouse(session, to_warehouse)
    available = segment_qty(session, batch.id, "available")
    if available < qty:
        raise state_conflict(
            "可售数量不足以调拨（预留/冻结的货不能调）",
            batch_no=batch.batch_no,
            wanted=qty,
            available=available,
        )

    transfer = StockTransfer(
        id=ulid(),
        transfer_no=_next_no(session, "stock_transfer", "TR"),
        sku=batch.sku,
        from_warehouse=batch.warehouse_code,
        to_warehouse=to_warehouse,
        batch_id=batch.id,
        from_batch_no=batch.batch_no,
        qty=qty,
        status="submitted",
        reason=reason,
        snapshot_version=snapshot_service.current_version(session),
        created_by=created_by,
        created_at=now,
    )
    session.add(transfer)
    session.flush()
    return transfer


# ---------------------------------------------------------------- 报损


def open_scrap(
    session: Session,
    *,
    batch_no: str,
    qty: int,
    segment: str,
    reason: str,
    attachment_no: str | None,
    created_by: str,
    now: datetime,
) -> StockScrap:
    """建报损单。原因必填——报损是"东西没了"，没有原因就无法复核。"""
    if segment not in SEGMENTS:
        raise invalid_argument("未知的库存分段", allowed=list(SEGMENTS))
    if qty <= 0:
        raise invalid_argument("报损数量必须大于 0", qty=qty)
    if len((reason or "").strip()) < 5:
        raise invalid_argument("报损原因必填且不少于 5 个字")

    batch = batch_by_no(session, batch_no)
    have = segment_qty(session, batch.id, segment)
    if have < qty:
        raise state_conflict(
            f"该分段的库存不够报损（{SEGMENT_LABELS.get(segment, segment)}）",
            batch_no=batch.batch_no,
            segment=segment,
            wanted=qty,
            have=have,
        )

    amount, currency = amount_of(batch, qty)
    scrap = StockScrap(
        id=ulid(),
        scrap_no=_next_no(session, "stock_scrap", "SC"),
        batch_id=batch.id,
        batch_no=batch.batch_no,
        sku=batch.sku,
        warehouse_code=batch.warehouse_code,
        segment=segment,
        qty=qty,
        amount=amount,
        currency=currency,
        reason=reason.strip(),
        attachment_no=attachment_no,
        status="submitted",
        snapshot_version=snapshot_service.current_version(session),
        created_by=created_by,
        created_at=now,
    )
    session.add(scrap)
    session.flush()
    return scrap


# ---------------------------------------------------------------- 提交审批


def submit(
    session: Session,
    *,
    biz_type: str,
    biz_no: str,
    amount: Decimal | None,
    requested_by: str,
    now: datetime,
) -> Approval:
    """开审批单并展开级次。

    展开级次（而不是走单级审批）是为了拿到两道校验：**必须是本级角色** 与
    **发起人不能批自己**。单级路径没有第二道——而库存单据恰恰最需要它。
    """
    rules = approval_gate.rules_for(session, biz_type)
    if not rules:
        raise invalid_argument(
            f"审批链缺少 {biz_type} 规则，无法确定谁该批这笔单据；请管理员在审批规则里补一条",
            biz_type=biz_type,
        )
    approval_no = ""
    for _ in range(200):
        approval_no = next_code(
            session, "approval", prefix="APR", width=4, middle=now.strftime("%Y%m%d")
        )
        if session.execute(
            select(Approval.id).where(Approval.approval_no == approval_no)
        ).first() is None:
            break
    else:
        raise state_conflict("审批单号分配失败，请稍后重试")

    approval = approval_gate.create_approval(
        session,
        approval_no=approval_no,
        biz_type=biz_type,
        biz_id=biz_no,
        requested_by=requested_by,
        snapshot_version=snapshot_service.current_version(session) or "unknown",
        amount=amount,
        now=now,
    )
    steps = approval_gate.expand_steps(session, approval, amount if amount is not None else Decimal("0"), now=now)
    if not steps:
        raise invalid_argument(
            f"审批链展开后没有可用的级次（{biz_type}），请检查审批规则的阈值与启用状态",
            biz_type=biz_type,
        )
    return approval


def submit_count(
    session: Session, count: StockCount, *, requested_by: str, now: datetime
) -> Approval:
    if count.status != "counting":
        raise state_conflict("盘点单状态不允许提交", count_no=count.count_no, status=count.status)
    summary = recalc_count(session, count, now=now)
    if summary["pending_lines"]:
        pending = [
            line.batch_no for line in count_lines(session, count.id) if line.counted_qty is None
        ]
        raise invalid_argument(
            "还有批次没录实盘数，未盘不等于盘亏；请先录完再提交",
            pending=pending[:10],
            pending_count=summary["pending_lines"],
        )
    if not count.diff_qty and not count.diff_amount:
        # 零差异也允许提交：真实盘点"账实相符"本身就是需要留档的结论。
        # 但不能没有任何说明，否则这张单在列表里看着像误操作。
        if not (count.note or "").strip():
            raise invalid_argument("零差异盘点请在备注里写明盘点范围或依据，便于日后复核")

    approval = submit(
        session,
        biz_type=BIZ_COUNT,
        biz_no=count.count_no,
        amount=abs(count.diff_amount),
        requested_by=requested_by,
        now=now,
    )
    count.status = "submitted"
    count.approval_id = approval.id
    session.flush()
    return approval


def submit_transfer(
    session: Session, transfer: StockTransfer, *, requested_by: str, now: datetime
) -> Approval:
    batch = session.get(Batch, transfer.batch_id)
    amount, _currency = amount_of(batch, transfer.qty) if batch else (Decimal("0"), "USD")
    approval = submit(
        session,
        biz_type=BIZ_TRANSFER,
        biz_no=transfer.transfer_no,
        amount=amount,
        requested_by=requested_by,
        now=now,
    )
    transfer.status = "submitted"
    transfer.approval_id = approval.id
    session.flush()
    return approval


def submit_scrap(
    session: Session, scrap: StockScrap, *, requested_by: str, now: datetime
) -> Approval:
    if scrap.status != "submitted":
        raise state_conflict("报损单状态不允许提交", scrap_no=scrap.scrap_no, status=scrap.status)
    approval = submit(
        session,
        biz_type=BIZ_SCRAP,
        biz_no=scrap.scrap_no,
        amount=scrap.amount,
        requested_by=requested_by,
        now=now,
    )
    scrap.status = "submitted"
    scrap.approval_id = approval.id
    session.flush()
    return approval


# ---------------------------------------------------------------- 执行


def apply_approved(
    session: Session, *, clock, approval_id: str, actor: str
) -> dict[str, Any] | None:
    """审批落定后执行对应的库存单据。

    返回 None 表示这张审批单不归我管（不是库存类），调用方无需处理。
    **驳回也要处理**：把单据置为 rejected 并停止。不处理的话，驳回的单据会永远停在
    `submitted`，列表里看起来还在等审批，而审批单已经是终态——两个事实互相矛盾。
    """
    approval = session.get(Approval, approval_id)
    if approval is None:
        return None
    if approval.biz_type not in BIZ_LABELS:
        return None

    now = to_utc(clock.now())
    handlers = {
        BIZ_COUNT: _apply_count,
        BIZ_TRANSFER: _apply_transfer,
        BIZ_SCRAP: _apply_scrap,
    }
    if approval.status == "rejected":
        return handlers[approval.biz_type](
            session, approval, now=now, actor=actor, rejected=True
        )
    if approval.status != "approved":
        # `partially_approved` 是"三级里批了两级"，`expired` 是超时退回。
        # 这两种都不能执行：库存已经动了，后面那级再驳回就没法还原了。
        return None
    return handlers[approval.biz_type](
        session, approval, now=now, actor=actor, rejected=False
    )


def _refresh_snapshot(
    session: Session, ledger_ids: list[str], *, now: datetime, generated_by: str
) -> str:
    """重建快照并把版本号回填到本次写下的台账行。

    重建是必须的：任何一次数量变动都会让旧快照失真，而 I2（快照 = 批次推导值）
    一旦不成立，所有 Agent 的结论都会被判定为不可信——包括那些跟本次变动无关的。
    """
    snapshot = snapshot_service.create_snapshot(session, now, generated_by=generated_by)
    if ledger_ids:
        session.execute(
            InventoryLedger.__table__.update()
            .where(InventoryLedger.id.in_(ledger_ids))
            .values(snapshot_version=snapshot.snapshot_version)
        )
    session.flush()
    return snapshot.snapshot_version


def _apply_count(
    session: Session,
    approval: Approval,
    *,
    now: datetime,
    actor: str,
    rejected: bool,
) -> dict[str, Any]:
    count = get_count(session, approval.biz_id)
    if rejected:
        count.status = "rejected"
        session.flush()
        return {"count_no": count.count_no, "status": count.status, "applied": False}
    if count.status == "applied":
        # 审批接口被重放：已经落过库，直接返回既有结果，不再动数据
        return {
            "count_no": count.count_no,
            "status": count.status,
            "applied": True,
            "replayed": True,
            "diff_qty": int(count.diff_qty),
        }

    ledger_ids: list[str] = []
    gains = losses = 0
    moved = 0
    for line in count_lines(session, count.id):
        diff = int(line.diff_qty or 0)
        if not diff:
            continue
        batch = session.get(Batch, line.batch_id)
        if batch is None:
            raise state_conflict("盘点明细指向的批次已不存在", batch_no=line.batch_no)
        if diff > 0:
            apply_delta(session, batch, "available", diff, now=now, ref=count.count_no)
            gains += 1
        else:
            # 盘亏按「可售 → 预留 → 冻结 → 不可售」顺序冲减，分摊结果记进证据里
            deduct_any(session, batch, -diff, now=now)
            losses += 1
        ledger = write_ledger(
            session,
            batch=batch,
            event_type="count_gain" if diff > 0 else "count_loss",
            qty_delta=diff,
            ref_type=BIZ_COUNT,
            ref_no=count.count_no,
            occurred_at=now,
            source_system="manual:stock_count",
        )
        ledger_ids.append(ledger.id)
        moved += abs(diff)

    version = _refresh_snapshot(session, ledger_ids, now=now, generated_by=f"stock_count:{count.count_no}")
    count.status = "applied"
    count.applied_at = now
    count.applied_by = actor
    session.flush()
    return {
        "count_no": count.count_no,
        "status": count.status,
        "applied": True,
        "diff_qty": int(count.diff_qty),
        "diff_amount": str(count.diff_amount),
        "gain_lines": gains,
        "loss_lines": losses,
        "moved_qty": moved,
        "snapshot_version": version,
    }


def _apply_transfer(
    session: Session,
    approval: Approval,
    *,
    now: datetime,
    actor: str,
    rejected: bool,
) -> dict[str, Any]:
    transfer = session.execute(
        select(StockTransfer).where(StockTransfer.transfer_no == approval.biz_id)
    ).scalar_one_or_none()
    if transfer is None:
        raise not_found("调拨单", approval.biz_id)
    if rejected:
        transfer.status = "rejected"
        session.flush()
        return {"transfer_no": transfer.transfer_no, "status": transfer.status, "applied": False}
    if transfer.status == "applied":
        return {
            "transfer_no": transfer.transfer_no,
            "status": transfer.status,
            "applied": True,
            "replayed": True,
            "to_batch_no": transfer.to_batch_no,
        }

    origin = session.get(Batch, transfer.batch_id)
    if origin is None:
        raise state_conflict("调出批次已不存在", batch_no=transfer.from_batch_no)
    # 审批期间货可能被别的单子用掉了：这里必须重新校验，不能用提交时的判断
    available = segment_qty(session, origin.id, "available")
    if available < transfer.qty:
        raise state_conflict(
            "审批期间可售数量已被占用，调拨无法执行",
            batch_no=origin.batch_no,
            wanted=transfer.qty,
            available=available,
        )

    target_no = transfer_batch_no(session, origin)
    target = ensure_batch(
        session,
        batch_no=target_no,
        sku=origin.sku,
        warehouse_code=transfer.to_warehouse,
        # 关键：库龄继承原批次，不是"今天新入库"。见 I4 与 transfer_batch_no 的说明。
        first_received_at=to_utc(origin.first_received_at),
        unit_cost=origin.unit_cost,
        currency=origin.currency,
        supplier_id=origin.supplier_id,
        quality_status=origin.quality_status,
        now=now,
    )
    apply_delta(session, target, "available", transfer.qty, now=now, ref=transfer.transfer_no)
    target.qty_received = int(transfer.qty)
    apply_delta(session, origin, "available", -transfer.qty, now=now, ref=transfer.transfer_no)

    out_ledger = write_ledger(
        session,
        batch=origin,
        event_type="transfer_out",
        qty_delta=-transfer.qty,
        ref_type=BIZ_TRANSFER,
        ref_no=transfer.transfer_no,
        occurred_at=now,
        source_system="manual:stock_transfer",
    )
    in_ledger = write_ledger(
        session,
        batch=target,
        event_type="transfer_in",
        qty_delta=transfer.qty,
        ref_type=BIZ_TRANSFER,
        ref_no=transfer.transfer_no,
        occurred_at=now,
        source_system="manual:stock_transfer",
    )
    version = _refresh_snapshot(
        session, [out_ledger.id, in_ledger.id], now=now, generated_by=f"stock_transfer:{transfer.transfer_no}"
    )
    transfer.status = "applied"
    transfer.to_batch_no = target_no
    transfer.applied_at = now
    transfer.applied_by = actor
    session.flush()
    return {
        "transfer_no": transfer.transfer_no,
        "status": transfer.status,
        "applied": True,
        "from_batch_no": transfer.from_batch_no,
        "to_batch_no": target_no,
        "qty": int(transfer.qty),
        "snapshot_version": version,
    }


def _apply_scrap(
    session: Session,
    approval: Approval,
    *,
    now: datetime,
    actor: str,
    rejected: bool,
) -> dict[str, Any]:
    scrap = session.execute(
        select(StockScrap).where(StockScrap.scrap_no == approval.biz_id)
    ).scalar_one_or_none()
    if scrap is None:
        raise not_found("报损单", approval.biz_id)
    if rejected:
        scrap.status = "rejected"
        session.flush()
        return {"scrap_no": scrap.scrap_no, "status": scrap.status, "applied": False}
    if scrap.status == "applied":
        return {
            "scrap_no": scrap.scrap_no,
            "status": scrap.status,
            "applied": True,
            "replayed": True,
            "qty": int(scrap.qty),
        }

    batch = session.get(Batch, scrap.batch_id)
    if batch is None:
        raise state_conflict("报损批次已不存在", batch_no=scrap.batch_no)

    apply_delta(session, batch, scrap.segment, -scrap.qty, now=now, ref=scrap.scrap_no)
    ledger = write_ledger(
        session,
        batch=batch,
        event_type="scrap",
        qty_delta=-scrap.qty,
        ref_type=BIZ_SCRAP,
        ref_no=scrap.scrap_no,
        occurred_at=now,
        source_system="manual:stock_scrap",
    )
    version = _refresh_snapshot(
        session, [ledger.id], now=now, generated_by=f"stock_scrap:{scrap.scrap_no}"
    )
    scrap.status = "applied"
    scrap.applied_at = now
    scrap.applied_by = actor
    session.flush()
    return {
        "scrap_no": scrap.scrap_no,
        "status": scrap.status,
        "applied": True,
        "qty": int(scrap.qty),
        "segment": scrap.segment,
        "amount": str(scrap.amount),
        "qty_after": int(batch.qty_remaining),
        "snapshot_version": version,
    }


# ---------------------------------------------------------------- 视图


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (to_utc(value)).isoformat()


def count_view(count: StockCount, *, lines: list[StockCountLine] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "count_no": count.count_no,
        "warehouse_code": count.warehouse_code,
        "scope_sku": count.scope_sku,
        "status": count.status,
        "status_label": {
            "counting": "盘点中",
            "submitted": "待审批",
            "approved": "待执行",
            "applied": "已调整",
            "rejected": "已驳回",
            "cancelled": "已作废",
        }.get(count.status, count.status),
        "book_qty": int(count.book_qty),
        "counted_qty": int(count.counted_qty),
        "diff_qty": int(count.diff_qty),
        "diff_amount": str(count.diff_amount),
        "currency": count.currency,
        "reason": count.reason,
        "note": count.note,
        "created_by": count.created_by,
        "created_at": _iso(count.created_at),
        "applied_at": _iso(count.applied_at),
        "applied_by": count.applied_by,
        "approval_id": count.approval_id,
        "snapshot_version": count.snapshot_version,
    }
    if lines is not None:
        payload["lines"] = [
            {
                "batch_no": line.batch_no,
                "sku": line.sku,
                "warehouse_code": line.warehouse_code,
                "book_qty": int(line.book_qty),
                "counted_qty": line.counted_qty,
                "diff_qty": int(line.diff_qty or 0),
                "note": line.note,
            }
            for line in lines
        ]
    return payload


def transfer_view(transfer: StockTransfer) -> dict[str, Any]:
    return {
        "transfer_no": transfer.transfer_no,
        "sku": transfer.sku,
        "from_warehouse": transfer.from_warehouse,
        "to_warehouse": transfer.to_warehouse,
        "from_batch_no": transfer.from_batch_no,
        "to_batch_no": transfer.to_batch_no,
        "qty": int(transfer.qty),
        "status": transfer.status,
        "status_label": {
            "submitted": "待审批",
            "approved": "待执行",
            "applied": "已调拨",
            "rejected": "已驳回",
            "cancelled": "已作废",
        }.get(transfer.status, transfer.status),
        "reason": transfer.reason,
        "created_by": transfer.created_by,
        "created_at": _iso(transfer.created_at),
        "applied_at": _iso(transfer.applied_at),
        "applied_by": transfer.applied_by,
        "approval_id": transfer.approval_id,
    }


def scrap_view(scrap: StockScrap) -> dict[str, Any]:
    return {
        "scrap_no": scrap.scrap_no,
        "batch_no": scrap.batch_no,
        "sku": scrap.sku,
        "warehouse_code": scrap.warehouse_code,
        "segment": scrap.segment,
        "segment_label": SEGMENT_LABELS.get(scrap.segment, scrap.segment),
        "qty": int(scrap.qty),
        "amount": str(scrap.amount),
        "currency": scrap.currency,
        "reason": scrap.reason,
        "attachment_no": scrap.attachment_no,
        "status": scrap.status,
        "status_label": {
            "submitted": "待审批",
            "approved": "待执行",
            "applied": "已报损",
            "rejected": "已驳回",
            "cancelled": "已作废",
        }.get(scrap.status, scrap.status),
        "created_by": scrap.created_by,
        "created_at": _iso(scrap.created_at),
        "applied_at": _iso(scrap.applied_at),
        "applied_by": scrap.applied_by,
        "approval_id": scrap.approval_id,
    }


__all__ = [
    "BIZ_COUNT",
    "BIZ_LABELS",
    "BIZ_SCRAP",
    "BIZ_TRANSFER",
    "apply_approved",
    "count_lines",
    "count_view",
    "get_count",
    "open_count",
    "open_scrap",
    "open_transfer",
    "recalc_count",
    "record_counts",
    "scrap_view",
    "submit_count",
    "submit_scrap",
    "submit_transfer",
    "transfer_view",
]
