"""事件入口：幂等 + 触发 Agent。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.agents.runner import AgentRunner
from core.db.models import EventInbox

router = APIRouter(prefix="/events", tags=["events"])

TRIGGER_MAP = {
    "count.completed": "discrepancy",
    "return.received": "returns_grading",
    "shipment.delayed": "inventory_risk",
}


class EventEnvelope(BaseModel):
    event_id: str
    type: str
    sku: str | None = None
    warehouse_code: str | None = None
    batch_id: str | None = None
    qty: int | None = None
    occurred_at: datetime
    source_system: str = "wms:mock"
    payload: dict[str, Any] = Field(default_factory=dict)


@router.post("/ingest", status_code=202)
def ingest(ctx: Ctx, payload: EventEnvelope) -> dict:
    ctx.require("run_agent")
    existing = ctx.session.execute(
        select(EventInbox).where(EventInbox.event_id == payload.event_id)
    ).scalar_one_or_none()
    if existing is not None:
        return respond(
            ctx,
            {"event_id": payload.event_id, "accepted": True, "duplicated": True, "triggered_runs": []},
            extra={"idempotent": True},
        )

    within_window = False
    now = ctx.clock.now()
    try:
        within_window = payload.occurred_at.replace(tzinfo=None) <= now.replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        within_window = True

    event = EventInbox(
        id=f"evt_{payload.event_id}"[:32] if len(payload.event_id) < 28 else payload.event_id[:32],
        event_id=payload.event_id,
        type=payload.type,
        sku=payload.sku,
        warehouse_code=payload.warehouse_code,
        batch_id=payload.batch_id,
        qty=payload.qty,
        payload=payload.payload,
        occurred_at=payload.occurred_at,
        source_system=payload.source_system,
        processed_at=ctx.clock.now(),
        status="processed" if within_window else "received",
    )
    ctx.session.add(event)
    ctx.session.flush()

    triggered: list[str] = []
    agent = TRIGGER_MAP.get(payload.type)
    if agent and payload.type == "count.completed" and within_window:
        runner = AgentRunner(ctx.session, ctx.clock, ctx.settings)
        try:
            result = runner.run(
                agent,
                {
                    "sku": payload.sku,
                    "warehouse_code": payload.warehouse_code,
                    "count_event_id": (payload.payload or {}).get("count_task_id", ""),
                },
                trigger="event",
                actor="event:ingest",
                options={"include_drafts": False},
                # 事件可能重投（上游重试、网络重放）。没有这把键，
                # 同一条盘点完成事件会触发两次诊断：两笔模型账单 + 两条互相矛盾的结论。
                idempotency_key=f"event:{payload.event_id}",
            )
            triggered.append(result["run_id"])
        except Exception:  # noqa: BLE001 - 事件触发失败不阻塞入口，状态留在 inbox
            event.status = "failed"
            ctx.session.flush()

    return respond(
        ctx,
        {"event_id": payload.event_id, "accepted": True, "duplicated": False, "triggered_runs": triggered},
    )
