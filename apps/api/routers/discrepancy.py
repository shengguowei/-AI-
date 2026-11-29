"""账实差异（A2）：台账、明细、时间线、工单、关闭。"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import DiscrepancyCase, EventInbox, InventoryLedger, TaskTicket
from core.db.sequence import format_code, next_value
from core.errors import not_found
from core.ids import ulid
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/discrepancies", tags=["discrepancy"], dependencies=[Depends(require_any("discrepancy:read"))]
)


class TicketRequest(BaseModel):
    ticket_type: str = "count_review"
    assignee: str = "库存主管"
    due_in_days: int = 1


class CloseRequest(BaseModel):
    resolution: str = Field(..., description="adjusted / no_action / re_count")
    reason: str = Field(..., min_length=5)


@router.get("")
def list_cases(
    ctx: Ctx,
    status: str | None = None,
    sku: str | None = None,
    limit: int = Query(100, ge=1, le=500, description="单页条数"),
    offset: int = Query(0, ge=0, description="跳过条数"),
) -> dict:
    ctx.require("read")
    stmt = select(DiscrepancyCase)
    if status:
        stmt = stmt.where(DiscrepancyCase.status == status)
    if sku:
        stmt = stmt.where(DiscrepancyCase.sku == sku)
    # 列表一定要有上限：数据涨起来之后，无界查询会把内存和响应时间一起拖垮。
    total = ctx.session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        ctx.session.execute(
            stmt.order_by(DiscrepancyCase.detected_at.desc(), DiscrepancyCase.id.desc()).limit(limit).offset(offset)
        )
        .scalars()
        .all()
    )
    return respond(
        ctx,
        [
            {
                "case_id": row.id,
                "case_no": row.case_no,
                "sku": row.sku,
                "warehouse_code": row.warehouse_code,
                "batch_id": row.batch_id,
                "book_qty": row.book_qty,
                "actual_qty": row.actual_qty,
                "diff_qty": row.diff_qty,
                "diff_amount": {"amount": f"{row.diff_amount:.4f}", "currency": row.currency},
                "duration_days": row.duration_days,
                "status": row.status,
                # 来源要露出来：`inbound_qc` 表示这张单是入库卡点"数量不符"开出来的，
                # 页面据此把入口指回入库质检，而不是让用户去盘点记录里找。
                "source": row.source,
                "trust_score": float(row.trust_score) if row.trust_score is not None else None,
                "detected_at": row.detected_at.isoformat(),
                "run_id": row.run_id,
            }
            for row in rows
        ],
        extra={"total": total, "limit": limit, "offset": offset, "has_more": offset + len(rows) < total},
    )


@router.get("/{case_id}")
def detail(ctx: Ctx, case_id: str) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    data = query_tools.discrepancy_detail(tool_ctx, case_id)
    if data is None:
        raise not_found("差异案件", case_id)
    return respond(ctx, data)


@router.get("/{case_id}/timeline")
def timeline(ctx: Ctx, case_id: str, window_days: int = 7) -> dict:
    ctx.require("read")
    case = ctx.session.get(DiscrepancyCase, case_id)
    if case is None:
        raise not_found("差异案件", case_id)
    since = ctx.clock.now() - timedelta(days=window_days)
    events = []
    ledger = ctx.session.execute(
        select(InventoryLedger).where(InventoryLedger.sku == case.sku, InventoryLedger.occurred_at >= since)
    ).scalars().all()
    for row in ledger:
        events.append(
            {
                "type": "ledger",
                "subtype": row.event_type,
                "at": row.occurred_at.isoformat(),
                "qty_delta": row.qty_delta,
                "qty_after": row.qty_after,
                "ref_no": row.ref_no,
                "id": row.id,
            }
        )
    inbox = ctx.session.execute(
        select(EventInbox).where(EventInbox.sku == case.sku, EventInbox.occurred_at >= since)
    ).scalars().all()
    for row in inbox:
        events.append(
            {
                "type": "event",
                "subtype": row.type,
                "at": row.occurred_at.isoformat(),
                "qty_delta": None,
                "qty_after": row.qty,
                "ref_no": row.event_id,
                "id": row.id,
            }
        )
    tickets = ctx.session.execute(
        select(TaskTicket).where(TaskTicket.discrepancy_id == case_id).order_by(TaskTicket.created_at.desc(), TaskTicket.id.desc())
    ).scalars().all()
    for row in tickets:
        events.append(
            {
                "type": "ticket",
                "subtype": row.type,
                "at": row.created_at.isoformat(),
                "qty_delta": None,
                "qty_after": None,
                "ref_no": row.ticket_no,
                "id": row.id,
            }
        )
    events.sort(key=lambda item: item["at"])
    return respond(ctx, {"case_id": case_id, "window_days": window_days, "events": events})


@router.post("/{case_id}/tickets")
def create_ticket(ctx: Ctx, case_id: str, payload: TicketRequest) -> dict:
    ctx.require("draft")
    case = ctx.session.get(DiscrepancyCase, case_id)
    if case is None:
        raise not_found("差异案件", case_id)
    seq = next_value(ctx.session, "ticket")
    ticket = TaskTicket(
        id=ulid(),
        ticket_no=format_code("TK", seq),
        type=payload.ticket_type,
        sku=case.sku,
        batch_id=case.batch_id,
        discrepancy_id=case.id,
        payload={"assignee": payload.assignee, "due_in_days": payload.due_in_days},
        status="open",
        assignee=payload.assignee,
        due_at=ctx.clock.now() + timedelta(days=payload.due_in_days),
        created_at=ctx.clock.now(),
    )
    ctx.session.add(ticket)
    case.status = "reviewing"
    ctx.session.flush()
    return respond(ctx, {"ticket_id": ticket.id, "ticket_no": ticket.ticket_no, "status": ticket.status})


@router.post("/{case_id}/close")
def close_case(ctx: Ctx, case_id: str, payload: CloseRequest) -> dict:
    ctx.require("decide")
    case = ctx.session.get(DiscrepancyCase, case_id)
    if case is None:
        raise not_found("差异案件", case_id)
    case.status = "resolved"
    case.resolution = payload.resolution
    case.updated_at = datetime.now().astimezone()
    ctx.session.flush()
    return respond(
        ctx,
        {
            "case_id": case.id,
            "status": case.status,
            "resolution": case.resolution,
            "reason": payload.reason,
            "note": "关闭仅标记结论，调账仍需独立审批",
        },
    )
