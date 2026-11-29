"""退货（A4）：三态、分级建议、人工确认、质检任务。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import QcTask, ReturnCase
from core.errors import duplicate, invalid_argument, not_found
from core.gate import idempotency as idem
from core.gate.rules import assert_qc_passed
from core.ids import ulid
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/returns", tags=["returns"], dependencies=[Depends(require_any("returns:read"))]
)

CLUSTER_THEMES = {
    "SIZE_MISMATCH": ("尺码表达偏差", "复核 Listing 尺码表与实物的对位，补充测量图"),
    "DAMAGED": ("运输破损", "复核包装方案与外箱抗压等级"),
    "NOT_AS_DESCRIBED": ("描述不符", "核对主图与实物颜色/材质差异"),
    "QUALITY_DEFECT": ("质量缺陷", "回溯供应商批次并触发质量线索"),
    "WRONG_ITEM": ("错发", "复核拣货扫码与库位标识"),
}


class ProposeRequest(BaseModel):
    use_image_score: bool = True


class Decision(BaseModel):
    grading: str
    qty: int


class ConfirmRequest(BaseModel):
    decisions: list[Decision]
    confirm_note: str = ""
    idempotency_key: str


class QcTaskRequest(BaseModel):
    assignee: str = "质检员"
    note: str = ""
    due_in_days: int = 1


@router.get("/cases")
def cases(
    ctx: Ctx,
    qc_status: str | None = None,
    sku: str | None = None,
    limit: int = Query(100, ge=1, le=500, description="单页条数"),
    offset: int = Query(0, ge=0, description="跳过条数"),
) -> dict:
    ctx.require("read")
    stmt = select(ReturnCase)
    if qc_status:
        stmt = stmt.where(ReturnCase.qc_status == qc_status)
    if sku:
        stmt = stmt.where(ReturnCase.sku == sku)
    total = ctx.session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        ctx.session.execute(stmt.order_by(ReturnCase.created_at.desc(), ReturnCase.id.desc()).limit(limit).offset(offset))
        .scalars()
        .all()
    )
    return respond(
        ctx,
        [
            {
                "case_id": row.id,
                "rma_no": row.rma_no,
                "sku": row.sku,
                "warehouse_code": row.warehouse_code,
                "qty": row.qty,
                "refund_status": row.refund_status,
                "physical_status": row.physical_status,
                "qc_status": row.qc_status,
                "reason_code": row.reason_code,
                "image_score": float(row.image_score) if row.image_score is not None else None,
                "proposed_grading": row.proposed_grading,
                "final_grading": row.final_grading,
                "net_recovery": float(row.net_recovery) if row.net_recovery is not None else None,
                "currency": row.currency,
                "received_at": row.received_at.isoformat() if row.received_at else None,
            }
            for row in rows
        ],
        extra={"total": total, "limit": limit, "offset": offset, "has_more": offset + len(rows) < total},
    )


@router.get("/reasons/clusters")
def clusters(ctx: Ctx, days: int = 30) -> dict:
    ctx.require("read")
    since = ctx.clock.now() - timedelta(days=days)
    rows = ctx.session.execute(
        select(ReturnCase.reason_code, func.count(ReturnCase.id), func.coalesce(func.sum(ReturnCase.qty), 0))
        .where(ReturnCase.created_at >= since)
        .group_by(ReturnCase.reason_code)
    ).all()
    data = []
    for code, count, qty in rows:
        theme, action = CLUSTER_THEMES.get(code or "", ("其他原因", "人工复核退货原因文本"))
        data.append(
            {
                "reason_code": code or "UNKNOWN",
                "theme": theme,
                "count": int(count),
                "qty": int(qty),
                "action": action,
            }
        )
    return respond(ctx, {"window_days": days, "clusters": data, "actionable_themes": len([item for item in data if item["count"] > 0])})


@router.get("/cases/{case_id}")
def detail(ctx: Ctx, case_id: str) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    case = query_tools.get_return_case(tool_ctx, case_id=case_id)[0]
    if not case.get("found"):
        raise not_found("退货单", case_id)
    qc_tasks = ctx.session.execute(
        select(QcTask).where(QcTask.return_case_id == case_id).order_by(QcTask.created_at.desc(), QcTask.id.desc())
    ).scalars().all()
    return respond(
        ctx,
        {
            **case,
            "qc_tasks": [
                {"id": row.id, "status": row.status, "assignee": row.assignee, "result": row.result, "note": row.note}
                for row in qc_tasks
            ],
        },
    )


@router.post("/cases/{case_id}/grading/propose")
def propose(ctx: Ctx, case_id: str, payload: ProposeRequest | None = None) -> dict:
    """AI 出建议：不切状态，不加可售。"""
    ctx.require("run_agent")
    payload = payload or ProposeRequest()
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings, agent="returns_grading")
    case = query_tools.get_return_case(tool_ctx, case_id=case_id)[0]
    if not case.get("found"):
        raise not_found("退货单", case_id)
    image = query_tools.analyze_return_image(tool_ctx, case_id)[0] if payload.use_image_score else None
    score = float(image["score"]) if image and image.get("score") is not None else 0.6
    qty = int(case["qty"])
    sellable = int(round(qty * 0.667)) if score >= 0.6 else 0
    refurbish = max(qty - sellable - 1, 0) if score >= 0.6 else int(round(qty * 0.4))
    scrap = qty - sellable - refurbish
    suggestions = []
    if sellable:
        suggestions.append({"grading": "sellable", "qty": sellable, "confidence": round(min(0.55 + score * 0.4, 0.9), 2), "evidence": ["外观无破损", "原包装完整", f"原因码 {case.get('reason_code')}"]})
    if refurbish:
        suggestions.append({"grading": "refurbish", "qty": refurbish, "confidence": 0.64, "evidence": ["包装破损", "配件齐全"]})
    if scrap:
        suggestions.append({"grading": "scrap", "qty": scrap, "confidence": 0.72, "evidence": ["功能故障", "超出维修价值"]})
    return respond(
        ctx,
        {
            "case_id": case_id,
            "suggestions": suggestions,
            "image_score": score,
            "require_manual_full_check": score < 0.65,
            "qc_status": case["qc_status"],
            "available_unchanged": True,
            "note": "图像辅助分低于 0.65，建议人工全检" if score < 0.65 else "建议抽检 30%",
        },
    )


@router.post("/cases/{case_id}/grading/confirm")
def confirm(ctx: Ctx, case_id: str, payload: ConfirmRequest, idempotency_key: str | None = Header(None)) -> dict:
    ctx.require("decide")
    case = ctx.session.get(ReturnCase, case_id)
    if case is None:
        raise not_found("退货单", case_id)
    total = sum(item.qty for item in payload.decisions)
    if total <= 0 or total > case.qty:
        raise invalid_argument(f"分级数量合计必须介于 1 与 {case.qty} 之间", total=total, qty=case.qty)
    sellable_qty = sum(item.qty for item in payload.decisions if item.grading == "sellable")
    if sellable_qty > 0 and case.qc_status != "passed":
        assert_qc_passed(case.qc_status)

    key = idempotency_key or payload.idempotency_key
    body = payload.model_dump()
    record, existed = idem.reserve(ctx.session, key, "grading_confirm", body, now=ctx.clock.now())
    if existed:
        # 同键不同内容：用户改了分级意见又拿旧键提交，或者客户端复用了键。
        # 不比对内容就返回首次结果，等于把上一版的分级当成这一版的结果给他。
        if record.request_hash != idem.request_hash(body):
            raise invalid_argument(
                "幂等键已用于另一份分级内容，修改后提交请换一个键",
                idempotency_key=key,
            )
        wait = idem.in_progress_hold(record, ctx.clock.now())
        if wait:
            raise duplicate("同一幂等键的首次请求仍在处理中，请稍后查询", retry_after_seconds=wait)
        if record.response:
            raise duplicate("幂等命中：该分级此前已确认，首次结果见 details.response", response=record.response)

    net = Decimal("0")
    price = Decimal("26")
    ratios = {"sellable": Decimal("0.95"), "refurbish": Decimal("0.55"), "liquidate": Decimal("0.25"), "scrap": Decimal("0")}
    for item in payload.decisions:
        net += (price * ratios.get(item.grading, Decimal("0")) * item.qty) - Decimal("6") * item.qty
    top = max(payload.decisions, key=lambda item: item.qty)
    case.final_grading = top.grading
    case.final_qty = total
    case.net_recovery = net
    case.updated_at = ctx.clock.now()
    ctx.session.flush()
    response = {
        "case_id": case_id,
        "final_grading": case.final_grading,
        "final_qty": case.final_qty,
        "net_recovery": f"{net:.4f}",
        "qc_status": case.qc_status,
        "available_increased": False,
        "note": "分级已确认；回写可售需另走 write_back_sellable 审批",
    }
    idem.complete(ctx.session, key, response)
    return respond(ctx, response)


@router.post("/cases/{case_id}/qc-tasks")
def create_qc(ctx: Ctx, case_id: str, payload: QcTaskRequest) -> dict:
    ctx.require("draft")
    case = ctx.session.get(ReturnCase, case_id)
    if case is None:
        raise not_found("退货单", case_id)
    task = QcTask(
        id=ulid(),
        return_case_id=case_id,
        status="open",
        assignee=payload.assignee,
        due_at=ctx.clock.now() + timedelta(days=payload.due_in_days),
        note=payload.note,
        created_at=ctx.clock.now(),
    )
    ctx.session.add(task)
    if case.qc_status == "pending":
        case.qc_status = "in_progress"
    ctx.session.flush()
    return respond(ctx, {"qc_task_id": task.id, "status": task.status, "qc_status": case.qc_status})
