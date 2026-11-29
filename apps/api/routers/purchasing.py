"""采购部：净需求 → 采购单草稿 → 提交审批 → 在途跟踪。

这个模块回答采购专员每天的两个问题：
「我该补什么、补多少」和「我已经下的单到哪一步了」。

**为什么建议是算出来的而不是存的**：净需求随销售速度、在途、可用库存每天变，
存下来第二天就是错的。所以 `/suggestions` 每次现算，只有"下单"这个动作才落库
（`inbound_order` + `inbound_order_line`）——这也是采购单和入库单在真实系统里
本来就是同一张单的原因：采购下的就是"要入库的货"。

**MOQ 与交期冲突不阻断下单**：低于 MOQ 或交期晚于缺口日时，接口返回 422 并带上
冲突清单；带 `force=true` 可以照下，但冲突会写进采购单的备注与审计。拒绝一切
非常规采购会让采购员去线下 Excel 里绕开系统，那才是最坏的结果。
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.quote import BASIS_RULE, resolve_price
from apps.api.quote import collect as collect_quotes
from apps.api.routers.finance_ops import _fx_latest, _money_block, d
from core.db.models import (
    ActionLog,
    Approval,
    ApprovalStep,
    Batch,
    FinPaymentRequest,
    InboundOrder,
    InboundOrderLine,
    InboundQcCheck,
    ProductMapping,
    PurchasePlan,
    Supplier,
    SupplierQuote,
    Warehouse,
)
from core.db.sequence import next_code
from core.domain import snapshot as snapshot_service
from core.errors import invalid_argument, not_found, rule_violation, state_conflict
from core.gate import approval as approval_gate
from core.gate import idempotency as idem
from core.ids import ulid
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/purchasing", tags=["purchasing"], dependencies=[Depends(require_any("purchase:read"))]
)

# 目标覆盖天数。45 天是"海运 35 天 + 到仓后铺货 10 天"的经验值，
# 与 A1 库存风险 Agent 的口径一致，避免两个页面给出互相矛盾的结论。
TARGET_COVERAGE_DAYS = 45
APPROVAL_TTL_HOURS = 24


class DraftRequest(BaseModel):
    sku: str
    warehouse_code: str
    qty: int = Field(gt=0, description="下单数量")
    expected_arrival_date: date | None = None
    note: str = ""
    # 冲突项存在时是否强制下单。默认 False：先让人看见冲突，再决定要不要硬来。
    force: bool = False
    idempotency_key: str | None = None
    # 指定用哪一张供应商报价计价。不给就沿用旧的批次成本口径；
    # 给了但不合法（过期 / 起订量不够 / 非本 SKU）时**不用它**，也不报错——
    # 采购单金额宁可退回保守口径，也不能挂一个供应商并不承认的价格。
    quote_no: str | None = None
    # 手工建单：不从「采购建议」那一行点进来的单，净需求可能本来就是 0
    # （主动备货、给新品打首批、给活动备货）。这类单子必须能被区分出来——
    # 否则月底复盘"为什么订了 500 件却只卖 80 件"时，系统无法说明它不是系统建议的。
    manual: bool = False


def _unit_cost(session, sku: str, today: date | None = None) -> tuple[Decimal, str]:
    """计价口径：历史批次成本优先，没有批次则回落到有效期内的报价。

    为什么批次优先：批次成本是已经付过的钱，是"真实发生"的；报价只是承诺。
    但新 SKU 一定没有批次，若此时返回 0，就会造出一张金额为 0 的采购单——
    比报错更糟，因为它看起来是成功的。所以第二档必须是有效报价。
    """
    row = session.execute(
        select(Batch.unit_cost, Batch.currency)
        .where(Batch.sku == sku)
        .order_by(Batch.first_received_at.desc(), Batch.id.desc())
        .limit(1)
    ).first()
    if row is not None and Decimal(str(row[0] or 0)) > 0:
        return Decimal(str(row[0] or 0)), row[1] or "USD"
    day = today or date.today()
    quote = session.execute(
        select(SupplierQuote)
        .where(
            SupplierQuote.sku == sku,
            SupplierQuote.valid_from <= day,
            (SupplierQuote.valid_to.is_(None)) | (SupplierQuote.valid_to >= day),
        )
        .order_by(SupplierQuote.unit_price)
        .limit(1)
    ).scalar_one_or_none()
    if quote is not None:
        return Decimal(str(quote.unit_price)), quote.currency
    return Decimal("0"), "USD"


def _last_supplier(session, sku: str) -> Supplier | None:
    """下单默认供应商：先看报价，再看最近入库批次，最后才是兜底。

    顺序很重要。新品建档后还没有历史批次，如果按批次反查就会一路兜底成
    "第一个供应商"——报价写着向 A 家买，单子却下给 B 家；老品则可能沿着
    一条早已换掉的供应商继续买。
    """
    quote = session.execute(
        select(SupplierQuote)
        .where(SupplierQuote.sku == sku)
        .order_by(SupplierQuote.valid_from.desc(), SupplierQuote.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if quote is not None:
        supplier = session.get(Supplier, quote.supplier_id)
        if supplier is not None:
            return supplier
    row = session.execute(
        select(Batch.supplier_id)
        .where(Batch.sku == sku, Batch.supplier_id.is_not(None))
        .order_by(Batch.first_received_at.desc(), Batch.id.desc())
        .limit(1)
    ).first()
    if row and row[0]:
        supplier = session.get(Supplier, row[0])
        if supplier is not None:
            return supplier
    return session.execute(select(Supplier).order_by(Supplier.code).limit(1)).scalar_one_or_none()


def _audit(ctx: Ctx, *, decision: str, biz_no: str, payload: dict) -> None:
    """业务动作审计。

    采购下单不经过 Agent，也就没有 `action_request`；但它同样必须留痕，
    否则"这张单谁下的、依据是什么"只能靠人记。写 `action_log` 而不是另建表，
    是为了让审计页只有一个数据源。具体落库在 `apps.api.audit`。
    """
    audit.record(ctx, decision, {"biz_no": biz_no, "payload": payload})


@router.get("/suggestions")
def suggestions(ctx: Ctx, only_risk: bool = Query(False, description="只看红黄灯")) -> dict:
    """采购建议：净需求 + MOQ 取整 + 交期可行性。"""
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    rows = query_tools.risk_rows(tool_ctx)
    today = ctx.clock.today()
    items = []
    for row in rows:
        if only_risk and row["level"] == "green":
            continue
        leadtime, _ = query_tools.get_supplier_leadtime(tool_ctx, row["sku"])
        supplier = _last_supplier(ctx.session, row["sku"])
        unit_cost, currency = _unit_cost(ctx.session, row["sku"])
        daily = float(row["daily_qty"] or 0)
        target_qty = int(math.ceil(daily * TARGET_COVERAGE_DAYS))
        # 净需求扣掉在途：在途的货已经买了，再买一遍就是重复采购。
        net_need = max(0, target_qty - int(row["available_qty"]) - int(row["in_transit_qty"]))
        moq = int(leadtime.get("moq") or 0)
        order_qty = int(math.ceil(net_need / moq) * moq) if moq and net_need else net_need
        mean_days = leadtime.get("mean_days")
        eta = today + timedelta(days=int(round(mean_days))) if mean_days else None
        conflicts: list[str] = []
        if net_need and not mean_days:
            conflicts.append("供应商交期缺失，无法推算到货日")
        if row["gap_date"] and eta and eta.isoformat() > row["gap_date"]:
            conflicts.append(f"按均值交期 {mean_days:.0f} 天推算，到货晚于缺口日 {row['gap_date']}")
        if moq and net_need and net_need < moq:
            conflicts.append(f"净需求 {net_need} 件低于 MOQ {moq} 件，按 MOQ 下单会产生 {order_qty - net_need} 件冗余")
        items.append(
            {
                "sku": row["sku"],
                "warehouse_code": row["warehouse_code"],
                "level": row["level"],
                "available_qty": row["available_qty"],
                "in_transit_qty": row["in_transit_qty"],
                "daily_qty": row["daily_qty"],
                "coverage_days": row["coverage_days"],
                "gap_date": row["gap_date"],
                "gap_qty": row["gap_qty"],
                "target_days": TARGET_COVERAGE_DAYS,
                "target_qty": target_qty,
                "net_need": net_need,
                "moq": moq,
                "order_qty": order_qty,
                "supplier": {
                    "code": supplier.code if supplier else None,
                    "name": supplier.name if supplier else None,
                    "leadtime_days": mean_days,
                    "p90_days": leadtime.get("p90_days"),
                    "on_time_rate": leadtime.get("on_time_rate"),
                },
                "expected_arrival": eta.isoformat() if eta else None,
                "unit_cost": f"{unit_cost:.4f}",
                "amount": {"amount": f"{unit_cost * order_qty:.4f}", "currency": currency},
                "feasible": not conflicts,
                "conflicts": conflicts,
                # 比价只在"真的要买"时给：净需求为 0 的行列出候选没有任何意义，
                # 反而会让人以为系统建议在这个 SKU 上换供应商。
                "quotes": collect_quotes(ctx.session, row["sku"], today, order_qty) if net_need else None,
            }
        )
    total_amount = sum(Decimal(item["amount"]["amount"]) for item in items if item["net_need"])
    return respond(
        ctx,
        {
            "items": items,
            "target_coverage_days": TARGET_COVERAGE_DAYS,
            "as_of": today.isoformat(),
            # 比价口径整体回给前端：页面上的"最低价"必须能被追到规则，不能只报一个数字
            "quote_basis_rule": BASIS_RULE,
            "summary": {
                "sku_count": len(items),
                "need_order": len([item for item in items if item["net_need"] > 0]),
                "conflict_count": len([item for item in items if item["conflicts"]]),
                "comparable_count": len([item for item in items if (item["quotes"] or {}).get("comparable")]),
                "expired_quote_count": sum(len((item["quotes"] or {}).get("expired", [])) for item in items),
                "amount": {"amount": f"{total_amount:.4f}", "currency": "USD"},
            },
        },
    )


@router.get("/orders")
def orders(
    ctx: Ctx,
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict:
    ctx.require("read")
    stmt = select(InboundOrder)
    if status:
        stmt = stmt.where(InboundOrder.status == status)
    total = ctx.session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        ctx.session.execute(stmt.order_by(InboundOrder.created_at.desc(), InboundOrder.id.desc()).limit(limit).offset(offset))
        .scalars()
        .all()
    )
    today = ctx.clock.today()
    # 采购员最关心的不是"我的单存在"，而是"卡在谁那里"。列表一次把审批进度带回来，
    # 省得为每张单再点一次详情——14 行表格背后的 14 次串行请求很慢，也很容易出错。
    approval_by_biz: dict[str, Approval] = {}
    approval_ids = [order.id for order in rows]
    step_counts: dict[str, int] = {}
    current_labels: dict[str, str] = {}
    if approval_ids:
        for appr in (
            ctx.session.execute(
                select(Approval).where(Approval.biz_id.in_(approval_ids)).order_by(Approval.requested_at, Approval.id)
            )
            .scalars()
            .all()
        ):
            approval_by_biz[appr.biz_id] = appr
        for step in approval_gate.steps_of_many(ctx.session, [a.id for a in approval_by_biz.values()]):
            step_counts[step.approval_id] = step_counts.get(step.approval_id, 0) + 1
            if step.status == "pending" and step.approval_id not in current_labels:
                current_labels[step.approval_id] = f"{step.level}|{step.label}"
    items = []
    for order in rows:
        lines = ctx.session.execute(
            select(InboundOrderLine).where(InboundOrderLine.inbound_order_id == order.id)
        ).scalars().all()
        supplier = ctx.session.get(Supplier, order.supplier_id)
        amount = sum((Decimal(str(line.unit_cost or 0)) * line.qty_ordered for line in lines), Decimal("0"))
        eta = min((line.expected_arrival_date for line in lines if line.expected_arrival_date), default=None)
        delay_days = max(0, (today - eta).days) if eta and order.status not in ("received", "closed") and eta < today else 0
        approval = approval_by_biz.get(order.id)
        marker = current_labels.get(approval.id) if approval else None
        items.append(
            {
                "po_no": order.po_no,
                "order_id": order.id,
                "status": order.status,
                "warehouse_code": order.warehouse_code,
                "supplier": {"code": supplier.code if supplier else None, "name": supplier.name if supplier else None},
                "currency": order.currency,
                "line_count": len(lines),
                "qty_ordered": sum(line.qty_ordered for line in lines),
                "qty_shipped": sum(line.qty_shipped for line in lines),
                "qty_received": sum(line.qty_received for line in lines),
                "qty_open": sum(line.qty_ordered for line in lines) - sum(line.qty_received for line in lines),
                "amount": f"{amount:.4f}",
                "eta": eta.isoformat() if eta else None,
                "delay_days": delay_days,
                "modes": sorted({line.mode for line in lines}),
                "created_at": order.created_at.isoformat(),
                "approval": (
                    {
                        "approval_no": approval.approval_no,
                        "status": approval.status,
                        "level_total": step_counts.get(approval.id, 0),
                        "current_level": int(marker.split("|")[0]) if marker else None,
                        "current_label": marker.split("|")[1] if marker else None,
                        "expires_at": approval.expires_at.isoformat(),
                    }
                    if approval
                    else None
                ),
                "approval_no": approval.approval_no if approval else None,
                "lines": [
                    {
                        "line_id": line.id,
                        "sku": line.sku,
                        "qty_ordered": line.qty_ordered,
                        "qty_shipped": line.qty_shipped,
                        "qty_received": line.qty_received,
                        "qty_open": line.qty_open,
                        "unit_cost": f"{Decimal(str(line.unit_cost or 0)):.4f}",
                        "expected_arrival_date": line.expected_arrival_date.isoformat()
                        if line.expected_arrival_date
                        else None,
                        "mode": line.mode,
                        "status": line.status,
                    }
                    for line in lines
                ],
            }
        )
    return respond(ctx, {"items": items, "total": total, "limit": limit, "offset": offset})


@router.get("/suppliers")
def suppliers(ctx: Ctx) -> dict:
    """供应商绩效：交期、准时率与在途敞口。"""
    ctx.require("read")
    rows = ctx.session.execute(select(Supplier).order_by(Supplier.code)).scalars().all()
    items = []
    for supplier in rows:
        open_qty = ctx.session.execute(
            select(func.coalesce(func.sum(InboundOrderLine.qty_ordered - InboundOrderLine.qty_received), 0))
            .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
            .where(InboundOrder.supplier_id == supplier.id)
            .where(InboundOrder.status.notin_(["received", "closed", "cancelled"]))
        ).scalar_one()
        po_count = ctx.session.execute(
            select(func.count(InboundOrder.id)).where(InboundOrder.supplier_id == supplier.id)
        ).scalar_one()
        items.append(
            {
                "code": supplier.code,
                "name": supplier.name,
                "country": supplier.country,
                "currency": supplier.currency,
                "leadtime_mean": float(supplier.leadtime_days_mean or 0),
                "leadtime_p90": float(supplier.leadtime_days_p90 or 0),
                "on_time_rate": float(supplier.on_time_rate or 0),
                "moq": int(supplier.moq or 0),
                "po_count": int(po_count),
                "open_qty": int(open_qty),
                # 交期稳定性用 p90/mean 表示：比值越接近 1 越稳，超过 1.3 说明波动大，
                # 单看平均值会把"平均 35 天、最慢 60 天"的供应商当成好供应商。
                "stability": round(float(supplier.leadtime_days_p90 or 0) / float(supplier.leadtime_days_mean or 1), 2),
            }
        )
    return respond(ctx, {"items": items})


@router.post("/orders")
def create_order(ctx: Ctx, payload: DraftRequest, idempotency_key: str | None = Header(None)) -> dict:
    """把净需求落成采购单草稿。不提交审批，草稿可改可删。"""
    ctx.require("draft")
    ctx.require_perm("purchase:draft")

    key = idempotency_key or payload.idempotency_key or f"po:{payload.sku}:{payload.warehouse_code}:{payload.qty}"
    body = payload.model_dump(mode="json")
    record, existed = idem.reserve(ctx.session, key, "purchase_draft", body, now=ctx.clock.now())
    if existed:
        if record.request_hash != idem.request_hash(body):
            raise invalid_argument("幂等键已用于另一份采购内容，修改后请换一个键", idempotency_key=key)
        if record.response:
            return respond(ctx, record.response, extra={"idempotent_replay": True})

    # 只允许为档案里的 SKU 下单。采购一个系统里不存在的品，意味着单价、MOQ、
    # 交期全都无从查起（下面会退化成 0 元、首个供应商），这种单子进了在途，
    # 到货时没人能把它和任何一张选品决策对上。
    built = ctx.session.execute(select(ProductMapping.id).where(ProductMapping.sku == payload.sku)).first()
    if built is None:
        raise invalid_argument(
            "该 SKU 还没有商品档案，无法下单：请先在「选品与建档」里建档（建档会同时录入首笔报价）",
            sku=payload.sku,
        )

    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    leadtime, _ = query_tools.get_supplier_leadtime(tool_ctx, payload.sku)
    supplier = _last_supplier(ctx.session, payload.sku)
    if supplier is None:
        raise invalid_argument("该 SKU 没有可用的供应商，无法下单", sku=payload.sku)

    moq = int(leadtime.get("moq") or 0)
    conflicts: list[str] = []
    if moq and payload.qty < moq:
        conflicts.append(f"下单数量 {payload.qty} 低于 MOQ {moq}")
    if not payload.force and conflicts:
        raise rule_violation(
            "；".join(conflicts) + "。确认要下这笔单请带 force=true",
            rule="MOQ",
            conflicts=conflicts,
            moq=moq,
        )

    mean_days = int(round(float(leadtime.get("mean_days") or 0)))
    eta = payload.expected_arrival_date or (ctx.clock.today() + timedelta(days=mean_days or 30))
    unit_cost, currency = _unit_cost(ctx.session, payload.sku, ctx.clock.today())
    if unit_cost <= 0:
        raise invalid_argument(
            "该 SKU 没有可用单价（既无有效报价、也无历史批次成本），先补一张供应商报价再下单",
            sku=payload.sku,
        )
    # 指定了报价就用报价价；报价不合法返回 None → 退回批次成本口径。
    # 供应商随之变更：用谁的价就得向谁买，沿用"最近一次入库的供应商"会出现
    # "按 A 家的价、向 B 家下单"，这在结算时是没法解释的。
    quote = resolve_price(
        ctx.session, payload.sku, payload.qty, payload.quote_no, ctx.clock.today()
    )
    cost_source = "batch_cost"
    if quote is not None:
        quoted_supplier = ctx.session.get(Supplier, quote.supplier_id)
        if quoted_supplier is not None:
            supplier = quoted_supplier
            unit_cost = Decimal(str(quote.unit_price))
            currency = quote.currency
            leadtime_days = quote.leadtime_days if quote.leadtime_days is not None else None
            if leadtime_days is not None and not payload.expected_arrival_date:
                # 报价单承诺的交期优先于历史均值：这张单就是按这个承诺下的
                eta = ctx.clock.today() + timedelta(days=int(round(float(leadtime_days))))
            cost_source = f"quote:{quote.quote_no}"
    po_no = next_code(ctx.session, "purchase_order", prefix="PO", width=6, middle=ctx.clock.today().strftime("%Y%m"))

    order = InboundOrder(
        id=ulid(),
        po_no=po_no,
        supplier_id=supplier.id,
        warehouse_code=payload.warehouse_code,
        status="draft",
        currency=currency,
        created_at=ctx.clock.now(),
        updated_at=ctx.clock.now(),
    )
    ctx.session.add(order)
    ctx.session.flush()
    ctx.session.add(
        InboundOrderLine(
            id=ulid(),
            inbound_order_id=order.id,
            sku=payload.sku,
            qty_ordered=payload.qty,
            qty_shipped=0,
            qty_received=0,
            unit_cost=unit_cost,
            expected_arrival_date=eta,
            expected_sellable_date=eta + timedelta(days=3),
            mode="sea",
            status="open",
            created_at=ctx.clock.now(),
            updated_at=ctx.clock.now(),
        )
    )
    _audit(
        ctx,
        decision="purchase_drafted",
        biz_no=po_no,
        payload={
            "sku": payload.sku,
            "warehouse_code": payload.warehouse_code,
            "qty": payload.qty,
            "supplier": supplier.code,
            "moq": moq,
            "conflicts": conflicts,
            "forced": bool(conflicts and payload.force),
            "note": payload.note,
            # 计价来源必须留痕：事后问"这个单价哪来的"，答案是报价单号还是历史批次成本，
            # 决定了这笔金额能不能被供应商承认。
            "cost_source": cost_source,
            "quote_no": quote.quote_no if quote else None,
            # 手工建单与建议建单要能分开统计：净需求为 0 还下的单，是"主动备货"，
            # 不是系统算错了。没有这个标记，这批单在复盘时会被当成建议失准的证据。
            "manual": payload.manual,
        },
    )
    response = {
        "po_no": po_no,
        "order_id": order.id,
        "status": order.status,
        "sku": payload.sku,
        "qty": payload.qty,
        "unit_cost": f"{unit_cost:.4f}",
        "amount": {"amount": f"{unit_cost * payload.qty:.4f}", "currency": currency},
        "supplier": {"code": supplier.code, "name": supplier.name},
        "expected_arrival": eta.isoformat(),
        # 贵的时候要说清是按谁的报价算的；报价失效退回旧口径时也要让用户看见，
        # 否则"我指定了那张便宜报价但金额没变"会变成说不清的锅。
        "cost_source": cost_source,
        "quote_no": quote.quote_no if quote else None,
        "quote_applied": quote is not None,
        "manual": payload.manual,
        "conflicts": conflicts,
        "next": "调用 POST /purchasing/orders/{po_no}/submit 提交审批",
    }
    idem.complete(ctx.session, key, response)
    return respond(ctx, response)


@router.post("/orders/{po_no}/submit")
def submit(ctx: Ctx, po_no: str) -> dict:
    """提交审批：生成审批单，采购单进入 pending_approval。

    采购员能提交但不能批（`purchase:submit` 与 `approval:decide` 是两个权限点），
    这是职责分离的第一道：自己发起自己批，审批就退化成一次点击。
    """
    ctx.require("draft")
    ctx.require_perm("purchase:submit")
    order = ctx.session.execute(select(InboundOrder).where(InboundOrder.po_no == po_no)).scalar_one_or_none()
    if order is None:
        raise not_found("采购单", po_no)
    if order.status != "draft":
        raise state_conflict(f"采购单当前状态为 {order.status}，只有 draft 可以提交", status=order.status)

    lines = ctx.session.execute(
        select(InboundOrderLine).where(InboundOrderLine.inbound_order_id == order.id)
    ).scalars().all()
    amount = sum((Decimal(str(line.unit_cost or 0)) * line.qty_ordered for line in lines), Decimal("0"))
    version = snapshot_service.current_version(ctx.session) or "unknown"
    approval_no = next_code(
        ctx.session, "approval", prefix="APR", width=4, middle=ctx.clock.today().strftime("%Y%m%d")
    )
    # 序列在重置后从 1 重新开始，而审批表里可能已经有同格式的历史单号
    # （演示基线由 demo_ops 走真实链路补单，消耗的是另一条序列）。
    # 撞号时继续往后取，而不是让接口 500——单号唯一是数据库约束的责任，
    # 但"取一个不撞的号"是这一层的责任。
    for _ in range(200):
        if ctx.session.execute(select(Approval.id).where(Approval.approval_no == approval_no)).first() is None:
            break
        approval_no = next_code(
            ctx.session, "approval", prefix="APR", width=4, middle=ctx.clock.today().strftime("%Y%m%d")
        )
    else:
        raise invalid_argument("审批单号分配失败，请稍后重试")
    approval = Approval(
        id=ulid(),
        approval_no=approval_no,
        biz_type="purchase_request",
        biz_id=order.id,
        status="pending",
        requested_by=ctx.actor,
        requested_at=ctx.clock.now(),
        amount=amount,
        currency=order.currency,
        expires_at=ctx.clock.now() + timedelta(hours=APPROVAL_TTL_HOURS),
        snapshot_version=version,
        created_at=ctx.clock.now(),
    )
    ctx.session.add(approval)
    order.status = "pending_approval"
    order.updated_at = ctx.clock.now()
    ctx.session.flush()
    # 按金额展开审批级次。0 元以下的单不会有（金额为 0 时 1 级仍生效），
    # 所以至少有一级——"提交成功但没人需要批"是不该存在的状态。
    steps = approval_gate.expand_steps(ctx.session, approval, amount, now=ctx.clock.now())
    current = approval_gate.current_step(steps)
    _audit(
        ctx,
        decision="purchase_submitted",
        biz_no=po_no,
        payload={
            "approval_no": approval_no,
            "amount": f"{amount:.4f}",
            "levels": len(steps),
            "current_level": current.level if current else None,
            "current_role": current.role if current else None,
        },
    )
    return respond(
        ctx,
        {
            "po_no": po_no,
            "status": order.status,
            "approval_no": approval_no,
            "approval_id": approval.id,
            "amount": {"amount": f"{amount:.4f}", "currency": order.currency},
            "expires_at": approval.expires_at.isoformat(),
            "steps": [
                {
                    "level": step.level,
                    "role": step.role,
                    "label": step.label,
                    "status": step.status,
                }
                for step in steps
            ],
            "current_level": current.level if current else None,
            "next": (
                f"等待第 {current.level} 级（{current.label}）审批"
                if current
                else "无需审批"
            ),
        },
    )


# ===========================================================================
# 订单信息（对齐领星类 ERP 的「订单列表」）：
#   /order-lines  行级扁平明细——什么商品、多少数量、啥时候计划的、目前状态、
#                 发货方（供应商）、发到哪（目的仓）、各阶段费用、经手人
#   /arrivals     到货预定——未到货按预定到仓日排期，含延误与"赶不赶得上缺口"
#   /plans        采购计划——下单之前的计划单，转采购单或取消
# ===========================================================================

PO_STATUS_LABELS = {
    "draft": "草稿",
    "pending_approval": "待审批",
    "open": "待到货",
    "in_transit": "在途",
    "received": "已到仓",
    "closed": "已关闭",
    "cancelled": "已取消",
}
LINE_STATUS_LABELS = {
    "open": "未发货",
    "in_transit": "在途",
    "received": "已到仓",
    "closed": "已关闭",
    "cancelled": "已取消",
}
PLAN_STATUS_LABELS = {
    "planned": "计划中",
    "converted": "已转采购单",
    "cancelled": "已取消",
}


def _product_titles(session) -> dict[str, str]:
    """SKU → 展示品名。表里存的是「品名（演示标注）」，与 chain 同一清洗规则。"""
    out: dict[str, str] = {}
    for row in session.execute(select(ProductMapping)).scalars():
        text = (row.title_cn or "").split("（")[0].strip()
        out[row.sku] = text or row.sku
    return out


def _warehouse_names(session) -> dict[str, str]:
    return {row.code: row.name for row in session.execute(select(Warehouse)).scalars()}


def _handlers_by_po(session, orders: list[InboundOrder]) -> dict[str, dict]:
    """每张采购单的经手人：下单人 / 审批人 / 收货经手。

    三个来源，缺一不可：
    - 下单人：审批单的 requested_by；基线里没走审批的草稿单回落到审计日志
      `purchase_drafted` 的 decision_by。
    - 审批人：审批级次里 status=approved 的 decided_by（按级次排序）。
    - 收货经手：入库卡点检查的 checked_by——货是谁验进来的，必须能答上来。
    """
    out: dict[str, dict] = {}
    order_ids = [order.id for order in orders]
    po_nos = [order.po_no for order in orders]
    if not order_ids:
        return out
    approvals = (
        session.execute(
            select(Approval).where(Approval.biz_id.in_(order_ids), Approval.biz_type == "purchase_request")
        )
        .scalars()
        .all()
    )
    appr_by_biz = {appr.biz_id: appr for appr in approvals}
    steps_by_appr: dict[str, list[str]] = {}
    if approvals:
        for step in (
            session.execute(
                select(ApprovalStep)
                .where(ApprovalStep.approval_id.in_([a.id for a in approvals]))
                .order_by(ApprovalStep.level)
            )
            .scalars()
            .all()
        ):
            if step.status == "approved" and step.decided_by:
                steps_by_appr.setdefault(step.approval_id, []).append(f"{step.label}·{step.decided_by}")
    drafted_by: dict[str, str] = {}
    for log in (
        session.execute(
            select(ActionLog).where(ActionLog.decision == "purchase_drafted", ActionLog.decision_by.is_not(None))
        )
        .scalars()
        .all()
    ):
        biz_no = (log.evidence or {}).get("biz_no")
        if biz_no in po_nos:
            drafted_by[biz_no] = log.decision_by
    received_by: dict[str, set[str]] = {}
    line_ids = (
        session.execute(select(InboundOrderLine.id, InboundOrderLine.inbound_order_id))
        .all()
    )
    line_ids = [row for row in line_ids if row[1] in set(order_ids)]
    if line_ids:
        for check in (
            session.execute(select(InboundQcCheck).where(InboundQcCheck.line_id.in_([row[0] for row in line_ids])))
            .scalars()
            .all()
        ):
            received_by.setdefault(check.inbound_order_id, set()).add(check.checked_by)
    for order in orders:
        approval = appr_by_biz.get(order.id)
        out[order.po_no] = {
            "ordered_by": (approval.requested_by if approval else None) or drafted_by.get(order.po_no),
            "approved_by": steps_by_appr.get(approval.id, []) if approval else [],
            "received_by": sorted(received_by.get(order.id, set())),
        }
    return out


def _fees_by_po(session, po_nos: list[str]) -> dict[str, dict]:
    """每张采购单的各阶段费用：货款 / 实际请款 / 头程运费 / 关税及其他。

    货款按**下单口径**（单价 × 订购量）计算——它回答"这单买了多少钱的货"；
    「实际请款」来自挂在该 PO 上的请款单（category=purchase），回答"财务实际
    要付多少"。两者允许不一致，这个差额本身就是财务要核的事——所以必须
    分列，不能把请款金额偷偷塞进货款里冒充一致。
    运费与杂费来自 category=logistics 与其余类目的请款单，按最新汇率折美元
    统一口径，折算日期随响应带回。
    """
    out: dict[str, dict] = {}
    if not po_nos:
        return out
    fx = _fx_latest(session)
    requests: dict[str, list[FinPaymentRequest]] = {}
    for row in (
        session.execute(
            select(FinPaymentRequest).where(
                FinPaymentRequest.linked_no.in_(po_nos),
                FinPaymentRequest.status.notin_(["rejected", "withdrawn"]),
            )
        )
        .scalars()
        .all()
    ):
        requests.setdefault(row.linked_no, []).append(row)
    for po_no in po_nos:
        rows = requests.get(po_no, [])
        requested_pairs = [(d(r.amount), r.currency or "USD") for r in rows if r.category == "purchase"]
        freight_pairs = [(d(r.amount), r.currency or "USD") for r in rows if r.category == "logistics"]
        other_pairs = [
            (d(r.amount), r.currency or "USD") for r in rows if r.category not in ("purchase", "logistics")
        ]
        out[po_no] = {
            "requested": _money_block(requested_pairs, fx),
            "freight": _money_block(freight_pairs, fx),
            "other": _money_block(other_pairs, fx),
            "paid_any": any(r.status == "paid" for r in rows),
        }
    return out


@router.get("/order-lines")
def order_lines(
    ctx: Ctx,
    po_no: str | None = None,
    sku: str | None = None,
    status: str | None = Query(None, description="按单状态过滤"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict:
    """订单明细：一行 = 一张采购单的一个 SKU。整条链的「货」从这里一张表读完。"""
    ctx.require("read")
    stmt = (
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .order_by(InboundOrder.created_at.desc(), InboundOrderLine.sku, InboundOrderLine.id)
    )
    if po_no:
        stmt = stmt.where(InboundOrder.po_no == po_no)
    if sku:
        stmt = stmt.where(InboundOrderLine.sku == sku)
    if status:
        stmt = stmt.where(InboundOrder.status == status)
    total = ctx.session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    pairs = ctx.session.execute(stmt.limit(limit).offset(offset)).all()
    orders = [order for _, order in pairs]
    suppliers = {s.id: s for s in ctx.session.execute(select(Supplier)).scalars()}
    titles = _product_titles(ctx.session)
    warehouses = _warehouse_names(ctx.session)
    handlers = _handlers_by_po(ctx.session, list({order.id: order for order in orders}.values()))
    fees = _fees_by_po(ctx.session, list({order.po_no for order in orders}))
    today = ctx.clock.today()
    items = []
    for line, order in pairs:
        supplier = suppliers.get(order.supplier_id)
        goods = d(line.unit_cost) * line.qty_ordered
        po_fees = fees.get(order.po_no, {})
        eta = line.expected_arrival_date
        items.append(
            {
                "po_no": order.po_no,
                "line_id": line.id,
                "sku": line.sku,
                "product_title": titles.get(line.sku, line.sku),
                "qty_ordered": line.qty_ordered,
                "qty_shipped": line.qty_shipped,
                "qty_received": line.qty_received,
                "qty_open": line.qty_open,
                "ordered_at": order.created_at.date().isoformat(),
                "expected_arrival_date": eta.isoformat() if eta else None,
                "expected_sellable_date": line.expected_sellable_date.isoformat()
                if line.expected_sellable_date
                else None,
                "arrival_delayed": bool(
                    eta and eta < today and line.status not in ("received", "closed", "cancelled")
                ),
                "line_status": line.status,
                "line_status_label": LINE_STATUS_LABELS.get(line.status, line.status),
                "order_status": order.status,
                "order_status_label": PO_STATUS_LABELS.get(order.status, order.status),
                "supplier": {
                    "code": supplier.code if supplier else None,
                    "name": supplier.name if supplier else None,
                },
                "warehouse": {
                    "code": order.warehouse_code,
                    "name": warehouses.get(order.warehouse_code, order.warehouse_code),
                },
                "mode": line.mode,
                "mode_label": {"sea": "海运", "air": "空运", "rail": "铁运", "express": "快递", "truck": "陆运"}.get(
                    line.mode, line.mode
                ),
                "fees": {
                    "goods": {"amount": f"{goods:.2f}", "currency": order.currency},
                    "requested": po_fees.get("requested"),
                    "freight": po_fees.get("freight"),
                    "other": po_fees.get("other"),
                    "paid_any": po_fees.get("paid_any", False),
                },
                "handlers": handlers.get(order.po_no, {}),
            }
        )
    return respond(ctx, {"items": items, "total": total, "limit": limit, "offset": offset})


@router.get("/arrivals")
def arrivals(ctx: Ctx) -> dict:
    """到货预定：还没到的货按预定到仓日排期。

    采购单的行与采购计划都算预定——前者是"已经下单、等着到"的确定预定，
    后者是"打算下单"的意向预定，两者用 `source` 区分，混在一起又都不标来源，
    看板就会把意向当承诺。
    """
    ctx.require("read")
    today = ctx.clock.today()
    titles = _product_titles(ctx.session)
    warehouses = _warehouse_names(ctx.session)
    suppliers = {s.id: s for s in ctx.session.execute(select(Supplier)).scalars()}
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    risks = {(row["sku"], row["warehouse_code"]): row for row in query_tools.risk_rows(tool_ctx)}
    items = []
    orders = (
        ctx.session.execute(
            select(InboundOrder).where(InboundOrder.status.notin_(["received", "closed", "cancelled"]))
        )
        .scalars()
        .all()
    )
    for order in orders:
        lines = ctx.session.execute(
            select(InboundOrderLine).where(
                InboundOrderLine.inbound_order_id == order.id,
                InboundOrderLine.qty_open > 0,
            )
        ).scalars().all()
        for line in lines:
            supplier = suppliers.get(order.supplier_id)
            eta = line.expected_arrival_date
            risk = risks.get((line.sku, order.warehouse_code))
            covers_gap = True
            if risk and risk.get("gap_date") and eta:
                covers_gap = eta.isoformat() <= risk["gap_date"]
            items.append(
                {
                    "source": "po",
                    "ref_no": order.po_no,
                    "sku": line.sku,
                    "product_title": titles.get(line.sku, line.sku),
                    "qty": line.qty_open,
                    "warehouse": {
                        "code": order.warehouse_code,
                        "name": warehouses.get(order.warehouse_code, order.warehouse_code),
                    },
                    "supplier": {
                        "code": supplier.code if supplier else None,
                        "name": supplier.name if supplier else None,
                    },
                    "mode": line.mode,
                    "mode_label": {"sea": "海运", "air": "空运", "rail": "铁运", "express": "快递", "truck": "陆运"}.get(
                        line.mode, line.mode
                    ),
                    "expected_date": eta.isoformat() if eta else None,
                    "delay_days": max(0, (today - eta).days) if eta and eta < today else 0,
                    "covers_gap": covers_gap,
                    "gap_date": risk.get("gap_date") if risk else None,
                    "kind": "已下单在途" if line.qty_shipped > 0 else "已下单未发货",
                }
            )
    plans = ctx.session.execute(select(PurchasePlan).where(PurchasePlan.status == "planned")).scalars().all()
    for plan in plans:
        supplier = suppliers.get(plan.supplier_id)
        risk = risks.get((plan.sku, plan.warehouse_code))
        covers_gap = True
        if risk and risk.get("gap_date") and plan.planned_arrival_date:
            covers_gap = plan.planned_arrival_date.isoformat() <= risk["gap_date"]
        items.append(
            {
                "source": "plan",
                "ref_no": plan.plan_no,
                "sku": plan.sku,
                "product_title": titles.get(plan.sku, plan.sku),
                "qty": plan.qty,
                "warehouse": {
                    "code": plan.warehouse_code,
                    "name": warehouses.get(plan.warehouse_code, plan.warehouse_code),
                },
                "supplier": {
                    "code": supplier.code if supplier else None,
                    "name": supplier.name if supplier else None,
                },
                "mode": plan.mode,
                "mode_label": {"sea": "海运", "air": "空运", "rail": "铁运", "express": "快递", "truck": "陆运"}.get(
                    plan.mode, plan.mode
                ),
                "expected_date": plan.planned_arrival_date.isoformat() if plan.planned_arrival_date else None,
                "delay_days": max(0, (today - plan.planned_arrival_date).days)
                if plan.planned_arrival_date and plan.planned_arrival_date < today
                else 0,
                "covers_gap": covers_gap,
                "gap_date": risk.get("gap_date") if risk else None,
                "kind": "采购计划（意向）",
            }
        )
    items.sort(key=lambda row: (row["expected_date"] or "9999-12-31", row["ref_no"]))
    summary = {
        "total_rows": len(items),
        "total_qty": sum(row["qty"] for row in items),
        "delayed_rows": len([row for row in items if row["delay_days"] > 0]),
        "missing_eta_rows": len([row for row in items if not row["expected_date"]]),
    }
    return respond(ctx, {"items": items, "as_of": today.isoformat(), "summary": summary})


class PlanRequest(BaseModel):
    sku: str
    warehouse_code: str
    qty: int = Field(gt=0, description="计划采购数量")
    planned_arrival_date: date | None = None
    mode: str = "sea"
    supplier_code: str | None = None
    note: str = ""


class PlanCancelRequest(BaseModel):
    reason: str = Field(min_length=4, description="取消原因，必填")


@router.get("/plans")
def plans(ctx: Ctx, status: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> dict:
    """采购计划：下单之前的意向，转采购单后自动带出单号。"""
    ctx.require("read")
    stmt = select(PurchasePlan).order_by(PurchasePlan.created_at.desc(), PurchasePlan.id.desc())
    if status:
        stmt = stmt.where(PurchasePlan.status == status)
    rows = ctx.session.execute(stmt.limit(limit)).scalars().all()
    suppliers = {s.id: s for s in ctx.session.execute(select(Supplier)).scalars()}
    titles = _product_titles(ctx.session)
    warehouses = _warehouse_names(ctx.session)
    items = []
    for plan in rows:
        supplier = suppliers.get(plan.supplier_id)
        unit_cost, currency = _unit_cost(ctx.session, plan.sku, ctx.clock.today())
        items.append(
            {
                "plan_no": plan.plan_no,
                "sku": plan.sku,
                "product_title": titles.get(plan.sku, plan.sku),
                "warehouse": {
                    "code": plan.warehouse_code,
                    "name": warehouses.get(plan.warehouse_code, plan.warehouse_code),
                },
                "qty": plan.qty,
                "planned_arrival_date": plan.planned_arrival_date.isoformat()
                if plan.planned_arrival_date
                else None,
                "mode": plan.mode,
                "mode_label": {"sea": "海运", "air": "空运", "rail": "铁运", "express": "快递", "truck": "陆运"}.get(
                    plan.mode, plan.mode
                ),
                "status": plan.status,
                "status_label": PLAN_STATUS_LABELS.get(plan.status, plan.status),
                "supplier": {
                    "code": supplier.code if supplier else None,
                    "name": supplier.name if supplier else None,
                },
                "source": plan.source,
                "note": plan.note,
                "created_by": plan.created_by,
                "created_at": plan.created_at.date().isoformat(),
                "converted_po_no": plan.converted_po_no,
                "cancel_reason": plan.cancel_reason,
                "est_amount": {"amount": f"{unit_cost * plan.qty:.2f}", "currency": currency},
            }
        )
    by_status = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
    return respond(ctx, {"items": items, "summary": {"total": len(items), "by_status": by_status}})


@router.post("/plans")
def create_plan(ctx: Ctx, payload: PlanRequest) -> dict:
    """新建采购计划。SKU 必须已建档——连档案都没有的品，计划转单时必然下不了单。"""
    ctx.require("draft")
    ctx.require_perm("purchase:draft")
    built = ctx.session.execute(select(ProductMapping.id).where(ProductMapping.sku == payload.sku)).first()
    if built is None:
        raise invalid_argument(
            "该 SKU 还没有商品档案，无法创建计划：请先在「选品与建档」里建档",
            sku=payload.sku,
        )
    supplier_id: str | None = None
    if payload.supplier_code:
        supplier = ctx.session.execute(
            select(Supplier).where(Supplier.code == payload.supplier_code)
        ).scalar_one_or_none()
        if supplier is None:
            raise invalid_argument("供应商不存在", supplier_code=payload.supplier_code)
        supplier_id = supplier.id
    if not payload.planned_arrival_date:
        tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
        leadtime, _ = query_tools.get_supplier_leadtime(tool_ctx, payload.sku)
        mean_days = int(round(float(leadtime.get("mean_days") or 0)))
        payload.planned_arrival_date = ctx.clock.today() + timedelta(days=mean_days or 30)
    plan_no = next_code(ctx.session, "purchase_plan", prefix="PP", width=5, middle=ctx.clock.today().strftime("%Y%m"))
    plan = PurchasePlan(
        id=ulid(),
        plan_no=plan_no,
        sku=payload.sku,
        warehouse_code=payload.warehouse_code,
        qty=payload.qty,
        planned_arrival_date=payload.planned_arrival_date,
        mode=payload.mode,
        status="planned",
        supplier_id=supplier_id,
        source="manual",
        note=payload.note or None,
        created_by=ctx.actor,
        created_at=ctx.clock.now(),
        updated_at=ctx.clock.now(),
    )
    ctx.session.add(plan)
    ctx.session.flush()
    audit.record(
        ctx,
        "purchase_plan_created",
        {"biz_no": plan_no, "payload": payload.model_dump(mode="json")},
    )
    return respond(
        ctx,
        {
            "plan_no": plan_no,
            "status": plan.status,
            "sku": plan.sku,
            "qty": plan.qty,
            "planned_arrival_date": plan.planned_arrival_date.isoformat() if plan.planned_arrival_date else None,
            "next": f"确认后调用 POST /purchasing/plans/{plan_no}/convert 转采购单",
        },
    )


class PlanConvertRequest(BaseModel):
    quote_no: str | None = None
    note: str = ""


@router.post("/plans/{plan_no}/convert")
def convert_plan(ctx: Ctx, plan_no: str, payload: PlanConvertRequest | None = None) -> dict:
    """计划转采购单：生成采购单草稿（还要走 submit → 审批），计划标记 converted。

    计划转单**不是**跳过审批的捷径——转出来的是草稿，钱还没批准花。
    计价与供应商解析与手工建单同一套规则：报价优先，其次批次成本，
    最后缺价直接拒绝，绝不造 0 元单。
    """
    ctx.require("draft")
    ctx.require_perm("purchase:draft")
    plan = ctx.session.execute(select(PurchasePlan).where(PurchasePlan.plan_no == plan_no)).scalar_one_or_none()
    if plan is None:
        raise not_found("采购计划", plan_no)
    if plan.status != "planned":
        raise state_conflict(
            f"采购计划当前状态为 {plan.status}，只有 planned 可以转单", status=plan.status
        )
    built = ctx.session.execute(select(ProductMapping.id).where(ProductMapping.sku == plan.sku)).first()
    if built is None:
        raise invalid_argument("该 SKU 还没有商品档案，无法转采购单", sku=plan.sku)

    unit_cost, currency = _unit_cost(ctx.session, plan.sku, ctx.clock.today())
    quote = resolve_price(ctx.session, plan.sku, plan.qty, (payload or PlanConvertRequest()).quote_no, ctx.clock.today())
    supplier = ctx.session.get(Supplier, plan.supplier_id) if plan.supplier_id else _last_supplier(ctx.session, plan.sku)
    cost_source = "batch_cost"
    if quote is not None:
        quoted_supplier = ctx.session.get(Supplier, quote.supplier_id)
        if quoted_supplier is not None:
            supplier = quoted_supplier
            unit_cost = Decimal(str(quote.unit_price))
            currency = quote.currency
            cost_source = f"quote:{quote.quote_no}"
    if supplier is None:
        raise invalid_argument("没有可用的供应商，无法转采购单", sku=plan.sku)
    if unit_cost <= 0:
        raise invalid_argument(
            "没有可用单价（既无有效报价、也无历史批次成本），先补一张供应商报价再转单",
            sku=plan.sku,
        )

    po_no = next_code(ctx.session, "purchase_order", prefix="PO", width=6, middle=ctx.clock.today().strftime("%Y%m"))
    order = InboundOrder(
        id=ulid(),
        po_no=po_no,
        supplier_id=supplier.id,
        warehouse_code=plan.warehouse_code,
        status="draft",
        currency=currency,
        created_at=ctx.clock.now(),
        updated_at=ctx.clock.now(),
    )
    ctx.session.add(order)
    ctx.session.flush()
    ctx.session.add(
        InboundOrderLine(
            id=ulid(),
            inbound_order_id=order.id,
            sku=plan.sku,
            qty_ordered=plan.qty,
            qty_shipped=0,
            qty_received=0,
            unit_cost=unit_cost,
            expected_arrival_date=plan.planned_arrival_date or ctx.clock.today() + timedelta(days=30),
            expected_sellable_date=(plan.planned_arrival_date or ctx.clock.today() + timedelta(days=30))
            + timedelta(days=3),
            mode=plan.mode,
            status="open",
            created_at=ctx.clock.now(),
            updated_at=ctx.clock.now(),
        )
    )
    plan.status = "converted"
    plan.converted_po_no = po_no
    plan.converted_at = ctx.clock.now()
    plan.updated_at = ctx.clock.now()
    audit.record(
        ctx,
        "purchase_plan_converted",
        {
            "biz_no": plan.plan_no,
            "payload": {"po_no": po_no, "qty": plan.qty, "cost_source": cost_source},
        },
    )
    audit.record(
        ctx,
        "purchase_drafted",
        {"biz_no": po_no, "payload": {"from_plan": plan.plan_no, "sku": plan.sku, "qty": plan.qty}},
    )
    return respond(
        ctx,
        {
            "plan_no": plan.plan_no,
            "po_no": po_no,
            "po_status": order.status,
            "sku": plan.sku,
            "qty": plan.qty,
            "unit_cost": f"{unit_cost:.4f}",
            "amount": {"amount": f"{unit_cost * plan.qty:.4f}", "currency": currency},
            "supplier": {"code": supplier.code, "name": supplier.name},
            "cost_source": cost_source,
            "next": f"调用 POST /purchasing/orders/{po_no}/submit 提交审批",
        },
    )


@router.post("/plans/{plan_no}/cancel")
def cancel_plan(ctx: Ctx, plan_no: str, payload: PlanCancelRequest) -> dict:
    ctx.require("draft")
    ctx.require_perm("purchase:draft")
    plan = ctx.session.execute(select(PurchasePlan).where(PurchasePlan.plan_no == plan_no)).scalar_one_or_none()
    if plan is None:
        raise not_found("采购计划", plan_no)
    if plan.status != "planned":
        raise state_conflict(
            f"采购计划当前状态为 {plan.status}，只有 planned 可以取消", status=plan.status
        )
    plan.status = "cancelled"
    plan.cancel_reason = payload.reason
    plan.updated_at = ctx.clock.now()
    audit.record(
        ctx,
        "purchase_plan_cancelled",
        {"biz_no": plan_no, "payload": {"reason": payload.reason}},
    )
    return respond(ctx, {"plan_no": plan_no, "status": plan.status, "reason": payload.reason})
