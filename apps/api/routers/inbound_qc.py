"""仓储部：入库质检卡点（八关 + 三条回流）。

这条链路解决的是一个具体问题：**货已经在路上，但它还不能算库存。**
系统此前是"到货即入账、入账即可售"，中间没有一道能拦住问题货的闸门。
八道卡点就是这道闸门，其中"转可售"是唯一把货变成可用库存的动作。

接口按卡点顺序命名，不做"批量过关"：批量是效率需求，但这套卡点的价值
恰恰在于每一关都有人签过字。要批量，先证明抽样自检做够了。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import InboundOrder, InboundOrderLine
from core.errors import not_found
from core.qc import gates as G
from core.qc import service as qc

router = APIRouter(
    prefix="/inbound-qc", tags=["inbound-qc"], dependencies=[Depends(require_any("inbound:read"))]
)


class CheckRequest(BaseModel):
    gate_code: str = Field(description="卡点代码，见 /inbound-qc/gates")
    result: Literal["pass", "fail", "na"] = Field(description="pass / fail / na（不适用需在备注说明）")
    evidence: dict[str, Any] = Field(default_factory=dict, description="证据：抽检数、扫描结果、照片编号等")
    note: str | None = None
    # fail 时必填原因码；route 不给则用卡点默认回流路径
    reason_code: str | None = None
    route: Literal["rework", "investigation", "rejection"] | None = None
    detail: str | None = None


class ResolveRequest(BaseModel):
    resolution: str = Field(min_length=2, description="处置结论：返工做了什么 / 调查结论 / 转运去向")
    evidence: dict[str, Any] = Field(default_factory=dict)


@router.get("/gates")
def gate_definitions(ctx: Ctx) -> dict:
    """八道卡点的口径。前端直接按这个渲染，不在前端再抄一份文案。"""
    return respond(
        ctx,
        {
            "phases": [
                {
                    "phase": phase,
                    "label": G.PHASE_LABELS[phase],
                    "gates": [gate.as_dict() for gate in G.gates_of(phase)],
                }
                for phase in (G.PHASE_PRE_SHIP, G.PHASE_RECEIVING)
            ],
            "states": [{"code": code, "label": label} for code, label in G.STATE_LABELS.items()],
            "routes": [
                {"code": code, "label": G.ROUTE_LABELS[code], "description": G.ROUTE_DESCRIPTIONS[code]}
                for code in (G.ROUTE_REWORK, G.ROUTE_INVESTIGATION, G.ROUTE_REJECTION)
            ],
            "reasons": [{"code": code, "label": label} for code, label in G.REASONS.items()],
            "rule": "同一阶段按顺序检；八关全过才能转可售；不合格必须选原因码并落到一条回流路径。",
        },
    )


@router.get("/lines")
def lines(
    ctx: Ctx,
    state: str | None = Query(None, description="按质检状态过滤，多个用逗号分隔"),
    limit: int = Query(100, ge=1, le=300),
) -> dict:
    """入库行列表：每行带卡点进度与当前卡在哪一关。"""
    stmt = (
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .order_by(InboundOrderLine.updated_at.desc(), InboundOrderLine.id.desc())
        .limit(limit)
    )
    if state:
        codes = [item.strip() for item in state.split(",") if item.strip()]
        stmt = stmt.where(InboundOrderLine.qc_state.in_(codes))

    rows = ctx.session.execute(stmt).all()
    items = []
    for line, order in rows:
        detail = qc.progress(ctx.session, line)
        items.append(
            {
                "line_id": line.id,
                "po_no": order.po_no,
                "sku": line.sku,
                "warehouse_code": order.warehouse_code,
                "qty_ordered": line.qty_ordered,
                "qty_shipped": line.qty_shipped,
                "qty_received": line.qty_received,
                "expected_arrival_date": line.expected_arrival_date.isoformat()
                if line.expected_arrival_date
                else None,
                "qc_state": line.qc_state,
                "qc_state_label": detail["qc_state_label"],
                "qc_cycle": line.qc_cycle,
                "passed_count": detail["passed_count"],
                "total_count": detail["total_count"],
                "blocking_gate": detail["blocking_gate"],
                "blocking_gate_name": detail["blocking_gate_name"],
                "case": detail["case"],
                "can_release": detail["can_release"],
            }
        )

    summary: dict[str, int] = {}
    for item in items:
        summary[item["qc_state"]] = summary.get(item["qc_state"], 0) + 1
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "by_state": [
                    {"code": code, "label": G.STATE_LABELS.get(code, code), "count": count}
                    for code, count in summary.items()
                ],
                "blocked": len([item for item in items if item["case"]]),
            },
        },
    )


@router.get("/lines/{line_id}")
def line_detail(ctx: Ctx, line_id: str) -> dict:
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("入库行", line_id)
    order = ctx.session.get(InboundOrder, line.inbound_order_id)
    detail = qc.progress(ctx.session, line)
    detail["po_no"] = order.po_no if order else None
    detail["warehouse_code"] = order.warehouse_code if order else None
    detail["qty_ordered"] = line.qty_ordered
    detail["qty_shipped"] = line.qty_shipped
    detail["qty_received"] = line.qty_received
    return respond(ctx, detail)


@router.post("/lines/{line_id}/check")
def check(ctx: Ctx, line_id: str, payload: CheckRequest) -> dict:
    """对一道卡点下结论。失败会建异常单并把整行切到对应回流状态。"""
    ctx.require_perm("inbound:qc")
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("入库行", line_id)

    before = line.qc_state
    result = qc.check_gate(
        ctx.session,
        line,
        gate_code=payload.gate_code,
        result=payload.result,
        evidence=payload.evidence,
        note=payload.note,
        route=payload.route,
        reason_code=payload.reason_code,
        detail=payload.detail,
        actor=ctx.actor,
        now=ctx.clock.now(),
    )

    audit.record(
        ctx,
        "inbound_qc_checked",
        {
            "line_id": line.id,
            "sku": line.sku,
            "gate_code": payload.gate_code,
            "result": payload.result,
            "reason_code": payload.reason_code,
            "route": payload.route,
            "attempt_no": result["attempt_no"],
            "cycle_no": line.qc_cycle,
            "state_before": before,
            "state_after": line.qc_state,
            "case_no": (result["case"] or {}).get("case_no"),
        },
    )
    return respond(ctx, result)


@router.post("/lines/{line_id}/ship")
def ship(ctx: Ctx, line_id: str) -> dict:
    """建货件 / 预约送仓。发货前四关没过不允许发货。"""
    ctx.require_perm("inbound:qc")
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("入库行", line_id)
    before = line.qc_state
    result = qc.mark_shipped(ctx.session, line, actor=ctx.actor, now=ctx.clock.now())
    audit.record(
        ctx,
        "inbound_shipped",
        {
            "line_id": line.id,
            "sku": line.sku,
            "state_before": before,
            "state_after": line.qc_state,
            "qty_shipped": line.qty_shipped,
        },
    )
    return respond(ctx, result)


@router.post("/lines/{line_id}/receive")
def receive(ctx: Ctx, line_id: str) -> dict:
    """到仓签收，进入到仓质检。"""
    ctx.require_perm("inbound:qc")
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("入库行", line_id)
    before = line.qc_state
    result = qc.mark_received(ctx.session, line, actor=ctx.actor, now=ctx.clock.now())
    audit.record(
        ctx,
        "inbound_received",
        {
            "line_id": line.id,
            "sku": line.sku,
            "state_before": before,
            "state_after": line.qc_state,
            "qty_received": line.qty_received,
        },
    )
    return respond(ctx, result)


@router.post("/lines/{line_id}/release")
def release(ctx: Ctx, line_id: str) -> dict:
    """转可售。八关全过才会成功——这是库存"算数"的唯一开关。"""
    ctx.require_perm("inbound:qc")
    line = ctx.session.get(InboundOrderLine, line_id)
    if line is None:
        raise not_found("入库行", line_id)
    result = qc.release(ctx.session, line, actor=ctx.actor, now=ctx.clock.now())
    audit.record(
        ctx,
        "inbound_released",
        {
            "line_id": line.id,
            "sku": line.sku,
            "qty": result["qty"],
            "batch_no": result["batch"]["batch_no"],
            "batch_created": result["batch"]["created"],
            "cycle_no": line.qc_cycle,
        },
    )
    return respond(ctx, result)


@router.post("/cases/{case_no}/resolve")
def resolve(ctx: Ctx, case_no: str, payload: ResolveRequest) -> dict:
    """关闭卡点异常。返工/调查回到原关卡重检；拒收则整轮作废、从发货前重来。"""
    ctx.require_perm("inbound:qc")
    from core.db.models import InboundQcCase

    case = (
        ctx.session.execute(select(InboundQcCase).where(InboundQcCase.case_no == case_no))
        .scalars()
        .first()
    )
    if case is None:
        raise not_found("卡点异常单", case_no)

    result = qc.resolve_case(
        ctx.session,
        case,
        resolution=payload.resolution,
        evidence=payload.evidence,
        actor=ctx.actor,
        now=ctx.clock.now(),
    )
    audit.record(
        ctx,
        "inbound_qc_case_resolved",
        {
            "case_no": case.case_no,
            "sku": case.sku,
            "gate_code": case.gate_code,
            "route": case.route,
            "resolution": payload.resolution,
            "reopen_gate": result["reopen_gate"],
            "qc_cycle": result["qc_cycle"],
        },
    )
    return respond(ctx, result)
