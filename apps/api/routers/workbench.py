"""P1 工作台：首屏聚合。所有数字来自快照与确定性计算，不含 LLM。"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import func, select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.db.models import Approval, DiscrepancyCase, InventorySnapshot, InventorySnapshotLine, ReturnCase
from core.domain import snapshot as snapshot_service
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(prefix="/workbench", tags=["workbench"])


@router.get("/overview")
def overview(ctx: Ctx) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    version = snapshot_service.current_version(ctx.session)
    rows = (
        ctx.session.execute(
            select(InventorySnapshotLine).join(
                InventorySnapshot,
                InventorySnapshot.id == InventorySnapshotLine.snapshot_id,
            ).where(InventorySnapshot.snapshot_version == version)
        ).scalars().all()
        if version
        else []
    )
    stock_value = sum((Decimal(str(row.amount)) for row in rows), Decimal("0"))
    total_qty = sum(row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty for row in rows)
    over_90 = sum(
        row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty for row in rows if row.age_days > 90
    )

    risks = []
    for item in query_tools.risk_rows(tool_ctx)[:6]:
        if item["level"] == "green":
            continue
        message = (
            f"覆盖 {item['coverage_days']:g} 天，缺口日 {item['gap_date']}，首日缺 {item['gap_qty']:g} 件"
            if item["gap_date"]
            else f"覆盖 {item['coverage_days']:g} 天"
        )
        risks.append(
            {
                "level": item["level"],
                "sku": item["sku"],
                "warehouse_code": item["warehouse_code"],
                "type": "stockout",
                "message": message,
                "gap_date": item["gap_date"],
                "action_hint": "查看推演",
            }
        )

    open_cases = ctx.session.execute(
        select(DiscrepancyCase).where(DiscrepancyCase.status.in_(["open", "reviewing"]))
    ).scalars().all()
    for case in open_cases[:3]:
        risks.append(
            {
                "level": "yellow",
                "sku": case.sku,
                "warehouse_code": case.warehouse_code,
                "type": "discrepancy",
                "message": f"账实差异 {case.diff_qty} 件待复核（{case.case_no}）",
                "action_hint": "查看差异诊断",
            }
        )

    pending_returns = ctx.session.execute(
        select(func.count(ReturnCase.id)).where(ReturnCase.qc_status.in_(["pending", "in_progress"]))
    ).scalar_one()
    if pending_returns:
        risks.append(
            {
                "level": "yellow",
                "sku": "SKU-A",
                "warehouse_code": "WH-A",
                "type": "return_pending",
                "message": f"{pending_returns} 单退货已回仓待质检，未质检不计可售",
                "action_hint": "查看退货分级",
            }
        )

    if over_90 and total_qty and over_90 / total_qty > 0.3:
        risks.append(
            {
                "level": "yellow",
                "sku": "SKU-A",
                "warehouse_code": "WH-A",
                "type": "aging",
                "message": f"超 90 天 {over_90} 件，占比 {over_90 / total_qty:.0%}",
                "action_hint": "查看库龄诊断",
            }
        )

    pending_approvals = ctx.session.execute(
        select(func.count(Approval.id)).where(Approval.status == "pending")
    ).scalar_one()
    sku_count = ctx.session.execute(
        select(func.count(func.distinct(InventorySnapshotLine.sku + "|" + InventorySnapshotLine.warehouse_code)))
    ).scalar_one()

    return respond(
        ctx,
        {
            "as_of": snapshot_service.current_snapshot(ctx.session).as_of.isoformat() if version else None,
            "kpi": {
                "sku_in_stock": int(sku_count),
                "stock_value": {"amount": f"{stock_value:.4f}", "currency": "USD"},
                "age_over_90_ratio": round(over_90 / total_qty, 3) if total_qty else 0,
                "inventory_trust_score": query_tools.trust_score(tool_ctx),
            },
            "risks": risks,
            "pending_approvals": int(pending_approvals),
            "pending_returns": int(pending_returns),
            "degraded": not ctx.settings.llm_enabled,
        },
    )
