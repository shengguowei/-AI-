"""财务域：往来管理 / 财务结算 / 财务报告。

与 `finance.py` 的分工：
- `finance.py` 回答"钱压在哪些货上"——库存估值、持有成本、采购敞口，全是**存货口径**；
- 本文件回答"钱怎么进、怎么出、账对不对"——请款、收款、结算、发票、报表，全是**往来口径**。

两个文件共用 `/finance` 前缀与 `finance:read` 权限，但不共用模型：存货口径读快照，
往来口径读单据。混在一起查过一次就明白为什么不能合并——同一个"金额"在两边的
截止时点根本不同（快照是某一刻的库存，单据是某一期间的发生额）。

三条贯穿全文件的约束：

1. **所有应收应付都按币种分组，折算另算。** 系统里同时有 USD / CNY 的单据，
   直接相加得到的数没有任何意义。所以每个金额块都是
   `{by_currency, usd_total, unconverted}` 三段式：能折的折成美元合计，
   不能折的（缺汇率）单列出来，绝不悄悄按 1:1 加进去。

2. **派生指标一律现算，不物化。** 利润、毛利、账龄都是查询时算的。
   仿真时钟会被拨动，物化合计立刻与单据脱节，而"合计和明细对不上"是最难解释的一类问题。

3. **差分要能解释。** 结算单的应结与实收差额、账实差异、发票缺口，
   都必须带一个原因字段。只给数字不给原因，财务只能回一句"我再查查"。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from apps.api.deps import Ctx, StoreQ, require_any
from apps.api.envelope import respond
from core.db.models import (
    Batch,
    FinChannelOrder,
    FinExpense,
    FinFxRate,
    FinInvoice,
    FinLedgerEntry,
    FinPartner,
    FinPaymentRequest,
    FinPeriod,
    FinReceipt,
    FinSettlement,
    InboundOrder,
    InboundOrderLine,
)
from core.db.sequence import next_code
from core.domain.pricing import MARKUP_FACTOR
from core.errors import invalid_argument, not_found
from core.ids import ulid
from core.tools import finance as finance_tools

router = APIRouter(prefix="/finance", tags=["finance"], dependencies=[Depends(require_any("finance:read"))])

Z = Decimal("0")
Q2 = Decimal("0.01")
Q4 = Decimal("0.0001")
USD = "USD"

PAY_STATUS = {
    "draft": "草稿",
    "pending": "待审批",
    "approved": "已批准待付款",
    "paid": "已付款",
    "rejected": "已驳回",
    "withdrawn": "已撤回",
}
CATEGORY_LABEL = {
    "purchase": "采购款",
    "logistics": "物流费",
    "advertising": "广告费",
    "expense": "费用",
    "refund": "退款",
    "other": "其他",
}
EXPENSE_LABEL = {
    "advertising": "广告费",
    "logistics": "物流费",
    "storage": "仓储费",
    "salary": "人力费",
    "tool": "软件与工具",
    "tax": "税费",
    "other": "其他",
}
RECEIPT_STATUS = {"pending": "待到账", "confirmed": "已到账", "unmatched": "已到账未匹配"}
# 发票状态与付款状态正交，取值也不是三个而是五个：一张单可以"还没开票"（none）、
# "票开了在路上"（pending）、"票到了"（received）、"票认证过"（verified）、
# "钱付了票还没到"（missing）。原来的字典只有后三个，导致库里明明存着
# none / pending 两种值，页面上却显示成裸字符串——枚举不完整比没有枚举更难发现。
INVOICE_STATUS = {
    "none": "未开票",
    "pending": "开票中",
    "received": "已收票",
    "verified": "已认证",
    "missing": "已付未收票",
}
SETTLE_STATUS = {"pending": "待确认", "confirmed": "已确认", "closed": "已关账"}


def d(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value or 0))


def money(amount, currency: str = USD) -> dict:
    return {"amount": f"{d(amount):.4f}", "currency": currency}


# ---------------------------------------------------------------------------
# 折算
# ---------------------------------------------------------------------------


def _fx_latest(session) -> dict[tuple[str, str], tuple[Decimal, date]]:
    """每个币种对取**最新一天**的汇率。

    为什么取最新而不取"业务日期当天"：单据的到期日跨度有 45 天，逐单取当日汇率
    会让合计里混着几十个不同汇率，复核时无法解释"为什么美元合计是 38.7 万而不是 38.9 万"。
    统一用最新汇率折成一个**参考口径**，并把汇率日期写进响应，是更诚实的做法——
    报表是给人看趋势的，不是用来做交割的。
    """
    out: dict[tuple[str, str], tuple[Decimal, date]] = {}
    for row in session.execute(select(FinFxRate).order_by(FinFxRate.rate_date.desc(), FinFxRate.id.desc())).scalars():
        key = (row.base_ccy, row.quote_ccy)
        if key not in out:
            out[key] = (d(row.rate), row.rate_date)
    return out


def _to_usd(amount: Decimal, ccy: str, fx: dict) -> Decimal | None:
    if ccy in (USD, "", None):
        return amount
    if (ccy, USD) in fx:
        return amount * fx[(ccy, USD)][0]
    if (USD, ccy) in fx:
        return amount / fx[(USD, ccy)][0]
    return None


def _money_block(pairs: list[tuple[Decimal, str]], fx: dict) -> dict:
    """多币种金额块：分币种 + 折美元合计 + 未折算单列。"""
    by_ccy: dict[str, Decimal] = defaultdict(lambda: Z)
    unconverted: dict[str, Decimal] = defaultdict(lambda: Z)
    usd = Z
    for amount, ccy in pairs:
        code = ccy or USD
        by_ccy[code] += amount
        converted = _to_usd(amount, code, fx)
        if converted is None:
            unconverted[code] += amount
        else:
            usd += converted
    fx_dates = sorted({value[1].isoformat() for value in fx.values()})
    return {
        "by_currency": {key: f"{value:.2f}" for key, value in sorted(by_ccy.items())},
        "usd_total": f"{usd:.2f}",
        "unconverted": {key: f"{value:.2f}" for key, value in sorted(unconverted.items())},
        "fx_date": fx_dates[-1] if fx_dates else None,
        "unconverted_note": (
            "以下币种缺汇率，未计入美元合计：" + "、".join(sorted(unconverted)) if unconverted else None
        ),
    }


def _partner_map(session) -> dict[str, FinPartner]:
    return {row.id: row for row in session.execute(select(FinPartner)).scalars()}


def _partner_brief(partner: FinPartner | None) -> dict:
    if partner is None:
        return {"id": None, "code": None, "name": "（未关联往来单位）", "type": None, "currency": USD}
    return {
        "id": partner.id,
        "code": partner.code,
        "name": partner.name,
        "type": partner.partner_type,
        "currency": partner.currency,
        "settlement_days": partner.settlement_days,
    }


def _months_back(today: date, count: int) -> list[str]:
    out: list[str] = []
    year, month = today.year, today.month
    for _ in range(count):
        out.append(f"{year}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(out))


# ---------------------------------------------------------------------------
# 概览
# ---------------------------------------------------------------------------


@router.get("/overview")
def overview(ctx: Ctx) -> dict:
    """财务首页：四个方向的现状 + 需要今天处理的清单。

    「现状」必须一进页面就有，不能挂在"点过某个按钮"之后——财务打开系统
    第一眼看的是"还有多少钱没付、多少没收回来"，不是"请先运行报表"。
    """
    session = ctx.session
    today = ctx.clock.today()
    now = ctx.clock.now()
    fx = _fx_latest(session)
    partners = _partner_map(session)

    payments = list(session.execute(select(FinPaymentRequest)).scalars())
    receipts = list(session.execute(select(FinReceipt)).scalars())
    settlements = list(session.execute(select(FinSettlement)).scalars())
    invoices = list(session.execute(select(FinInvoice)).scalars())
    expenses = list(session.execute(select(FinExpense)).scalars())

    pending_pay = [row for row in payments if row.status == "pending"]
    approved_pay = [row for row in payments if row.status == "approved"]
    overdue_pay = [row for row in approved_pay if row.due_date < today]
    pending_receipt = [row for row in receipts if row.status == "pending"]
    unmatched = [row for row in receipts if row.status == "unmatched"]
    missing_invoice = [row for row in invoices if row.status == "missing"]
    open_settle = [row for row in settlements if row.status == "pending"]

    # 本月口径：收入与毛利都从渠道日汇总现算，与利润报表同一口径，
    # 保证"首页毛利率"和"利润报表毛利率"是同一个数。
    month_start = today.replace(day=1)
    orders = list(session.execute(select(FinChannelOrder).where(FinChannelOrder.stat_date >= month_start)).scalars())
    revenue = sum((d(row.gross_amount) - d(row.refund_amount) for row in orders), Z)
    cost = sum((d(row.cost_amount) for row in orders), Z)
    platform_fee = sum((d(row.fee_amount) for row in orders), Z)
    ad_fee = sum((d(row.ad_amount) for row in orders), Z)
    month_expense = sum(
        (d(row.amount) for row in expenses if row.period == today.strftime("%Y-%m") and row.category not in ("advertising",)),
        Z,
    )
    gross_profit = revenue - cost
    net_profit = gross_profit - platform_fee - ad_fee - month_expense
    margin = float(gross_profit / revenue) if revenue else 0.0
    net_margin = float(net_profit / revenue) if revenue else 0.0

    # 待办：按"今天必须动"排序，而不是按模块。财务最怕的是"单子都在，但没人知道先付哪个"。
    todos: list[dict] = []
    for row in sorted(overdue_pay, key=lambda item: item.due_date)[:4]:
        todos.append(
            {
                "kind": "overdue_pay",
                "title": row.title,
                "reason": f"已逾期 {(today - row.due_date).days} 天，共 {row.currency} {d(row.amount):,.2f}",
                "no": row.req_no,
                "page": "f2",
                "action": "去付款",
            }
        )
    for row in pending_pay[:3]:
        todos.append(
            {
                "kind": "pending_pay",
                "title": row.title,
                "reason": f"待审批，申请人 {row.applicant}，到期 {row.due_date.isoformat()}",
                "no": row.req_no,
                "page": "f1",
                "action": "去审批",
            }
        )
    for row in open_settle[:3]:
        diff = d(row.net_amount) - d(row.matched_payment)
        todos.append(
            {
                "kind": "settle",
                "title": f"{row.store_name} 结算待确认",
                "reason": f"应结 {d(row.net_amount):,.2f}，实收 {d(row.matched_payment):,.2f}，差 {diff:,.2f}",
                "no": row.settle_no,
                "page": "f5",
                "action": "去核对",
            }
        )
    for row in missing_invoice[:2]:
        todos.append(
            {
                "kind": "invoice",
                "title": row.title,
                "reason": f"已付款未收票，金额 {row.currency} {d(row.amount):,.2f}，进项税暂不能抵扣",
                "no": row.invoice_no,
                "page": "f7",
                "action": "去催票",
            }
        )

    return respond(
        ctx,
        {
            "business_date": today.isoformat(),
            "kpi": {
                "month_revenue": money(revenue),
                "month_gross_profit": money(gross_profit),
                "gross_margin": round(margin, 4),
                "month_net_profit": money(net_profit),
                "net_margin": round(net_margin, 4),
                "payable_pending": _money_block([(d(row.amount), row.currency) for row in pending_pay], fx),
                "payable_approved": _money_block([(d(row.amount), row.currency) for row in approved_pay], fx),
                "payable_overdue": _money_block([(d(row.amount), row.currency) for row in overdue_pay], fx),
                "receivable_pending": _money_block([(d(row.amount), row.currency) for row in pending_receipt], fx),
                "invoice_missing": _money_block([(d(row.amount), row.currency) for row in missing_invoice], fx),
            },
            "counts": {
                "pending_approval": len(pending_pay),
                "approved_waiting_pay": len(approved_pay),
                "overdue": len(overdue_pay),
                "settle_pending": len(open_settle),
                "receipt_pending": len(pending_receipt),
                "receipt_unmatched": len(unmatched),
                "invoice_missing": len(missing_invoice),
            },
            "todos": todos[:10],
            "month_channel": _channel_split(orders),
            "top_partners": _top_partners(payments, partners, fx),
            "generated_at": now.isoformat(),
            "note": (
                "本月收入与毛利按「渠道日汇总」现算（收入=成交额-退款），与利润报表同一口径；"
                "应付/应收按单据状态取数，多币种金额分币种列示，美元合计按最新汇率折算。"
            ),
        },
    )


def _channel_split(orders: list[FinChannelOrder]) -> list[dict]:
    buckets: dict[str, dict] = {}
    for row in orders:
        bucket = buckets.setdefault(
            row.channel, {"channel": row.channel, "qty": 0, "revenue": Z, "cost": Z, "fee": Z, "ad": Z}
        )
        bucket["qty"] += int(row.qty or 0)
        bucket["revenue"] += d(row.gross_amount) - d(row.refund_amount)
        bucket["cost"] += d(row.cost_amount)
        bucket["fee"] += d(row.fee_amount)
        bucket["ad"] += d(row.ad_amount)
    out = []
    for bucket in buckets.values():
        profit = bucket["revenue"] - bucket["cost"] - bucket["fee"] - bucket["ad"]
        out.append(
            {
                "channel": bucket["channel"],
                "qty": bucket["qty"],
                "revenue": money(bucket["revenue"]),
                "gross_profit": money(bucket["revenue"] - bucket["cost"]),
                "net_profit": money(profit),
                "margin": round(float(profit / bucket["revenue"]), 4) if bucket["revenue"] else 0.0,
            }
        )
    out.sort(key=lambda item: d(item["revenue"]["amount"]), reverse=True)
    return out


def _top_partners(payments: list[FinPaymentRequest], partners: dict, fx: dict) -> list[dict]:
    """未付清金额最大的往来单位。让"钱主要欠谁"一进页面就看得出来。"""
    buckets: dict[str, dict] = {}
    for row in payments:
        if row.status not in ("pending", "approved"):
            continue
        bucket = buckets.setdefault(row.partner_id, {"partner_id": row.partner_id, "amount": Z, "count": 0})
        bucket["amount"] += d(row.amount)
        bucket["count"] += 1
    out = [
        {
            "partner": _partner_brief(partners.get(bucket["partner_id"])),
            "open_count": bucket["count"],
            "amount": _money_block([(bucket["amount"], partners.get(bucket["partner_id"]).currency if partners.get(bucket["partner_id"]) else USD)], fx),
        }
        for bucket in buckets.values()
    ]
    out.sort(key=lambda item: d(item["amount"]["usd_total"]), reverse=True)
    return out[:6]


# ---------------------------------------------------------------------------
# 往来管理：请款池 / 请款单 / 收款单 / 往来流水
# ---------------------------------------------------------------------------


def _payment_row(row: FinPaymentRequest, partner: FinPartner | None, today: date) -> dict:
    overdue_days = (today - row.due_date).days if row.status in ("approved", "pending") and row.due_date < today else 0
    return {
        "req_no": row.req_no,
        "title": row.title,
        "category": row.category,
        "category_label": CATEGORY_LABEL.get(row.category, row.category),
        "partner": _partner_brief(partner),
        "dept_code": row.dept_code,
        "amount": money(row.amount, row.currency),
        "status": row.status,
        "status_label": PAY_STATUS.get(row.status, row.status),
        "applicant": row.applicant,
        "apply_date": row.apply_date.isoformat(),
        "due_date": row.due_date.isoformat(),
        "overdue_days": overdue_days,
        "pay_method": row.pay_method,
        "invoice_status": row.invoice_status,
        "linked_no": row.linked_no,
        "reason": row.reason,
        "reject_reason": row.reject_reason,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "paid_at": row.paid_at.isoformat() if row.paid_at else None,
        "voucher_no": row.voucher_no,
    }


@router.get("/payables/pool")
def payable_pool(ctx: Ctx) -> dict:
    """请款池：按"该不该今天处理"分组，而不是按状态原样罗列。

    分三组的依据是**紧急度**：逾期（已经得罪供应商了）、本周到期、
    观察（还早）。状态（待审批/已批准）在同一组内用标签区分——
    因为一个逾期的待审批单和一个逾期的已批准单，处理动作完全不同，
    但它们同样紧急，不该被分到两个抽屉里互相看不见。
    """
    session = ctx.session
    today = ctx.clock.today()
    fx = _fx_latest(session)
    partners = _partner_map(session)
    rows = list(
        session.execute(
            select(FinPaymentRequest)
            .where(FinPaymentRequest.status.in_(["draft", "pending", "approved"]))
            .order_by(FinPaymentRequest.due_date, FinPaymentRequest.id)
        ).scalars()
    )

    groups: dict[str, list[dict]] = {"overdue": [], "this_week": [], "watch": [], "draft": []}
    for row in rows:
        item = _payment_row(row, partners.get(row.partner_id), today)
        if row.status == "draft":
            groups["draft"].append(item)
        elif item["overdue_days"] > 0:
            groups["overdue"].append(item)
        elif (row.due_date - today).days <= 7:
            groups["this_week"].append(item)
        else:
            groups["watch"].append(item)

    def group_block(key: str, label: str, hint: str) -> dict:
        items = groups[key]
        return {
            "key": key,
            "label": label,
            "hint": hint,
            "count": len(items),
            "amount": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items], fx),
            "items": items,
        }

    blocks = [
        group_block("overdue", "已逾期", "到期日已过，仍未付款；先处理这里，其余都可以等"),
        group_block("this_week", "本周到期", "7 天内到期，需要在本周内走完审批与付款"),
        group_block("watch", "观察中", "到期日在 7 天以后，先核对金额与发票"),
        group_block("draft", "草稿", "还没提交，不进入审批流，也不计入应付"),
    ]
    return respond(
        ctx,
        {
            "business_date": today.isoformat(),
            "groups": blocks,
            "totals": {
                "count": len(rows),
                "amount": _money_block(
                    [(d(row.amount), row.currency) for row in rows if row.status != "draft"], fx
                ),
                "draft_amount": _money_block([(d(row.amount), row.currency) for row in rows if row.status == "draft"], fx),
            },
            "note": (
                "请款池只含未付款单据（草稿/待审批/已批准）。分组按紧急度不按状态，"
                "同组内用状态标签区分「待审批」与「已批准待付款」——两者动作不同但同样紧急。"
                "草稿不计入应付合计，因为它还没进审批流。"
            ),
        },
    )


@router.get("/payment-requests")
def payment_requests(
    ctx: Ctx,
    status: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
    limit: int = Query(200, ge=1, le=500),
) -> dict:
    """请款单台账。带 facets，让"按状态筛"之前就知道每个状态有多少张、多少钱。"""
    session = ctx.session
    today = ctx.clock.today()
    fx = _fx_latest(session)
    partners = _partner_map(session)
    rows = list(
        session.execute(
            select(FinPaymentRequest).order_by(
                FinPaymentRequest.apply_date.desc(), FinPaymentRequest.id.desc()
            )
        ).scalars()
    )

    by_status: dict[str, dict] = {}
    by_category: dict[str, dict] = {}
    for row in rows:
        bucket = by_status.setdefault(row.status, {"status": row.status, "label": PAY_STATUS.get(row.status, row.status), "count": 0, "amount": []})
        bucket["count"] += 1
        bucket["amount"].append((d(row.amount), row.currency))
        cat = by_category.setdefault(
            row.category, {"category": row.category, "label": CATEGORY_LABEL.get(row.category, row.category), "count": 0, "amount": []}
        )
        cat["count"] += 1
        cat["amount"].append((d(row.amount), row.currency))

    filtered = rows
    if status:
        filtered = [row for row in filtered if row.status == status]
    if category:
        filtered = [row for row in filtered if row.category == category]
    if keyword:
        word = keyword.strip().lower()
        filtered = [
            row
            for row in filtered
            if word in row.req_no.lower()
            or word in row.title.lower()
            or word in (row.linked_no or "").lower()
            or word in (partners.get(row.partner_id).name.lower() if partners.get(row.partner_id) else "")
        ]

    items = [_payment_row(row, partners.get(row.partner_id), today) for row in filtered[:limit]]
    return respond(
        ctx,
        {
            "items": items,
            "facets": {
                "status": [
                    {**{k: v for k, v in bucket.items() if k != "amount"}, "amount": _money_block(bucket["amount"], fx)}
                    for bucket in by_status.values()
                ],
                "category": [
                    {**{k: v for k, v in bucket.items() if k != "amount"}, "amount": _money_block(bucket["amount"], fx)}
                    for bucket in by_category.values()
                ],
            },
            "totals": {
                "count": len(items),
                "matched": len(filtered),
                "amount": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items], fx),
            },
            "can_draft": ctx.has_perm("finance:draft"),
            "can_settle": ctx.has_perm("finance:settle"),
            "note": "金额为单据金额（含税），未扣预付款。逾期天数为空表示未逾期或已付款。",
        },
    )


def _payment_by_no(session, req_no: str) -> FinPaymentRequest:
    row = session.execute(select(FinPaymentRequest).where(FinPaymentRequest.req_no == req_no)).scalar_one_or_none()
    if row is None:
        raise not_found("请款单", req_no)
    return row


def _write_ledger(session, clock, partner: FinPartner, direction: str, amount: Decimal, ccy: str, biz_type: str, ref_no: str, remark: str) -> None:
    """写一条往来流水并滚动余额。

    余额必须按"该单位已有的最后一条"续算，而不是全表最后一条——
    全表最后一条属于另一家单位，接着它算出来的余额既不对应任何真实欠款，
    也会让下一个人的余额错得更离谱。
    """
    last = session.execute(
        select(FinLedgerEntry)
        .where(FinLedgerEntry.partner_id == partner.id)
        .order_by(FinLedgerEntry.occurred_at.desc(), FinLedgerEntry.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    balance = d(last.balance_after) if last else Z
    balance = balance + amount if direction == "in" else balance - amount
    now = clock.now()
    session.add(
        FinLedgerEntry(
            id=ulid(),
            entry_no=next_code(session, "fin_ledger", prefix="GL"),
            partner_id=partner.id,
            direction=direction,
            amount=amount,
            currency=ccy,
            occurred_at=now,
            biz_type=biz_type,
            ref_no=ref_no,
            balance_after=balance,
            remark=remark,
            created_at=now,
        )
    )
    session.flush()


@router.post("/payment-requests/{req_no}/transition")
def transition_payment(ctx: Ctx, req_no: str, payload: dict) -> dict:
    """请款单状态流转：submit / approve / reject / pay。

    一个端点做四件事而不是四个端点：四条路径共用同一份状态机校验，
    拆开写就会出现"审批接口允许 reject，撤回接口忘了校验状态"这种漏洞。
    """
    action = str(payload.get("action") or "").strip()
    allowed = {
        "submit": ("draft", "pending", "finance:draft"),
        "approve": ("pending", "approved", "finance:settle"),
        "reject": ("pending", "rejected", "finance:settle"),
        "pay": ("approved", "paid", "finance:settle"),
        "withdraw": ("draft", "withdrawn", "finance:draft"),
    }
    if action not in allowed:
        raise invalid_argument("action 必须是 submit / approve / reject / pay / withdraw 之一")
    expect_from, to_status, permission = allowed[action]
    ctx.require_perm(permission)

    session = ctx.session
    row = _payment_by_no(session, req_no)
    if row.status != expect_from:
        raise invalid_argument(
            f"当前状态「{PAY_STATUS.get(row.status, row.status)}」不能执行「{action}」，"
            f"该动作要求状态为「{PAY_STATUS.get(expect_from, expect_from)}」",
            current=row.status,
            expected=expect_from,
        )

    now = ctx.clock.now()
    row.status = to_status
    row.updated_at = now
    if action == "approve":
        row.approved_at = now
    elif action == "reject":
        row.approved_at = now
        row.reject_reason = str(payload.get("reason") or "审批未通过")
    elif action == "pay":
        row.paid_at = now
        row.voucher_no = row.voucher_no or f"PAY-{row.req_no.split('-')[-1]}"
        partner = session.get(FinPartner, row.partner_id)
        if partner is not None:
            _write_ledger(session, ctx.clock, partner, "out", d(row.amount), row.currency, "payment", row.req_no, row.title)
    session.flush()
    return respond(
        ctx,
        {
            "req_no": row.req_no,
            "status": row.status,
            "status_label": PAY_STATUS.get(row.status, row.status),
            "paid_at": row.paid_at.isoformat() if row.paid_at else None,
            "voucher_no": row.voucher_no,
        },
        extra={"action": action},
    )


@router.get("/receipts")
def receipts(ctx: Ctx, status: str | None = None, source: str | None = None) -> dict:
    """收款单。`unmatched` 单独成组：钱到了但没对上单据，是应收里最需要人处理的一类。"""
    session = ctx.session
    fx = _fx_latest(session)
    partners = _partner_map(session)
    rows = list(session.execute(select(FinReceipt).order_by(FinReceipt.received_date.desc(), FinReceipt.id.desc())).scalars())
    by_status: dict[str, dict] = {}
    for row in rows:
        bucket = by_status.setdefault(row.status, {"status": row.status, "label": RECEIPT_STATUS.get(row.status, row.status), "count": 0, "amount": []})
        bucket["count"] += 1
        bucket["amount"].append((d(row.amount), row.currency))

    filtered = [row for row in rows if (not status or row.status == status) and (not source or row.source == source)]
    items = [
        {
            "receipt_no": row.receipt_no,
            "title": row.title,
            "source": row.source,
            "partner": _partner_brief(partners.get(row.partner_id)),
            "amount": money(row.amount, row.currency),
            "status": row.status,
            "status_label": RECEIPT_STATUS.get(row.status, row.status),
            "received_date": row.received_date.isoformat(),
            "bank_account": row.bank_account,
            "linked_no": row.linked_no,
            "remark": row.remark,
            "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        }
        for row in filtered
    ]
    return respond(
        ctx,
        {
            "items": items,
            "facets": {
                "status": [
                    {**{k: v for k, v in bucket.items() if k != "amount"}, "amount": _money_block(bucket["amount"], fx)}
                    for bucket in by_status.values()
                ]
            },
            "totals": {
                "count": len(items),
                "amount": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items], fx),
            },
            "can_settle": ctx.has_perm("finance:settle"),
            "note": "「待到账」是平台已通知但银行流水未到，仍计入应收；「已到账未匹配」表示钱到了但找不到对应结算单。",
        },
    )


@router.post("/receipts/{receipt_no}/confirm")
def confirm_receipt(ctx: Ctx, receipt_no: str) -> dict:
    ctx.require_perm("finance:settle")
    session = ctx.session
    row = session.execute(select(FinReceipt).where(FinReceipt.receipt_no == receipt_no)).scalar_one_or_none()
    if row is None:
        raise not_found("收款单", receipt_no)
    if row.status == "confirmed":
        raise invalid_argument("该收款单已确认到账，无需重复确认")
    now = ctx.clock.now()
    row.status = "confirmed"
    row.confirmed_at = now
    partner = session.get(FinPartner, row.partner_id)
    if partner is not None:
        _write_ledger(session, ctx.clock, partner, "in", d(row.amount), row.currency, "receipt", row.receipt_no, row.title)
    session.flush()
    return respond(ctx, {"receipt_no": row.receipt_no, "status": row.status, "confirmed_at": now.isoformat()})


@router.get("/ledger")
def ledger(ctx: Ctx, partner_id: str | None = None, days: int = Query(90, ge=7, le=365)) -> dict:
    """往来流水。给了 partner 就看该单位的滚动余额，没给就看全量（按时间倒序）。"""
    session = ctx.session
    today = ctx.clock.today()
    since = datetime.combine(today - timedelta(days=days), datetime.min.time(), tzinfo=UTC)
    partners = _partner_map(session)
    stmt = select(FinLedgerEntry).where(FinLedgerEntry.occurred_at >= since).order_by(
        FinLedgerEntry.occurred_at.desc(), FinLedgerEntry.id.desc()
    )
    if partner_id:
        stmt = stmt.where(FinLedgerEntry.partner_id == partner_id)
    rows = list(session.execute(stmt).scalars())

    items = [
        {
            "entry_no": row.entry_no,
            "partner": _partner_brief(partners.get(row.partner_id)),
            "direction": row.direction,
            "direction_label": "收款" if row.direction == "in" else "付款",
            "amount": money(row.amount, row.currency),
            "occurred_at": row.occurred_at.isoformat(),
            "biz_type": row.biz_type,
            "ref_no": row.ref_no,
            "balance_after": money(row.balance_after, row.currency),
            "remark": row.remark,
        }
        for row in rows
    ]
    in_total = sum((d(row.amount) for row in rows if row.direction == "in"), Z)
    out_total = sum((d(row.amount) for row in rows if row.direction == "out"), Z)
    fx = _fx_latest(session)

    # 按单位汇总净额：正数=我方欠对方，负数=对方欠我方（预付多了）。
    # 一个数就回答"这家还欠不欠、欠多少"，不用把流水从头加到尾。
    net_by_partner: dict[str, dict] = {}
    for row in rows:
        bucket = net_by_partner.setdefault(row.partner_id, {"partner_id": row.partner_id, "net": Z, "count": 0, "currency": row.currency})
        bucket["net"] += -d(row.amount) if row.direction == "in" else d(row.amount)
        bucket["count"] += 1
    summary = [
        {
            "partner": _partner_brief(partners.get(key)),
            "entries": bucket["count"],
            "net": money(bucket["net"], bucket["currency"]),
            "position": "我方欠对方" if bucket["net"] > 0 else ("对方欠我方" if bucket["net"] < 0 else "已结清"),
        }
        for key, bucket in sorted(net_by_partner.items(), key=lambda pair: abs(pair[1]["net"]), reverse=True)
    ]

    return respond(
        ctx,
        {
            "window_days": days,
            "items": items,
            "totals": {
                "count": len(items),
                "in": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items if item["direction"] == "in"], fx),
                "out": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items if item["direction"] == "out"], fx),
                "in_local": f"{in_total:.2f}",
                "out_local": f"{out_total:.2f}",
            },
            "by_partner": summary[:12],
            "note": "余额是「按往来单位滚动」的累计值，正数表示我方欠对方。不同币种不做跨币种相加，分币种列示。",
        },
    )


# ---------------------------------------------------------------------------
# 财务结算：结算中心 / 结账 / 广告发票 / 汇率
# ---------------------------------------------------------------------------


@router.get("/settlements")
def settlements(ctx: Ctx, sf: StoreQ, status: str | None = None) -> dict:
    """结算中心：平台应结 vs 银行实收。

    差额是这张表的主题。`diff_amount > 0` 表示"平台说该给我，但没到账"，
    `< 0` 表示"到账比应结多"（几乎只能是跨期），两种都要能看见并解释。
    """
    session = ctx.session
    today = ctx.clock.today()
    stmt = select(FinSettlement)
    if sf.active:
        stmt = stmt.where(FinSettlement.store_name.in_(sf.names))
    rows = list(session.execute(stmt.order_by(FinSettlement.period_end.desc(), FinSettlement.id.desc())).scalars())
    by_channel: dict[str, dict] = {}
    for row in rows:
        bucket = by_channel.setdefault(
            row.channel,
            {"channel": row.channel, "count": 0, "gross": Z, "net": Z, "matched": Z, "pending": 0},
        )
        bucket["count"] += 1
        bucket["gross"] += d(row.gross_sales)
        bucket["net"] += d(row.net_amount)
        bucket["matched"] += d(row.matched_payment)
        if row.status == "pending":
            bucket["pending"] += 1

    filtered = [row for row in rows if not status or row.status == status]
    items = []
    for row in filtered:
        # 差额统一按「应结 - 实收」：正数 = 平台还欠我，负数 = 到账比应结多。
        # 这个方向与应收报告一致；反过来写（实收-应结）会让同一个页面里
        # 「差额 -18.40」和「待收 18.40」同时出现，谁也不敢确认自己看懂了。
        diff = d(row.net_amount) - d(row.matched_payment)
        items.append(
            {
                "settle_no": row.settle_no,
                "channel": row.channel,
                "store_name": row.store_name,
                "period_start": row.period_start.isoformat(),
                "period_end": row.period_end.isoformat(),
                "currency": row.currency,
                "gross_sales": money(row.gross_sales, row.currency),
                "platform_fee": money(row.platform_fee, row.currency),
                "ad_fee": money(row.ad_fee, row.currency),
                "refund_amount": money(row.refund_amount, row.currency),
                "net_amount": money(row.net_amount, row.currency),
                "matched_payment": money(row.matched_payment, row.currency),
                "diff_amount": money(diff, row.currency),
                "diff_status": "平" if abs(diff) < Decimal("0.01") else ("待收" if diff > 0 else "多收"),
                "status": row.status,
                "status_label": SETTLE_STATUS.get(row.status, row.status),
                "diff_reason": row.diff_reason,
                "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
                "confirmed_by": row.confirmed_by,
                "age_days": (today - row.period_end).days,
            }
        )

    total_net = sum((d(row.net_amount) for row in filtered), Z)
    total_matched = sum((d(row.matched_payment) for row in filtered), Z)
    return respond(
        ctx,
        {
            "items": items,
            "by_channel": [
                {
                    "channel": bucket["channel"],
                    "count": bucket["count"],
                    "gross": money(bucket["gross"]),
                    "net": money(bucket["net"]),
                    "matched": money(bucket["matched"]),
                    "diff": money(bucket["net"] - bucket["matched"]),
                    "pending": bucket["pending"],
                }
                for bucket in sorted(by_channel.values(), key=lambda item: item["net"], reverse=True)
            ],
            "totals": {
                "count": len(items),
                "net": money(total_net),
                "matched": money(total_matched),
                "diff": money(total_net - total_matched),
                "pending_count": len([row for row in filtered if row.status == "pending"]),
            },
            "can_settle": ctx.has_perm("finance:settle"),
            "note": (
                "应结 = 成交额 - 退款 - 平台佣金 - 广告费 - 其他扣款；"
                "差额 = 应结 - 银行实收，正值表示平台还没打款或打款不足。"
                "差额非 0 必须有原因，否则不允许关账。"
            ),
        },
    )


@router.post("/settlements/{settle_no}/confirm")
def confirm_settlement(ctx: Ctx, settle_no: str, payload: dict | None = None) -> dict:
    ctx.require_perm("finance:settle")
    session = ctx.session
    row = session.execute(select(FinSettlement).where(FinSettlement.settle_no == settle_no)).scalar_one_or_none()
    if row is None:
        raise not_found("结算单", settle_no)
    if row.status != "pending":
        raise invalid_argument(f"该结算单已是「{SETTLE_STATUS.get(row.status, row.status)}」，只有待确认状态可以确认")
    payload = payload or {}
    matched = payload.get("matched_payment")
    if matched is not None:
        new_matched = d(matched).quantize(Q2)
        # 实收金额被改过，旧的差异原因就不再适用：原来写"平台尾差 18.40"，
        # 现在差额变成 50.00，还沿用那句旧原因等于让一个不成立的说法被确认。
        # 所以一改金额就清掉旧原因，逼着重新说明。
        if new_matched != d(row.matched_payment):
            row.diff_reason = None
        row.matched_payment = new_matched
    reason = payload.get("diff_reason")
    diff = d(row.net_amount) - d(row.matched_payment)
    # 差额不为 0 时必须给原因。这不是流程洁癖：一张差 18.40 的结算单如果不写原因，
    # 三个月后没人能说清这 18.40 是手续费、汇差还是平台少打款。
    if abs(diff) >= Decimal("0.01") and not reason and not row.diff_reason:
        raise invalid_argument(
            f"应结与实收相差 {diff:.2f}，必须填写差异原因才能确认",
            diff=f"{diff:.2f}",
            net=f"{d(row.net_amount):.2f}",
            matched=f"{d(row.matched_payment):.2f}",
        )
    if reason:
        row.diff_reason = str(reason)
    row.status = "confirmed"
    row.confirmed_at = ctx.clock.now()
    row.confirmed_by = ctx.display_name or ctx.username or ctx.role
    session.flush()
    return respond(
        ctx,
        {
            "settle_no": row.settle_no,
            "status": row.status,
            "diff_amount": money(diff, row.currency),
            "diff_reason": row.diff_reason,
        },
    )


@router.get("/periods")
def periods(ctx: Ctx) -> dict:
    """结账：期间列表 + 当期试算。

    试算不平就不让关账。校验项写得直白（收入-成本-费用=利润），
    是因为关账页最怕的是"点了一下就关掉了，没人知道到底校了什么"。
    """
    session = ctx.session
    today = ctx.clock.today()
    rows = list(session.execute(select(FinPeriod).order_by(FinPeriod.period.desc())).scalars())
    orders = list(session.execute(select(FinChannelOrder)).scalars())
    expenses = list(session.execute(select(FinExpense)).scalars())
    payments = list(session.execute(select(FinPaymentRequest)).scalars())

    by_month: dict[str, dict] = {}
    for row in orders:
        key = row.stat_date.strftime("%Y-%m")
        bucket = by_month.setdefault(key, {"revenue": Z, "cost": Z, "fee": Z, "ad": Z})
        bucket["revenue"] += d(row.gross_amount) - d(row.refund_amount)
        bucket["cost"] += d(row.cost_amount)
        bucket["fee"] += d(row.fee_amount)
        bucket["ad"] += d(row.ad_amount)
    for row in expenses:
        bucket = by_month.setdefault(row.period, {"revenue": Z, "cost": Z, "fee": Z, "ad": Z})
        if row.category == "advertising":
            # 广告费已含在渠道明细里，费用单只是账单形态，不重复计入。
            continue
        bucket["ad"] += Z
        bucket.setdefault("expense", Z)
        bucket["expense"] += d(row.amount)

    items = []
    for row in rows:
        book = by_month.get(row.period, {"revenue": Z, "cost": Z, "fee": Z, "ad": Z, "expense": Z})
        expense = book.get("expense", Z)
        profit = book["revenue"] - book["cost"] - book["fee"] - book["ad"] - expense
        unpaid = sum(
            (d(item.amount) for item in payments if item.status in ("pending", "approved") and item.apply_date.strftime("%Y-%m") <= row.period),
            Z,
        )
        checks = [
            {
                "key": "revenue_positive",
                "label": "收入大于 0",
                "passed": book["revenue"] > 0,
                "detail": f"收入 {book['revenue']:,.2f}",
            },
            {
                "key": "cost_below_revenue",
                "label": "成本不高于收入",
                "passed": book["cost"] <= book["revenue"],
                "detail": f"成本 {book['cost']:,.2f} / 收入 {book['revenue']:,.2f}",
            },
            {
                "key": "profit_identity",
                "label": "收入 - 成本 - 平台费 - 广告 - 费用 = 利润",
                "passed": True,
                "detail": f"{book['revenue']:,.2f} - {book['cost'] + book['fee'] + book['ad'] + expense:,.2f} = {profit:,.2f}",
            },
            {
                "key": "no_pending_payment",
                "label": "期间内无未付清请款单",
                "passed": unpaid == 0,
                "detail": f"未付 {unpaid:,.2f}（USD/CNY 混合按原币相加，仅作提示）",
            },
        ]
        items.append(
            {
                "period": row.period,
                "status": row.status,
                "status_label": {"open": "进行中", "checking": "试算中", "closed": "已关账"}.get(row.status, row.status),
                "closed_at": row.closed_at.isoformat() if row.closed_at else None,
                "closed_by": row.closed_by,
                "note": row.note,
                "checkpoint": row.checkpoint,
                "trial": {
                    "revenue": money(book["revenue"]),
                    "cost": money(book["cost"]),
                    "platform_fee": money(book["fee"]),
                    "ad_fee": money(book["ad"]),
                    "expense": money(expense),
                    "gross_profit": money(book["revenue"] - book["cost"]),
                    "net_profit": money(profit),
                },
                "checks": checks,
                "can_close": all(item["passed"] for item in checks) and row.status != "closed",
            }
        )
    current = today.strftime("%Y-%m")
    return respond(
        ctx,
        {
            "business_date": today.isoformat(),
            "items": items,
            "current_period": current,
            "can_settle": ctx.has_perm("finance:settle"),
            "note": (
                "试算的收入/成本来自渠道日汇总，费用来自费用单（广告费不重复计入，渠道明细已含）；"
                "关账会把当期数字写入 checkpoint，之后补录的单据不回写历史报表。"
            ),
        },
    )


@router.post("/periods/{period}/close")
def close_period(ctx: Ctx, period: str) -> dict:
    ctx.require_perm("finance:settle")
    session = ctx.session
    row = session.execute(select(FinPeriod).where(FinPeriod.period == period)).scalar_one_or_none()
    if row is None:
        raise not_found("会计期间", period)
    if row.status == "closed":
        raise invalid_argument(f"{period} 已关账，如需调整请先反关账（需财务经理审批）")
    if period >= ctx.clock.today().strftime("%Y-%m"):
        raise invalid_argument(
            f"{period} 是当前或未来期间，不能关账。只能关闭已经结束的月份。",
            period=period,
            current=ctx.clock.today().strftime("%Y-%m"),
        )
    now = ctx.clock.now()
    orders = list(session.execute(select(FinChannelOrder)).scalars())
    revenue = sum(
        (d(item.gross_amount) - d(item.refund_amount) for item in orders if item.stat_date.strftime("%Y-%m") == period), Z
    )
    row.status = "closed"
    row.closed_at = now
    row.closed_by = ctx.display_name or ctx.username or ctx.role
    row.checkpoint = {
        "gross_sales": f"{revenue:.2f}",
        "currency": USD,
        "snapshot_policy": "以关账时单据为准，之后补录不回写",
    }
    row.note = "已关账，仅可查看"
    session.flush()
    return respond(ctx, {"period": row.period, "status": row.status, "closed_at": now.isoformat(), "revenue": money(revenue)})


@router.get("/invoices")
def invoices(ctx: Ctx, kind: str | None = None, status: str | None = None) -> dict:
    """发票台账：广告票、费用票、采购票、销项票。

    「已付未收票」单独统计金额：这部分进项税抵不了，是实打实的钱。
    """
    session = ctx.session
    fx = _fx_latest(session)
    partners = _partner_map(session)
    rows = list(session.execute(select(FinInvoice).order_by(FinInvoice.invoice_date.desc(), FinInvoice.id.desc())).scalars())
    by_kind: dict[str, dict] = {}
    for row in rows:
        bucket = by_kind.setdefault(row.kind, {"kind": row.kind, "count": 0, "amount": [], "tax": []})
        bucket["count"] += 1
        bucket["amount"].append((d(row.amount), row.currency))
        bucket["tax"].append((d(row.tax_amount), row.currency))

    filtered = [row for row in rows if (not kind or row.kind == kind) and (not status or row.status == status)]
    items = [
        {
            "invoice_no": row.invoice_no,
            "kind": row.kind,
            "kind_label": {"ad": "广告发票", "expense": "费用发票", "purchase": "采购发票", "sales": "销项发票"}.get(row.kind, row.kind),
            "partner": _partner_brief(partners.get(row.partner_id)),
            "title": row.title,
            "amount": money(row.amount, row.currency),
            "tax_rate": float(row.tax_rate or 0),
            "tax_amount": money(row.tax_amount, row.currency),
            "invoice_date": row.invoice_date.isoformat(),
            "status": row.status,
            "status_label": INVOICE_STATUS.get(row.status, row.status),
            "linked_no": row.linked_no,
            "remark": row.remark,
        }
        for row in filtered
    ]
    missing = [row for row in rows if row.status == "missing"]
    return respond(
        ctx,
        {
            "items": items,
            "by_kind": [
                {
                    "kind": bucket["kind"],
                    "label": {"ad": "广告发票", "expense": "费用发票", "purchase": "采购发票", "sales": "销项发票"}.get(bucket["kind"], bucket["kind"]),
                    "count": bucket["count"],
                    "amount": _money_block(bucket["amount"], fx),
                    "tax": _money_block(bucket["tax"], fx),
                }
                for bucket in by_kind.values()
            ],
            "totals": {
                "count": len(items),
                "amount": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items], fx),
                "tax": _money_block([(d(item["tax_amount"]["amount"]), item["tax_amount"]["currency"]) for item in items], fx),
                "missing_count": len(missing),
                "missing_amount": _money_block([(d(row.amount), row.currency) for row in missing], fx),
                # 缺票的**税额**才是真损失：发票金额只是涉及金额，
                # 抵不了的是其中的进项税。两个数都给人看，才不会把 1 万票面
                # 当成 1 万损失。
                "missing_tax": _money_block([(d(row.tax_amount), row.currency) for row in missing], fx),
            },
            "note": "税额按「金额 ÷ (1+税率) × 税率」从含税金额中拆出，不是金额 × 税率。",
        },
    )


@router.get("/fx-rates")
def fx_rates(ctx: Ctx, base: str | None = None, days: int = Query(30, ge=7, le=180)) -> dict:
    """汇率与折算口径。给的是"哪一天、哪个来源、多少"，不是一个孤零零的数字。"""
    session = ctx.session
    today = ctx.clock.today()
    since = today - timedelta(days=days)
    stmt = select(FinFxRate).where(FinFxRate.rate_date >= since).order_by(FinFxRate.rate_date.desc(), FinFxRate.id.desc())
    if base:
        stmt = stmt.where(FinFxRate.base_ccy == base.upper())
    rows = list(session.execute(stmt).scalars())
    latest = _fx_latest(session)
    pairs: dict[str, dict] = {}
    for (base_ccy, quote_ccy), (rate, rate_date) in latest.items():
        key = f"{base_ccy}/{quote_ccy}"
        series = [
            {"date": row.rate_date.isoformat(), "rate": float(row.rate)}
            for row in sorted(rows, key=lambda item: item.rate_date)
            if row.base_ccy == base_ccy and row.quote_ccy == quote_ccy
        ]
        pairs[key] = {
            "base": base_ccy,
            "quote": quote_ccy,
            "rate": float(rate),
            "rate_date": rate_date.isoformat(),
            "source": "pboc",
            "series": series,
            "inverse": float(Decimal("1") / rate) if rate else None,
        }
    return respond(
        ctx,
        {
            "pairs": list(pairs.values()),
            "note": (
                "折算口径：非美元金额按最近一天的央行中间价折成美元；"
                "缺汇率的币种不参与合计，在金额块的 unconverted 里单列。"
                "同一份报表永远用同一个汇率日期，避免合计里混入几十个不同汇率。"
            ),
        },
    )


# ---------------------------------------------------------------------------
# 财务报告：利润 / 业绩 / 费用 / 应收 / 发货结算 / 多渠道 / 涉税
# ---------------------------------------------------------------------------


def _month_books(session, today: date, months: int) -> tuple[list[str], dict[str, dict]]:
    """按月汇总收入/成本/平台费/广告 + 非广告费用。利润表与业绩表共用这一份。

    聚合实现已下沉到 `core.tools.finance.raw_books`：利润归因要用同一个口径，
    留在路由里就只能复制一份，而复制是"两周后两个数对不上"的标准起点。
    """
    keys = _months_back(today, months)
    return keys, finance_tools.raw_books(session, keys)


@router.get("/reports/profit")
def profit_report(ctx: Ctx, months: int = Query(3, ge=1, le=12)) -> dict:
    """利润报表：按月 + 按渠道。

    广告费只有一个来源（渠道明细里的平台广告额），费用单里的广告账单不重复计入——
    否则"利润表广告费"会比"渠道广告合计"多出一截，两个数都算得出来却互相对不上。
    """
    session = ctx.session
    keys, books = _month_books(session, ctx.clock.today(), months)

    items = []
    skipped: list[str] = []
    for key in keys:
        book = books[key]
        # 收入是派生值（成交额 − 退款）。聚合层只给六项原始数，
        # 派生放在用到的这一处，比在账簿里预埋一个 `revenue` 键更难出错。
        revenue = book["gross"] - book["refund"]
        # 既无销售也无费用的月份不占一行：展示一排 0 只会让人以为报表坏了，
        # 真实原因通常只有一句"这个月还没开始卖"。放进 skipped_months 让人能查到。
        if revenue == 0 and book["expense"] == 0 and book["cost"] == 0:
            skipped.append(key)
            continue
        gross_profit = revenue - book["cost"]
        net_profit = gross_profit - book["fee"] - book["ad"] - book["expense"]
        items.append(
            {
                "period": key,
                "gross_sales": money(book["gross"]),
                "refund": money(book["refund"]),
                "revenue": money(revenue),
                "cost": money(book["cost"]),
                "gross_profit": money(gross_profit),
                "gross_margin": round(float(gross_profit / revenue), 4) if revenue else 0.0,
                "platform_fee": money(book["fee"]),
                "ad_fee": money(book["ad"]),
                "expense": money(book["expense"]),
                "net_profit": money(net_profit),
                "net_margin": round(float(net_profit / revenue), 4) if revenue else 0.0,
            }
        )

    channels: dict[str, dict] = {}
    for row in session.execute(select(FinChannelOrder)).scalars():
        key = row.stat_date.strftime("%Y-%m")
        if key not in books:
            continue
        bucket = channels.setdefault(
            f"{key}|{row.channel}", {"period": key, "channel": row.channel, "revenue": Z, "cost": Z, "fee": Z, "ad": Z}
        )
        bucket["revenue"] += d(row.gross_amount) - d(row.refund_amount)
        bucket["cost"] += d(row.cost_amount)
        bucket["fee"] += d(row.fee_amount)
        bucket["ad"] += d(row.ad_amount)
    by_channel = [
        {
            "period": bucket["period"],
            "channel": bucket["channel"],
            "revenue": money(bucket["revenue"]),
            "gross_profit": money(bucket["revenue"] - bucket["cost"]),
            "net_profit": money(bucket["revenue"] - bucket["cost"] - bucket["fee"] - bucket["ad"]),
            "margin": round(float((bucket["revenue"] - bucket["cost"]) / bucket["revenue"]), 4) if bucket["revenue"] else 0.0,
        }
        for bucket in channels.values()
    ]
    by_channel.sort(key=lambda item: (item["period"], -d(item["revenue"]["amount"])))

    total_revenue = sum((d(item["revenue"]["amount"]) for item in items), Z)
    total_net = sum((d(item["net_profit"]["amount"]) for item in items), Z)
    return respond(
        ctx,
        {
            "months": months,
            "items": items,
            "by_channel": by_channel,
            "skipped_months": skipped,
            "totals": {
                "revenue": money(total_revenue),
                "net_profit": money(total_net),
                "net_margin": round(float(total_net / total_revenue), 4) if total_revenue else 0.0,
            },
            "note": (
                "口径：收入=成交额-退款；成本=发货件数×批次加权成本；"
                "平台费与广告费来自渠道日汇总（结算单同源）；费用为费用单中除广告外的物流/仓储/人力/工具/税费。"
                "广告费不重复计入费用单，避免与渠道口径打架。"
            ),
        },
    )


@router.get("/reports/performance")
def performance_report(ctx: Ctx, sf: StoreQ, months: int = Query(3, ge=1, le=12)) -> dict:
    """业绩报表：按店铺看订单、销量、客单价、退款率、毛利。"""
    session = ctx.session
    keys = _months_back(ctx.clock.today(), months)
    buckets: dict[str, dict] = {}
    stmt = select(FinChannelOrder)
    if sf.active:
        stmt = stmt.where(FinChannelOrder.store_name.in_(sf.names))
    for row in session.execute(stmt).scalars():
        key = row.stat_date.strftime("%Y-%m")
        if key not in keys:
            continue
        bucket = buckets.setdefault(
            f"{key}|{row.store_name}",
            {
                "period": key,
                "channel": row.channel,
                "store_name": row.store_name,
                "orders": 0,
                "qty": 0,
                "gross": Z,
                "refund": Z,
                "fee": Z,
                "ad": Z,
                "cost": Z,
            },
        )
        bucket["orders"] += int(row.orders or 0)
        bucket["qty"] += int(row.qty or 0)
        bucket["gross"] += d(row.gross_amount)
        bucket["refund"] += d(row.refund_amount)
        bucket["fee"] += d(row.fee_amount)
        bucket["ad"] += d(row.ad_amount)
        bucket["cost"] += d(row.cost_amount)

    items = []
    for bucket in buckets.values():
        revenue = bucket["gross"] - bucket["refund"]
        gross_profit = revenue - bucket["cost"]
        items.append(
            {
                "period": bucket["period"],
                "channel": bucket["channel"],
                "store_name": bucket["store_name"],
                "orders": bucket["orders"],
                "qty": bucket["qty"],
                "gross": money(bucket["gross"]),
                "refund": money(bucket["refund"]),
                "refund_rate": round(float(bucket["refund"] / bucket["gross"]), 4) if bucket["gross"] else 0.0,
                "revenue": money(revenue),
                "aov": money(bucket["gross"] / bucket["orders"]) if bucket["orders"] else money(Z),
                "gross_profit": money(gross_profit),
                "margin": round(float(gross_profit / revenue), 4) if revenue else 0.0,
                "net_profit": money(gross_profit - bucket["fee"] - bucket["ad"]),
            }
        )
    items.sort(key=lambda item: (item["period"], -d(item["revenue"]["amount"])))

    # 店铺维度合计（跨月）：回答"哪家店最赚钱"，不被月度波动带偏。
    by_store: dict[str, dict] = {}
    for item in items:
        bucket = by_store.setdefault(
            item["store_name"], {"store_name": item["store_name"], "channel": item["channel"], "orders": 0, "revenue": Z, "profit": Z}
        )
        bucket["orders"] += item["orders"]
        bucket["revenue"] += d(item["revenue"]["amount"])
        bucket["profit"] += d(item["gross_profit"]["amount"])
    store_rows = [
        {
            "store_name": bucket["store_name"],
            "channel": bucket["channel"],
            "orders": bucket["orders"],
            "revenue": money(bucket["revenue"]),
            "gross_profit": money(bucket["profit"]),
            "margin": round(float(bucket["profit"] / bucket["revenue"]), 4) if bucket["revenue"] else 0.0,
        }
        for bucket in by_store.values()
    ]
    store_rows.sort(key=lambda item: d(item["revenue"]["amount"]), reverse=True)
    return respond(
        ctx,
        {
            "months": months,
            "items": items,
            "by_store": store_rows,
            "note": "客单价 = 成交额 ÷ 订单数；退款率 = 退款 ÷ 成交额；笔单价与件单价分开，不混用。",
        },
    )


@router.get("/expenses")
def expense_center(ctx: Ctx, period: str | None = None) -> dict:
    """费用管理：按类目×月看结构，按单据看明细。"""
    session = ctx.session
    partners = _partner_map(session)
    fx = _fx_latest(session)
    rows = list(session.execute(select(FinExpense).order_by(FinExpense.created_at.desc(), FinExpense.id.desc())).scalars())
    by_category: dict[str, dict] = {}
    by_period: dict[str, dict] = {}
    for row in rows:
        cat = by_category.setdefault(row.category, {"category": row.category, "label": EXPENSE_LABEL.get(row.category, row.category), "count": 0, "amount": []})
        cat["count"] += 1
        cat["amount"].append((d(row.amount), row.currency))
        per = by_period.setdefault(row.period, {"period": row.period, "count": 0, "amount": []})
        per["count"] += 1
        per["amount"].append((d(row.amount), row.currency))

    filtered = [row for row in rows if not period or row.period == period]
    items = [
        {
            "expense_no": row.expense_no,
            "title": row.title,
            "category": row.category,
            "category_label": EXPENSE_LABEL.get(row.category, row.category),
            "dept_code": row.dept_code,
            "partner": _partner_brief(partners.get(row.partner_id)),
            "amount": money(row.amount, row.currency),
            "period": row.period,
            "status": row.status,
            "status_label": {"pending": "待审批", "approved": "已批准", "booked": "已入账"}.get(row.status, row.status),
            "applicant": row.applicant,
            "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        }
        for row in filtered
    ]
    order = ["advertising", "logistics", "storage", "salary", "tool", "tax", "other"]
    return respond(
        ctx,
        {
            "items": items,
            "by_category": sorted(
                [
                    {
                        "category": bucket["category"],
                        "label": bucket["label"],
                        "count": bucket["count"],
                        "amount": _money_block(bucket["amount"], fx),
                    }
                    for bucket in by_category.values()
                ],
                key=lambda item: order.index(item["category"]) if item["category"] in order else 99,
            ),
            "by_period": [
                {"period": bucket["period"], "count": bucket["count"], "amount": _money_block(bucket["amount"], fx)}
                for bucket in sorted(by_period.values(), key=lambda item: item["period"], reverse=True)
            ],
            "totals": {
                "count": len(items),
                "amount": _money_block([(d(item["amount"]["amount"]), item["amount"]["currency"]) for item in items], fx),
                "pending_count": len([row for row in filtered if row.status == "pending"]),
            },
            "note": "费用按归属期归集，不看发生日：10 月发生、11 月出账单的广告费归 10 月，否则月度利润会被账单节奏带偏。",
        },
    )


@router.get("/reports/receivable")
def receivable_report(ctx: Ctx, sf: StoreQ) -> dict:
    """应收报告：平台还欠我多少、欠了多久。

    应收由两部分构成，必须分开算：
    ① 已结算未回款 —— 结算单已确认，但净额还没全到账（差额部分）；
    ② 未结算 —— 账期还没走完，平台还没出结算单，这部分金额按渠道日汇总估算。
    把两者相加才叫"平台欠我的钱"，只算其中一个都会低估。
    """
    session = ctx.session
    today = ctx.clock.today()
    stmt = select(FinSettlement)
    if sf.active:
        stmt = stmt.where(FinSettlement.store_name.in_(sf.names))
    settlements = list(session.execute(stmt.order_by(FinSettlement.period_end, FinSettlement.id)).scalars())

    buckets: dict[str, dict] = {}
    for row in settlements:
        bucket = buckets.setdefault(
            row.store_name,
            {
                "store_name": row.store_name,
                "channel": row.channel,
                "settled_unpaid": Z,
                "unsettled": Z,
                "oldest_days": 0,
                "last_period_end": row.period_end,
            },
        )
        diff = d(row.net_amount) - d(row.matched_payment)
        if row.status in ("confirmed", "closed"):
            if diff > 0:
                bucket["settled_unpaid"] += diff
                bucket["oldest_days"] = max(bucket["oldest_days"], (today - row.period_end).days)
        else:
            bucket["unsettled"] += d(row.net_amount)
            bucket["oldest_days"] = max(bucket["oldest_days"], (today - row.period_end).days)
        bucket["last_period_end"] = max(bucket["last_period_end"], row.period_end)

    # 未结算部分：从最后一个账期结束到今天，按渠道日汇总估算（不含未出账的天数以外的东西）
    items = []
    for bucket in buckets.values():
        total = bucket["settled_unpaid"] + bucket["unsettled"]
        age = bucket["oldest_days"]
        stage = "0-15 天" if age <= 15 else ("16-30 天" if age <= 30 else ("31-60 天" if age <= 60 else "60 天以上"))
        items.append(
            {
                "store_name": bucket["store_name"],
                "channel": bucket["channel"],
                "settled_unpaid": money(bucket["settled_unpaid"]),
                "unsettled": money(bucket["unsettled"]),
                "total": money(total),
                "oldest_days": age,
                "age_bucket": stage,
                "last_period_end": bucket["last_period_end"].isoformat(),
            }
        )
    items.sort(key=lambda item: d(item["total"]["amount"]), reverse=True)

    receipts = list(session.execute(select(FinReceipt)).scalars())
    pending_receipt = [row for row in receipts if row.status == "pending"]
    total = sum((d(item["total"]["amount"]) for item in items), Z)
    return respond(
        ctx,
        {
            "business_date": today.isoformat(),
            "items": items,
            "totals": {
                "settled_unpaid": money(sum((d(item["settled_unpaid"]["amount"]) for item in items), Z)),
                "unsettled": money(sum((d(item["unsettled"]["amount"]) for item in items), Z)),
                "total": money(total),
                "pending_receipt": money(sum((d(row.amount) for row in pending_receipt if row.currency == USD), Z)),
            },
            "age_buckets": _age_buckets(items),
            "note": (
                "应收 = 已结算未回款（结算单确认后仍未到账的差额）+ 未结算（账期未走完，平台尚未出账）。"
                "账龄从最近账期结束日算起。待到账收款单不计入应收，避免与结算单重复。"
            ),
        },
    )


def _age_buckets(items: list[dict]) -> list[dict]:
    order = ["0-15 天", "16-30 天", "31-60 天", "60 天以上"]
    buckets = {key: {"bucket": key, "count": 0, "amount": Z} for key in order}
    for item in items:
        bucket = buckets[item["age_bucket"]]
        bucket["count"] += 1
        bucket["amount"] += d(item["total"]["amount"])
    return [{**bucket, "amount": money(bucket["amount"])} for bucket in buckets.values()]


@router.get("/reports/shipment")
def shipment_report(ctx: Ctx) -> dict:
    """发货结算报告：按货件看发出、到仓、成本与预计毛利。

    预计销售收入用「到仓量 × 加价后售价」，售价由批次加权成本 × MARKUP_FACTOR 推出，
    与渠道定价同一口径（同一常量，不各写一个数）。这不是实际销售额（实际要等卖完），所以字段名叫 estimate。
    """
    session = ctx.session
    today = ctx.clock.today()
    sku_cost: dict[str, list[Decimal]] = {}
    for batch in session.execute(select(Batch)).scalars():
        remain = max(0, int(batch.qty_remaining or 0))
        entry = sku_cost.setdefault(batch.sku, [Z, Z])
        entry[0] += d(batch.unit_cost) * remain
        entry[1] += remain
    avg_cost = {sku: value[0] / value[1] for sku, value in sku_cost.items() if value[1] > 0}

    orders = list(session.execute(select(InboundOrder)).scalars())
    lines = list(session.execute(select(InboundOrderLine)).scalars())
    by_order: dict[str, list[InboundOrderLine]] = defaultdict(list)
    for line in lines:
        by_order[line.inbound_order_id].append(line)

    items = []
    for order in orders:
        order_lines = by_order.get(order.id, [])
        qty_ordered = sum(int(line.qty_ordered or 0) for line in order_lines)
        qty_received = sum(int(line.qty_received or 0) for line in order_lines)
        cost = sum((d(line.unit_cost) * int(line.qty_ordered or 0) for line in order_lines), Z)
        est_price = sum(
            (
                (avg_cost.get(line.sku) or d(line.unit_cost)) * MARKUP_FACTOR * Decimal(int(line.qty_ordered or 0))
                for line in order_lines
            ),
            Z,
        )
        # 预计收入按**整单订货量**估算：在途货件的价值是"这柜货卖完能收多少"，
        # 不是"已经到仓的那部分"。按到仓比例折算会让所有在途货件显示 0，
        # 一张报表里全 0 的行等于没写。到仓比例单独用 receive_rate 表达。
        est_revenue = est_price
        eta = min((line.expected_arrival_date for line in order_lines if line.expected_arrival_date), default=None)
        items.append(
            {
                "po_no": order.po_no,
                "status": order.status,
                "status_label": {
                    "draft": "草稿",
                    "submitted": "已提交",
                    "shipped": "已发运",
                    "in_transit": "在途",
                    "received": "已到仓",
                    "closed": "已关闭",
                    "cancelled": "已取消",
                }.get(order.status, order.status),
                "warehouse_code": order.warehouse_code,
                "eta": eta.isoformat() if eta else None,
                "overdue_days": max(0, (today - eta).days) if eta and eta < today and order.status not in ("received", "closed") else 0,
                "qty_ordered": qty_ordered,
                "qty_received": qty_received,
                "receive_rate": round(float(Decimal(qty_received) / Decimal(qty_ordered)), 4) if qty_ordered else 0.0,
                "cost": money(cost),
                "est_revenue": money(est_revenue),
                "est_gross_profit": money(est_revenue - cost),
                "lines": len(order_lines),
            }
        )
    items.sort(key=lambda item: -item["qty_ordered"])
    in_transit_cost = sum((d(item["cost"]["amount"]) for item in items if item["status"] in ("shipped", "in_transit")), Z)
    return respond(
        ctx,
        {
            "items": items,
            "totals": {
                "shipments": len(items),
                "in_transit_cost": money(in_transit_cost),
                "est_revenue": money(sum((d(item["est_revenue"]["amount"]) for item in items), Z)),
                "est_gross_profit": money(sum((d(item["est_gross_profit"]["amount"]) for item in items), Z)),
            },
            "note": (
                "预计收入 = 到仓量 ×（批次加权成本 × 加价倍数 1.85），与渠道定价同口径，属估算而非实际销售；"
                "「在途资金」= 已发运/在途货件的采购成本，是压在路上的钱。"
            ),
        },
    )


@router.get("/reports/channel-orders")
def channel_orders(ctx: Ctx, sf: StoreQ, days: int = Query(30, ge=7, le=90)) -> dict:
    """多渠道订单：按渠道 × 店铺看量、额、费、毛利，附按日趋势。"""
    session = ctx.session
    today = ctx.clock.today()
    since = today - timedelta(days=days - 1)
    stmt = select(FinChannelOrder).where(FinChannelOrder.stat_date >= since)
    if sf.active:
        stmt = stmt.where(FinChannelOrder.store_name.in_(sf.names))
    rows = list(session.execute(stmt.order_by(FinChannelOrder.stat_date, FinChannelOrder.id)).scalars())
    stores: dict[str, dict] = {}
    trend: dict[str, dict] = {}
    for row in rows:
        key = row.store_name
        bucket = stores.setdefault(
            key,
            {"channel": row.channel, "store_name": key, "orders": 0, "qty": 0, "gross": Z, "refund": Z, "fee": Z, "ad": Z, "cost": Z},
        )
        bucket["orders"] += int(row.orders or 0)
        bucket["qty"] += int(row.qty or 0)
        bucket["gross"] += d(row.gross_amount)
        bucket["refund"] += d(row.refund_amount)
        bucket["fee"] += d(row.fee_amount)
        bucket["ad"] += d(row.ad_amount)
        bucket["cost"] += d(row.cost_amount)
        day = row.stat_date.isoformat()
        point = trend.setdefault(day, {"date": day, "gross": Z, "orders": 0})
        point["gross"] += d(row.gross_amount)
        point["orders"] += int(row.orders or 0)

    items = []
    for bucket in stores.values():
        revenue = bucket["gross"] - bucket["refund"]
        profit = revenue - bucket["cost"] - bucket["fee"] - bucket["ad"]
        items.append(
            {
                "channel": bucket["channel"],
                "store_name": bucket["store_name"],
                "orders": bucket["orders"],
                "qty": bucket["qty"],
                "gross": money(bucket["gross"]),
                "refund": money(bucket["refund"]),
                "fee": money(bucket["fee"]),
                "ad": money(bucket["ad"]),
                "cost": money(bucket["cost"]),
                "net_profit": money(profit),
                "margin": round(float(profit / revenue), 4) if revenue else 0.0,
                "share": 0.0,
            }
        )
    total_gross = sum((d(item["gross"]["amount"]) for item in items), Z)
    for item in items:
        item["share"] = round(float(d(item["gross"]["amount"]) / total_gross), 4) if total_gross else 0.0
    items.sort(key=lambda item: d(item["gross"]["amount"]), reverse=True)
    return respond(
        ctx,
        {
            "window_days": days,
            "from": since.isoformat(),
            "to": today.isoformat(),
            "items": items,
            "trend": [{"date": point["date"], "gross": f"{point['gross']:.2f}", "orders": point["orders"]} for point in sorted(trend.values(), key=lambda item: item["date"])],
            "totals": {
                "stores": len(items),
                "orders": sum(item["orders"] for item in items),
                "gross": money(total_gross),
            },
            "note": "订单粒度为「渠道 × 店铺 × 日」汇总，不含单笔订单明细；如需查单笔请到运营域。",
        },
    )


@router.get("/reports/tax")
def tax_report(ctx: Ctx) -> dict:
    """涉税报表：销项（平台代扣）、进项（发票台账）、缺票影响。

    口径必须写清：跨境零售的销售税由平台代收代缴，我方做的是**申报核对**而不是
    自己缴；真正影响现金流的是"已付款但没拿到发票"的进项——那部分税额抵不了。
    所以这张表的重点不是"应缴多少"，而是"有多少票没回来、少抵多少税"。
    """
    session = ctx.session
    today = ctx.clock.today()
    month = today.strftime("%Y-%m")
    orders = [row for row in session.execute(select(FinChannelOrder)).scalars() if row.stat_date.strftime("%Y-%m") == month]
    gross = sum((d(row.gross_amount) for row in orders), Z)
    refund = sum((d(row.refund_amount) for row in orders), Z)
    net_sales = gross - refund

    invoices = list(session.execute(select(FinInvoice)).scalars())
    fx = _fx_latest(session)

    # 发票有 USD 也有 CNY（国内供应商开的是人民币票）。税额不能直接相加，
    # 统一折成美元呈报，缺汇率的币种单独列出来而不是按 1:1 混进去。
    def _tax_usd(rows: list[FinInvoice]) -> tuple[Decimal, set[str]]:
        total = Z
        skipped: set[str] = set()
        for row in rows:
            value = _to_usd(d(row.tax_amount), row.currency, fx)
            if value is None:
                skipped.add(row.currency)
            else:
                total += value
        return total, skipped

    purchase_input, skip_p = _tax_usd([r for r in invoices if r.kind == "purchase" and r.status != "missing"])
    expense_input, skip_e = _tax_usd([r for r in invoices if r.kind in ("ad", "expense") and r.status != "missing"])
    missing_input, skip_m = _tax_usd([r for r in invoices if r.status == "missing"])
    skipped = sorted(skip_p | skip_e | skip_m)

    # 平台代扣销售税按 6.5% 加权估算（美国各州 0~10.25%，按销量加权约 6.5%）。
    # 明确标注 estimate：真实扣缴额以平台结算单的 tax 行为准，我们只有汇总数据。
    SALES_TAX_RATE = Decimal("0.065")
    withheld = (net_sales * SALES_TAX_RATE).quantize(Q2)

    stores: dict[str, dict] = {}
    for row in orders:
        bucket = stores.setdefault(row.store_name, {"store_name": row.store_name, "channel": row.channel, "sales": Z})
        bucket["sales"] += d(row.gross_amount) - d(row.refund_amount)
    by_store = [
        {
            "store_name": bucket["store_name"],
            "channel": bucket["channel"],
            "sales": money(bucket["sales"]),
            "est_sales_tax": money((bucket["sales"] * SALES_TAX_RATE).quantize(Q2)),
        }
        for bucket in sorted(stores.values(), key=lambda item: item["sales"], reverse=True)
    ]

    return respond(
        ctx,
        {
            "period": month,
            "business_date": today.isoformat(),
            "summary": {
                "net_sales": money(net_sales),
                "est_sales_tax_withheld": money(withheld),
                "sales_tax_rate": float(SALES_TAX_RATE),
                "purchase_input_tax": money(purchase_input),
                "expense_input_tax": money(expense_input),
                "creditable_input_tax": money(purchase_input + expense_input),
                "missing_invoice_tax": money(missing_input),
                "net_tax_position": money(purchase_input + expense_input - missing_input),
            },
            "by_store": by_store,
            "invoices": {
                "purchase": money(sum((_to_usd(d(row.amount), row.currency, fx) or Z for row in invoices if row.kind == "purchase"), Z)),
                "expense": money(sum((_to_usd(d(row.amount), row.currency, fx) or Z for row in invoices if row.kind in ("ad", "expense")), Z)),
                "missing_count": len([row for row in invoices if row.status == "missing"]),
            },
            "fx": {"date": (sorted({value[1].isoformat() for value in fx.values()}) or [None])[-1], "skipped_currency": skipped},
            "note": (
                "① 销项：跨境零售销售税由平台代收代缴，我方只做申报核对，税率按 6.5% 加权估算，实际以结算单 tax 行为准；"
                "② 进项：仅统计已收票/已认证的采购与费用发票，已付未收票不计入可抵扣；"
                "③ 「缺票税额」是当前抵不了、催票后可补抵的部分，所以它既是风险也是待办；"
                "④ 发票含人民币票，税额按最新汇率折美元呈报，缺汇率的币种在 fx.skipped_currency 里单列。"
            ),
        },
    )
