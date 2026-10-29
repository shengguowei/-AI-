"""Agent 运行、运行记录、工具轨迹、证据溯源。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.agents.runner import AgentRunner
from core.db.models import AgentRun, EvidenceItem, ToolCall
from core.errors import not_found
from core.tools.spec import ToolContext

router = APIRouter(tags=["agents"])


class RunRequest(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)
    trigger: str = "manual"
    options: dict[str, Any] = Field(default_factory=dict)


@router.post("/agents/{agent}/run")
def run_agent(ctx: Ctx, agent: str, payload: RunRequest) -> dict:
    ctx.require("run_agent")
    runner = AgentRunner(ctx.session, ctx.clock, ctx.settings)
    result = runner.run(
        agent,
        payload.input,
        trigger=payload.trigger,
        actor=ctx.actor,
        options=payload.options,
        trace_id=ctx.trace_id,
        parent_span_id=ctx.span_id or None,
    )
    data = dict(result["output"])
    data["tool_trace"] = result["tool_trace"]
    return respond(
        ctx,
        data,
        degraded=result["degraded"],
        extra={
            "run_id": result["run_id"],
            "run_status": result["status"],
            "duration_ms": result["duration_ms"],
            "trace_id": result.get("trace_id"),
        },
    )


@router.get("/runs")
def list_runs(
    ctx: Ctx,
    agent: str | None = None,
    status: str | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> dict:
    ctx.require("read")
    stmt = select(AgentRun)
    if agent:
        stmt = stmt.where(AgentRun.agent == agent)
    if status:
        stmt = stmt.where(AgentRun.status == status)
    rows = ctx.session.execute(stmt.order_by(AgentRun.started_at.desc()).limit(limit)).scalars().all()
    return respond(
        ctx,
        [
            {
                "run_id": row.run_id,
                "agent": row.agent,
                "agent_version": row.agent_version,
                "status": row.status,
                "degraded": row.degraded,
                "trigger": row.trigger,
                "snapshot_version": row.snapshot_version,
                "started_at": row.started_at.isoformat(),
                "duration_ms": row.duration_ms,
                "conclusion": (row.output or {}).get("conclusion", "")[:120],
            }
            for row in rows
        ],
    )


@router.get("/runs/{run_id}")
def get_run(ctx: Ctx, run_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if row is None:
        raise not_found("运行记录", run_id)
    return respond(ctx, row.output or {}, degraded=row.degraded, extra={"run_status": row.status})


@router.get("/runs/{run_id}/tools")
def get_run_tools(ctx: Ctx, run_id: str) -> dict:
    ctx.require("read")
    rows = ctx.session.execute(
        select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)
    ).scalars().all()
    return respond(
        ctx,
        [
            {
                "seq": row.seq,
                "tool_name": row.tool_name,
                "type": row.tool_type,
                "args": row.args,
                "ok": row.ok,
                "elapsed_ms": row.elapsed_ms,
                "source_system": row.source_system,
                "snapshot_version": row.snapshot_version,
                "error_code": row.error_code,
                "result_digest": row.result_digest,
            }
            for row in rows
        ],
    )


@router.post("/runs/{run_id}/cancel")
def cancel_run(ctx: Ctx, run_id: str) -> dict:
    ctx.require("run_agent")
    row = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if row is None:
        raise not_found("运行记录", run_id)
    if row.status in ("queued", "running"):
        row.status = "cancelled"
        ctx.session.flush()
    return respond(ctx, {"run_id": run_id, "status": row.status})


@router.get("/evidence/{evidence_id}")
def evidence(ctx: Ctx, evidence_id: str) -> dict:
    ctx.require("read")
    row = ctx.session.execute(select(EvidenceItem).where(EvidenceItem.id == evidence_id)).scalar_one_or_none()
    if row is None:
        rows = ctx.session.execute(
            select(EvidenceItem).where(EvidenceItem.run_id == evidence_id).limit(1)
        ).scalars().first()
        row = rows
    if row is None:
        alt = ctx.session.execute(
            select(EvidenceItem).where(EvidenceItem.source_pk == evidence_id).limit(1)
        ).scalars().first()
        row = alt
    if row is None:
        raise not_found("证据", evidence_id)

    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    source_row = _resolve_source(ctx, row.source_table, row.source_pk, tool_ctx)
    linked = []
    if row.source_table == "v_inventory_position":
        from core.db.models import InventoryLedger

        sku, _, warehouse = row.source_pk.partition("|")
        linked = [
            item.id
            for item in ctx.session.execute(
                select(InventoryLedger).where(InventoryLedger.sku == sku, InventoryLedger.warehouse_code == warehouse).limit(5)
            ).scalars()
        ]
    return respond(
        ctx,
        {
            "evidence_id": row.id,
            "run_id": row.run_id,
            "claim": row.claim,
            "value": float(row.value_num) if row.value_num is not None else row.value_text,
            "unit": row.unit,
            "source": {"table": row.source_table, "pk": row.source_pk, "row": source_row},
            "snapshot": {"version": row.snapshot_version, "as_of": row.as_of.isoformat()},
            "linked_ledger": linked,
        },
    )


def _resolve_source(ctx: Ctx, table: str, pk: str, tool_ctx: ToolContext) -> Any:
    from core.db.models import (
        Batch,
        EventInbox,
        InboundOrderLine,
        InventoryLedger,
        InventorySnapshotLine,
        ProductMapping,
        ReturnCase,
        SalesDaily,
    )

    if table == "v_inventory_position":
        sku, _, warehouse = pk.partition("|")
        from core.domain import snapshot as snapshot_service

        summary = snapshot_service.position_summary(ctx.session, sku, warehouse)
        return {
            "sku": summary["sku"],
            "warehouse_code": summary["warehouse_code"],
            "available_qty": summary["available_qty"],
            "reserved_qty": summary["reserved_qty"],
            "unsellable_qty": summary["unsellable_qty"],
            "frozen_qty": summary["frozen_qty"],
            "in_transit_qty": summary["in_transit_qty"],
            "amount": f"{summary['amount']:.4f}",
            "currency": "USD",
        }
    if table == "sales_daily":
        sku, _, rest = pk.partition("|")
        warehouse, _, window = rest.partition("|")
        rows = ctx.session.execute(
            select(SalesDaily).where(SalesDaily.sku == sku, SalesDaily.warehouse_code == warehouse).order_by(SalesDaily.stat_date.desc()).limit(7)
        ).scalars().all()
        return {
            "sku": sku,
            "warehouse_code": warehouse,
            "window": window,
            "avg_daily": round(sum(r.qty for r in rows) / max(len(rows), 1), 2),
            "sample_days": len(rows),
        }
    if table == "inbound_order_line":
        row = ctx.session.get(InboundOrderLine, pk)
        return (
            {
                "line_id": row.id,
                "sku": row.sku,
                "qty_ordered": row.qty_ordered,
                "qty_open": row.qty_open,
                "expected_sellable_date": row.expected_sellable_date.isoformat() if row.expected_sellable_date else None,
                "status": row.status,
            }
            if row
            else None
        )
    if table == "product_mapping":
        sku, _, warehouse = pk.partition("|")
        row = ctx.session.execute(
            select(ProductMapping).where(ProductMapping.sku == sku, ProductMapping.warehouse_code == warehouse)
        ).scalar_one_or_none()
        return {"sku": sku, "box_qty": row.box_qty if row else None, "title_cn": row.title_cn if row else None}
    if table == "batch":
        row = ctx.session.get(Batch, pk)
        return (
            {
                "batch_id": row.id,
                "batch_no": row.batch_no,
                "first_received_at": row.first_received_at.isoformat(),
                "qty_remaining": row.qty_remaining,
                "bin_code": row.bin_code,
                "quality_status": row.quality_status,
            }
            if row
            else None
        )
    if table == "inventory_snapshot_line":
        stmt = select(InventorySnapshotLine).where(InventorySnapshotLine.batch_id == pk)
        row = ctx.session.execute(stmt.order_by(InventorySnapshotLine.created_at.desc())).scalars().first()
        if row is None:
            return None
        return {
            "batch_id": row.batch_id,
            "sku": row.sku,
            "available_qty": row.available_qty,
            "reserved_qty": row.reserved_qty,
            "unsellable_qty": row.unsellable_qty,
            "age_days": row.age_days,
            "amount": f"{row.amount:.4f}",
        }
    if table == "event_inbox":
        row = ctx.session.execute(select(EventInbox).where(EventInbox.event_id == pk)).scalar_one_or_none()
        return (
            {"event_id": row.event_id, "type": row.type, "qty": row.qty, "payload": row.payload, "occurred_at": row.occurred_at.isoformat()}
            if row
            else None
        )
    if table == "inventory_ledger":
        row = ctx.session.get(InventoryLedger, pk)
        return (
            {
                "id": row.id,
                "event_type": row.event_type,
                "qty_delta": row.qty_delta,
                "qty_after": row.qty_after,
                "ref_no": row.ref_no,
                "occurred_at": row.occurred_at.isoformat(),
            }
            if row
            else None
        )
    if table == "return_case":
        row = ctx.session.get(ReturnCase, pk)
        return (
            {
                "rma_no": row.rma_no,
                "qty": row.qty,
                "refund_status": row.refund_status,
                "physical_status": row.physical_status,
                "qc_status": row.qc_status,
                "image_score": float(row.image_score) if row.image_score is not None else None,
            }
            if row
            else None
        )
    if table in ("operation_log", "sync_log"):
        from core.adapters.base import get_adapter

        logs = get_adapter("wms").get_operation_logs(tool_ctx, sku="SKU-A", window_days=7).data if table == "operation_log" else get_adapter("oms").get_sync_logs(tool_ctx, sku="SKU-A", window_days=7).data
        return {"note": "外部旁路日志（Mock 数据集）", "rows": logs}
    return {"note": f"{table} 为计算/聚合来源，原始行见同名接口"}
