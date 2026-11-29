"""库存写单据接口：盘点 / 调拨 / 报损。

**这三个接口补的是一个真实断点。** 在此之前 `apps/api/routers/inventory.py` 只有四个
GET，库存只能看不能动；而 `core/imports/opening.py` 和 README 已经在说「改数量请走
盘点差异」——那句话指向的功能并不存在。三类单据上线后，这句话才是真的。

**为什么都要过审批。** 三个动作都能凭空改变账面库存。一个人能在没人知道的情况下把
库存改掉，账就不可信；而"库存账不可信"会让所有 Agent 的结论一起作废，因为它们的
输入就是库存。审批在 `core/gate/approval.py`，执行在 `core/inventory/stock_docs.py`。

**为什么建单与提交分成两步（盘点）。** 盘点中间有"录实盘数"这一步，可能跨天、分批录。
调拨和报损没有中间态，所以建单即提交，少一次点击也少一个"建了单忘了提交"的悬挂单。
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import StockCount, StockScrap, StockTransfer
from core.errors import not_found
from core.inventory import stock_docs
from core.paging import paginate_keyset, paginate_stmt

router = APIRouter(prefix="/inventory", tags=["inventory-ops"])


# ---------------------------------------------------------------- 请求体


class OpenCountRequest(BaseModel):
    warehouse_code: str = Field(min_length=1, max_length=16, description="盘点仓库")
    scope_sku: str | None = Field(None, max_length=64, description="只盘某个 SKU；留空表示全仓")
    note: str | None = Field(None, max_length=500, description="盘点说明（零差异时必填）")


class CountLineEntry(BaseModel):
    batch_no: str = Field(min_length=1, max_length=32)
    counted_qty: int = Field(ge=0, description="实盘数量")
    note: str | None = Field(None, max_length=200, description="差异说明")


class RecordCountsRequest(BaseModel):
    entries: list[CountLineEntry] = Field(min_length=1, max_length=500)


class TransferRequest(BaseModel):
    batch_no: str = Field(min_length=1, max_length=32, description="调出批次")
    to_warehouse: str = Field(min_length=1, max_length=16, description="调入仓库")
    qty: int = Field(gt=0, description="调拨数量（只从可售分段扣）")
    reason: str | None = Field(None, max_length=500)


class ScrapRequest(BaseModel):
    batch_no: str = Field(min_length=1, max_length=32)
    qty: int = Field(gt=0)
    segment: str = Field("available", description="从哪个分段报损：available / unsellable / frozen / reserved")
    reason: str = Field(min_length=5, max_length=500, description="报损原因（必填）")
    attachment_no: str | None = Field(None, max_length=32, description="破损照片等凭证的附件号")


# ---------------------------------------------------------------- 盘点


@router.post("/counts")
def open_count(ctx: Ctx, payload: OpenCountRequest) -> dict:
    """建盘点单。账面数在建单那一刻固化，一行一个批次。"""
    ctx.require_perm("inventory:count")
    count = stock_docs.open_count(
        ctx.session,
        warehouse_code=payload.warehouse_code,
        scope_sku=payload.scope_sku,
        note=payload.note,
        created_by=ctx.actor,
        now=ctx.clock.now(),
    )
    lines = stock_docs.count_lines(ctx.session, count.id)
    audit.record(
        ctx,
        "stock_count_opened",
        {
            "count_no": count.count_no,
            "warehouse_code": count.warehouse_code,
            "scope_sku": count.scope_sku or "",
            "lines": len(lines),
            "book_qty": int(count.book_qty),
            "snapshot_version": count.snapshot_version,
        },
    )
    return respond(ctx, stock_docs.count_view(count, lines=lines))


@router.get("/counts")
def list_counts(
    ctx: Ctx,
    pg: PageQ,
    status: str | None = Query(None, description="按状态筛选：counting / submitted / applied / rejected"),
    warehouse_code: str | None = Query(None),
    after: str | None = Query(None, description="游标：盘点单只增不改历史，适合游标深翻页"),
) -> dict:
    ctx.require_perm("inventory:count")
    stmt = select(StockCount)
    if status:
        stmt = stmt.where(StockCount.status == status)
    if warehouse_code:
        stmt = stmt.where(StockCount.warehouse_code == warehouse_code)
    if after:
        rows, pagination = paginate_keyset(
            ctx.session, stmt, StockCount.created_at, pg, cursor=after
        )
    else:
        rows, pagination = paginate_stmt(
            ctx.session, stmt.order_by(StockCount.created_at.desc(), StockCount.id.desc()), pg
        )
    items = [stock_docs.count_view(row) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": pagination.get("total"),
                "pending": sum(1 for item in items if item["status"] in ("counting", "submitted")),
            },
        },
        extra={"pagination": pagination},
    )


@router.get("/counts/{count_no}")
def get_count(ctx: Ctx, count_no: str) -> dict:
    ctx.require_perm("inventory:count")
    count = stock_docs.get_count(ctx.session, count_no)
    lines = stock_docs.count_lines(ctx.session, count.id)
    return respond(ctx, stock_docs.count_view(count, lines=lines))


@router.post("/counts/{count_no}/lines")
def record_counts(ctx: Ctx, count_no: str, payload: RecordCountsRequest) -> dict:
    """录实盘数。可分批多次调用；提交后就不能再改。"""
    ctx.require_perm("inventory:count")
    count = stock_docs.get_count(ctx.session, count_no)
    summary = stock_docs.record_counts(
        ctx.session,
        count,
        [entry.model_dump() for entry in payload.entries],
        now=ctx.clock.now(),
    )
    audit.record(
        ctx,
        "stock_count_recorded",
        {
            "count_no": count_no,
            "entries": len(payload.entries),
            "diff_qty": summary["diff_qty"],
            "pending_lines": summary["pending_lines"],
        },
    )
    return respond(ctx, summary)


@router.post("/counts/{count_no}/submit")
def submit_count(ctx: Ctx, count_no: str) -> dict:
    """提交盘点差异审批。未录完的批次会被拦住——未盘不等于盘亏。"""
    ctx.require_perm("inventory:count")
    count = stock_docs.get_count(ctx.session, count_no)
    approval = stock_docs.submit_count(
        ctx.session, count, requested_by=ctx.actor, now=ctx.clock.now()
    )
    audit.record(
        ctx,
        "stock_count_submitted",
        {
            "count_no": count_no,
            "approval_no": approval.approval_no,
            "diff_qty": int(count.diff_qty),
            "diff_amount": str(count.diff_amount),
            "lines_with_diff": sum(
                1 for line in stock_docs.count_lines(ctx.session, count.id) if line.diff_qty
            ),
        },
    )
    return respond(
        ctx,
        {
            **stock_docs.count_view(count),
            "approval_no": approval.approval_no,
            "approval_id": approval.id,
        },
        extra={"action": "submit"},
    )


# ---------------------------------------------------------------- 调拨


@router.post("/transfers")
def create_transfer(ctx: Ctx, payload: TransferRequest) -> dict:
    """建调拨单并直接提交审批（没有中间态）。"""
    ctx.require_perm("inventory:transfer")
    transfer = stock_docs.open_transfer(
        ctx.session,
        batch_no=payload.batch_no,
        to_warehouse=payload.to_warehouse,
        qty=payload.qty,
        reason=payload.reason,
        created_by=ctx.actor,
        now=ctx.clock.now(),
    )
    approval = stock_docs.submit_transfer(
        ctx.session, transfer, requested_by=ctx.actor, now=ctx.clock.now()
    )
    audit.record(
        ctx,
        "stock_transfer_created",
        {
            "transfer_no": transfer.transfer_no,
            "sku": transfer.sku,
            "from_warehouse": transfer.from_warehouse,
            "to_warehouse": transfer.to_warehouse,
            "qty": int(transfer.qty),
            "approval_no": approval.approval_no,
        },
    )
    return respond(
        ctx,
        {**stock_docs.transfer_view(transfer), "approval_no": approval.approval_no},
        extra={"action": "submit"},
    )


@router.get("/transfers")
def list_transfers(
    ctx: Ctx,
    pg: PageQ,
    status: str | None = Query(None),
    sku: str | None = Query(None),
) -> dict:
    ctx.require_perm("inventory:transfer")
    stmt = select(StockTransfer)
    if status:
        stmt = stmt.where(StockTransfer.status == status)
    if sku:
        stmt = stmt.where(StockTransfer.sku == sku)
    rows, pagination = paginate_stmt(
        ctx.session, stmt.order_by(StockTransfer.created_at.desc(), StockTransfer.id.desc()), pg
    )
    items = [stock_docs.transfer_view(row) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": pagination.get("total"),
                "pending": sum(1 for item in items if item["status"] == "submitted"),
            },
        },
        extra={"pagination": pagination},
    )


@router.get("/transfers/{transfer_no}")
def get_transfer(ctx: Ctx, transfer_no: str) -> dict:
    ctx.require_perm("inventory:transfer")
    row = ctx.session.execute(
        select(StockTransfer).where(StockTransfer.transfer_no == transfer_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("调拨单", transfer_no)
    return respond(ctx, stock_docs.transfer_view(row))


# ---------------------------------------------------------------- 报损


@router.post("/scraps")
def create_scrap(ctx: Ctx, payload: ScrapRequest) -> dict:
    """建报损单并直接提交审批。原因必填——报损是"东西没了"，没有原因无法复核。"""
    ctx.require_perm("inventory:scrap")
    scrap = stock_docs.open_scrap(
        ctx.session,
        batch_no=payload.batch_no,
        qty=payload.qty,
        segment=payload.segment,
        reason=payload.reason,
        attachment_no=payload.attachment_no,
        created_by=ctx.actor,
        now=ctx.clock.now(),
    )
    approval = stock_docs.submit_scrap(
        ctx.session, scrap, requested_by=ctx.actor, now=ctx.clock.now()
    )
    audit.record(
        ctx,
        "stock_scrap_created",
        {
            "scrap_no": scrap.scrap_no,
            "batch_no": scrap.batch_no,
            "segment": scrap.segment,
            "qty": int(scrap.qty),
            "amount": str(scrap.amount),
            "reason": scrap.reason,
            "attachment_no": scrap.attachment_no or "",
            "approval_no": approval.approval_no,
        },
    )
    return respond(
        ctx,
        {
            **stock_docs.scrap_view(scrap),
            "approval_no": approval.approval_no,
            "note": "已提交审批：仓储主管批准后才会扣减库存。",
        },
        extra={"action": "submit"},
    )


@router.get("/scraps")
def list_scraps(
    ctx: Ctx,
    pg: PageQ,
    status: str | None = Query(None),
    sku: str | None = Query(None),
) -> dict:
    ctx.require_perm("inventory:scrap")
    stmt = select(StockScrap)
    if status:
        stmt = stmt.where(StockScrap.status == status)
    if sku:
        stmt = stmt.where(StockScrap.sku == sku)
    rows, pagination = paginate_stmt(
        ctx.session, stmt.order_by(StockScrap.created_at.desc(), StockScrap.id.desc()), pg
    )
    items = [stock_docs.scrap_view(row) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": pagination.get("total"),
                "pending": sum(1 for item in items if item["status"] == "submitted"),
                "amount": str(sum((Decimal(item["amount"]) for item in items), start=Decimal("0"))),
            },
        },
        extra={"pagination": pagination},
    )


@router.get("/scraps/{scrap_no}")
def get_scrap(ctx: Ctx, scrap_no: str) -> dict:
    ctx.require_perm("inventory:scrap")
    row = ctx.session.execute(
        select(StockScrap).where(StockScrap.scrap_no == scrap_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("报损单", scrap_no)
    return respond(ctx, stock_docs.scrap_view(row))


__all__ = ["router"]
