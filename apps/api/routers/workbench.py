"""P1 工作台：首屏聚合。所有数字来自快照与确定性计算，不含 LLM。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.auth import rbac
from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    ActionLog,
    Approval,
    AppUser,
    DiscrepancyCase,
    InboundOrder,
    InboundOrderLine,
    InventorySnapshot,
    InventorySnapshotLine,
    LoginAudit,
    PromotionPlan,
    ReturnCase,
    TaskTicket,
)
from core.domain import snapshot as snapshot_service
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/workbench", tags=["workbench"], dependencies=[Depends(require_any("workbench:view"))]
)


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
    # 多 SKU 库下退货分散在不同 SKU 上，不能统一挂到 SKU-A 名下：
    # 按 SKU×仓归集后取最集中的两组，条数与归属都对得上。
    pending_by_sku = ctx.session.execute(
        select(ReturnCase.sku, ReturnCase.warehouse_code, func.count(ReturnCase.id))
        .where(ReturnCase.qc_status.in_(["pending", "in_progress"]))
        .group_by(ReturnCase.sku, ReturnCase.warehouse_code)
        .order_by(func.count(ReturnCase.id).desc())
    ).all()
    for sku, warehouse_code, count in pending_by_sku[:2]:
        risks.append(
            {
                "level": "yellow",
                "sku": sku,
                "warehouse_code": warehouse_code,
                "type": "return_pending",
                "message": f"{count} 单退货已回仓待质检，未质检不计可售",
                "action_hint": "查看退货分级",
            }
        )

    if over_90 and total_qty and over_90 / total_qty > 0.3:
        # 同理：库龄超 90 天的库存集中在哪个 SKU，就报哪个 SKU（此前硬编码 SKU-A 会指向没货的 SKU）
        by_sku: dict[tuple[str, str], int] = {}
        for row in rows:
            if row.age_days > 90:
                key = (row.sku, row.warehouse_code)
                by_sku[key] = by_sku.get(key, 0) + (
                    row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
                )
        sku, warehouse_code = max(by_sku.items(), key=lambda kv: kv[1])[0] if by_sku else ("SKU-A", "WH-A")
        sku_over = by_sku.get((sku, warehouse_code), 0)
        risks.append(
            {
                "level": "yellow",
                "sku": sku,
                "warehouse_code": warehouse_code,
                "type": "aging",
                "message": f"该 SKU 超 90 天 {sku_over} 件，全库占比 {over_90 / total_qty:.0%}",
                "action_hint": "查看库龄诊断",
            }
        )

    pending_approvals = ctx.session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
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


# ---------------------------------------------------------------------------
# 跨部门总览
# ---------------------------------------------------------------------------
#
# 这是「管理员看不到其他部门业务」的直接修复点。
#
# 之前只有 `workbench:view` 一个权限点，菜单里就一页「全局概览」，而那一页
# 全部是仓储口径的数字（库存金额、超 90 天、账实差异）。管理员登录后权限是全集，
# 但眼睛里看到的仍然是仓储部的报表——权限给足了，视角没给。
#
# 这里的做法是：按部门各给三个该部门自己认的指标 + 该部门的待办数，
# 前端据此渲染八张卡，点进去落到对应部门的工作台。指标口径一律从同一批表算，
# 不新造"部门 KPI 表"——那种表第二天就与业务表对不上。

def _scalar(session, stmt) -> int:
    return int(session.execute(stmt).scalar_one() or 0)


def _dept_metrics(ctx: Ctx) -> dict[str, dict]:
    session = ctx.session
    now = ctx.clock.now()
    today = ctx.clock.today()
    tool_ctx = ToolContext(session=session, clock=ctx.clock, settings=ctx.settings)
    risks = query_tools.risk_rows(tool_ctx)
    red = [item for item in risks if item["level"] == "red"]
    yellow = [item for item in risks if item["level"] == "yellow"]

    pending_approvals = _scalar(session, select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES)))
    pending_returns = _scalar(
        session, select(func.count(ReturnCase.id)).where(ReturnCase.qc_status.in_(["pending", "in_progress"]))
    )
    open_discrepancies = _scalar(
        session, select(func.count(DiscrepancyCase.id)).where(DiscrepancyCase.status.in_(["open", "reviewing"]))
    )
    return_cases_30d = _scalar(
        session, select(func.count(ReturnCase.id)).where(ReturnCase.created_at >= now - timedelta(days=30))
    )

    open_lines = list(
        session.execute(
            select(InboundOrderLine, InboundOrder)
            .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
            .where(InboundOrder.status.notin_(["received", "closed", "cancelled"]))
        ).all()
    )
    in_transit_qty = sum(max(0, line.qty_ordered - line.qty_received) for line, _ in open_lines)
    exposure = sum(
        (Decimal(str(line.unit_cost or 0)) * max(0, line.qty_ordered - line.qty_received) for line, _ in open_lines),
        Decimal("0"),
    )
    overdue_lines = [
        line for line, _ in open_lines if line.expected_arrival_date and line.expected_arrival_date < today
    ]
    # "赶不上缺口"需要 SKU × 仓 的风险行做对照，缺一条就少算一条，不估算。
    risk_index = {(item["sku"], item["warehouse_code"]): item for item in risks}
    late_vs_gap = 0
    for line, order in open_lines:
        risk = risk_index.get((line.sku, order.warehouse_code))
        if not risk or not risk.get("gap_date") or not line.expected_arrival_date:
            continue
        if line.expected_arrival_date.isoformat() > risk["gap_date"]:
            late_vs_gap += 1

    active_promo = _scalar(
        session,
        select(func.count(PromotionPlan.id)).where(PromotionPlan.status.in_(["active", "running"])),
    )
    planned_promo = _scalar(session, select(func.count(PromotionPlan.id)).where(PromotionPlan.status == "planned"))

    open_tickets = _scalar(
        session,
        select(func.count(TaskTicket.id)).where(
            TaskTicket.type == "service_case", TaskTicket.status.in_(["open", "pending"])
        ),
    )
    breached_tickets = _scalar(
        session,
        select(func.count(TaskTicket.id)).where(
            TaskTicket.type == "service_case",
            TaskTicket.status.in_(["open", "pending"]),
            TaskTicket.due_at < now,
        ),
    )

    version = snapshot_service.current_version(session)
    rows = (
        list(
            session.execute(
                select(InventorySnapshotLine)
                .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
                .where(InventorySnapshot.snapshot_version == version)
            ).scalars().all()
        )
        if version
        else []
    )
    stock_value = sum((Decimal(str(row.amount or 0)) for row in rows), Decimal("0"))
    over_90_skus = len({row.sku for row in rows if row.age_days > 90 and row.available_qty > 0})
    holding_cost_30d = sum(
        (
            Decimal(str(row.amount or 0)) * Decimal("0.28") * Decimal(max(1, min(row.age_days, 30))) / Decimal(365)
            for row in rows
        ),
        Decimal("0"),
    )

    pending_amount = sum(
        (
            Decimal(str(row.amount or 0))
            for row in session.execute(select(Approval).where(Approval.status.in_(OPEN_APPROVAL_STATUSES), Approval.amount.is_not(None)))
            .scalars()
            .all()
        ),
        Decimal("0"),
    )

    active_users = _scalar(session, select(func.count(AppUser.id)).where(AppUser.status == "active"))
    failed_logins = _scalar(
        session, select(func.count(LoginAudit.id)).where(LoginAudit.at >= now - timedelta(hours=24), LoginAudit.success.is_(False))
    )
    recent_logs = _scalar(session, select(func.count(ActionLog.id)).where(ActionLog.created_at >= now - timedelta(days=1)))

    def m(key: str, label: str, value, unit: str = "", tone: str = "normal") -> dict:
        return {"key": key, "label": label, "value": value, "unit": unit, "tone": tone}

    return {
        "WH": {
            "metrics": [
                m("pending_returns", "回仓待质检", pending_returns, "单", "warn" if pending_returns else "normal"),
                m("open_discrepancies", "未结差异", open_discrepancies, "单", "warn" if open_discrepancies else "normal"),
                m("red_risks", "断货风险", len(red), "项", "danger" if red else "normal"),
            ],
            "todo": pending_returns + open_discrepancies + len(red),
            "target": "p2",
        },
        "PUR": {
            "metrics": [
                m("need_order", "需下单 SKU", len([item for item in risks if item["level"] != "green"]), "个"),
                m("exposure", "在途敞口", float(exposure), "USD"),
                m("overdue_lines", "延误在途", len(overdue_lines), "批", "warn" if overdue_lines else "normal"),
            ],
            "todo": len([item for item in risks if item["level"] != "green"]) + len(overdue_lines),
            "target": "p12",
        },
        "OPS": {
            "metrics": [
                m("active_promo", "进行中促销", active_promo, "个"),
                m("planned_promo", "待启动方案", planned_promo, "个"),
                m("over_90_skus", "超 90 天 SKU", over_90_skus, "个", "warn" if over_90_skus else "normal"),
            ],
            "todo": planned_promo + over_90_skus,
            "target": "p13",
        },
        "CS": {
            "metrics": [
                m("open_tickets", "待处理工单", open_tickets, "单", "warn" if open_tickets else "normal"),
                m("breached", "SLA 逾期", breached_tickets, "单", "danger" if breached_tickets else "normal"),
                m("returns_30d", "近 30 天退货", return_cases_30d, "单"),
            ],
            "todo": open_tickets + breached_tickets,
            "target": "p14",
        },
        "FIN": {
            "metrics": [
                m("stock_value", "库存占用", float(stock_value), "USD"),
                m("holding_cost", "30 天持有成本", float(holding_cost_30d), "USD"),
                m("pending_amount", "待批金额", float(pending_amount), "USD", "warn" if pending_amount else "normal"),
            ],
            "todo": _scalar(
                session, select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES), Approval.amount.is_not(None))
            ),
            "target": "p15",
        },
        "LOG": {
            "metrics": [
                m("in_transit", "在途数量", in_transit_qty, "件"),
                m("open_lines", "在途批次", len(open_lines), "批"),
                m("late_vs_gap", "赶不上缺口", late_vs_gap, "批", "danger" if late_vs_gap else "normal"),
            ],
            "todo": len(overdue_lines) + late_vs_gap,
            "target": "p16",
        },
        "EXEC": {
            "metrics": [
                m("pending_approvals", "待我审批", pending_approvals, "单", "warn" if pending_approvals else "normal"),
                m("risks", "红黄灯风险", len(red) + len(yellow), "项", "danger" if red else "normal"),
                m("stock_value", "库存占用", float(stock_value), "USD"),
            ],
            "todo": pending_approvals + len(red) + len(yellow),
            "target": "p6",
        },
        "SYS": {
            "metrics": [
                m("active_users", "在用账号", active_users, "个"),
                m("failed_logins", "24h 登录失败", failed_logins, "次", "danger" if failed_logins else "normal"),
                m("recent_logs", "24h 业务留痕", recent_logs, "条"),
            ],
            "todo": failed_logins,
            "target": "p9",
        },
    }


@router.get("/departments")
def departments(ctx: Ctx) -> dict:
    """全公司总览：八个部门各三个指标 + 待办数。需要 `workbench:cross`。"""
    ctx.require("read")
    ctx.require_perm("workbench:cross")
    metrics = _dept_metrics(ctx)
    items = []
    for dept in rbac.DEPARTMENTS:
        code = dept["code"]
        data = metrics.get(code, {"metrics": [], "todo": 0, "target": "home"})
        roles = [role["name"] for role in rbac.ROLES if role["dept"] == code]
        items.append(
            {
                "code": code,
                "name": dept["name"],
                "short_name": dept["short_name"],
                "color": dept["color"],
                "description": dept["description"],
                "roles": roles,
                "metrics": data["metrics"],
                "todo": data["todo"],
                "target": data["target"],
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "totals": {
                "dept_count": len(items),
                "todo": sum(item["todo"] for item in items),
                "cross_visible": True,
            },
        },
    )
