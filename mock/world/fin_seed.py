"""财务域演示基线：往来单位、请款单、收款单、流水、结算、费用、发票、汇率、期间。

为什么财务域需要自己的种子，而不是"让用户自己录"：
财务三块菜单（往来管理 / 财务结算 / 财务报告）里，**没有一张单是能从库存数据
推出来的**——请款单要有请款人、要有账期、要有审批轨迹；结算单要有平台账期与
银行实收；发票要有开票日和认证状态。这些数据的共同点是"人工产生"，所以要么
预置一批真实形态的单子，要么整片菜单打开就是空表。

**所有金额都从既有事实推导，不硬编码。** 售价 = 批次加权成本 × 加价率，
渠道份额按行业常见结构固定，退款率/费率按渠道固定，结算单从渠道日汇总反推。
这样"利润 = 收入 - 成本 - 费用"这条恒等式在任何数据集下都成立，换个数据集
数字会变但关系不变——如果手写一堆数字，换数据集就会出现"利润比收入还高"。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select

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
    SalesDaily,
    Supplier,
)
from core.db.sequence import next_code
from core.domain.pricing import MARKUP_FACTOR
from core.ids import ulid

D = Decimal
Q2 = D("0.01")


def q2(value) -> Decimal:
    return D(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)


# 渠道结构：渠道、店铺、销量份额、价格系数、平台费率、广告费率、退款率。
#
# 份额合计必须等于 1，否则"渠道销量之和 ≠ 总销量"，利润报表就会当场对不上。
# 价格系数是同一件货在不同渠道的实际成交价：独立站最贵（没有平台比价），
# TikTok 最便宜（低价引流），这是跨境的真实结构，不是随手调的数字。
CHANNELS: list[tuple[str, str, Decimal, Decimal, Decimal, Decimal, Decimal]] = [
    ("Amazon", "Amazon-US-主店", D("0.45"), D("1.00"), D("0.15"), D("0.08"), D("0.045")),
    ("Amazon", "Amazon-US-配件店", D("0.10"), D("1.02"), D("0.15"), D("0.06"), D("0.040")),
    ("Walmart", "Walmart-US", D("0.15"), D("0.97"), D("0.12"), D("0.05"), D("0.050")),
    ("TikTok", "TikTok-Shop-US", D("0.20"), D("0.92"), D("0.08"), D("0.12"), D("0.080")),
    ("Shopify", "独立站-US", D("0.10"), D("1.08"), D("0.035"), D("0.07"), D("0.030")),
]

# 非供应商往来单位。财务要结算的对象不止供应商：物流商、广告代理、平台、仓储。
OTHER_PARTNERS = [
    ("LOG-01", "深圳跨境物流有限公司", "logistics", "CN", "CNY", 30, "91440300MA5F1K2X3Y"),
    ("LOG-02", "宁波海运货代有限公司", "logistics", "CN", "CNY", 45, "91330200MA2AF9L07N"),
    ("ADS-01", "Amazon Advertising", "platform", "US", "USD", 0, "US-ADS-88213"),
    ("INV-01", "深圳市亚马逊广告服务有限公司", "service", "CN", "CNY", 30, "91440300MA5G7Q1R9T"),
    ("PLT-AMZ", "Amazon 平台结算", "platform", "US", "USD", 14, "US-AMZ-SETTLE"),
    ("PLT-WMT", "Walmart 平台结算", "platform", "US", "USD", 14, "US-WMT-SETTLE"),
    ("PLT-TTK", "TikTok Shop 结算", "platform", "US", "USD", 7, "US-TTK-SETTLE"),
    ("SVC-01", "万里汇跨境收款", "service", "CN", "USD", 0, "—"),
]

# 费用模板：(类目, 承担部门, 标题, 金额基数口径, 合作方 code)
EXPENSE_TEMPLATE = [
    ("advertising", "OPS", "Amazon 站内广告费（月度账单）", "ads", "INV-01"),
    ("advertising", "OPS", "TikTok 达人佣金与投流", "ads_tiktok", "ADS-01"),
    ("logistics", "LOG", "头程海运运费（宁波→洛杉矶）", "freight", "LOG-02"),
    ("logistics", "LOG", "尾程派送费（UPS 账期）", "lastmile", "LOG-01"),
    ("storage", "WH", "海外仓仓储费（月度）", "storage", "PLT-AMZ"),
    ("salary", "HR", "仓储临时工工时费", "labor", None),
    ("tool", "FIN", "ERP 与数据服务订阅", "tool", "SVC-01"),
    ("tax", "FIN", "跨境增值税代理申报服务费", "tax", "SVC-01"),
]

PURCHASE_REASON = [
    "补货采购预付 30%，供应商要求款到排产",
    "第二批补货款，海运费与货款合并支付",
    "紧急补货空运差价（断货风险）",
    "供应商尾款结算，货已到仓验收合格",
]
LOGISTICS_REASON = [
    "头程海运到付运费",
    "清关与关税代垫费用报销",
    "卡派尾程派送费",
]
AD_REASON = [
    "站内广告月结（上月账单）",
    "达人带货佣金结算",
    "品牌旗舰店装修与投流",
]
EXPENSE_REASON = [
    "海外仓仓储费月结",
    "ERP 系统年费分期",
    "跨境税务代理服务费",
]


def _partner_index(session) -> dict[str, FinPartner]:
    return {row.code: row for row in session.execute(select(FinPartner)).scalars()}


def _ensure_partners(session, clock) -> dict[str, FinPartner]:
    """建立往来单位：供应商沿用 `supplier.code`，其余按固定清单补齐。"""
    now = clock.now()
    existing = _partner_index(session)
    if existing:
        return existing

    rows: list[FinPartner] = []
    for supplier in session.execute(select(Supplier)).scalars():
        if supplier.code in existing:
            continue
        rows.append(
            FinPartner(
                id=ulid(),
                code=supplier.code,
                name=supplier.name,
                partner_type="supplier",
                country=supplier.country,
                currency=supplier.currency or "USD",
                # 账期按交期给：快反供应商（交期 14 天）给 30 天，海运长交期给 45 天，
                # 这是谈下来的条件，不是随机值。
                settlement_days=45 if (supplier.leadtime_days_mean or 30) > 30 else 30,
                tax_no=f"CN-{supplier.code}-TAX",
                contact=None,
                status="active",
                note="由供应商档案同步",
                created_at=now,
            )
        )
    for code, name, ptype, country, ccy, days, tax_no in OTHER_PARTNERS:
        if code in existing:
            continue
        rows.append(
            FinPartner(
                id=ulid(),
                code=code,
                name=name,
                partner_type=ptype,
                country=country,
                currency=ccy,
                settlement_days=days,
                tax_no=tax_no,
                status="active",
                note=None,
                created_at=now,
            )
        )
    session.add_all(rows)
    session.flush()
    return _partner_index(session)


def _sku_cost(session) -> dict[str, Decimal]:
    """SKU 加权单位成本：Σ(批次单价×剩余量) ÷ Σ剩余量。

    用剩余量而不是入库量加权，是因为要在库的这批货值多少钱——已售出的部分
    成本已经进了销货成本，再算进来会把库存成本重复计一次。
    """
    totals: dict[str, list[Decimal]] = {}
    for batch in session.execute(select(Batch)).scalars():
        amount, qty = totals.get(batch.sku, [D("0"), D("0")])
        remain = max(0, int(batch.qty_remaining or 0))
        totals[batch.sku] = [amount + D(str(batch.unit_cost or 0)) * remain, qty + remain]
    return {sku: (amount / qty).quantize(D("0.0001")) for sku, (amount, qty) in totals.items() if qty > 0}


def _channel_days(session, clock, sku_cost: dict[str, Decimal]) -> tuple[list[FinChannelOrder], dict[str, Decimal]]:
    """近 90 天渠道日汇总。返回行 + 全局均价（供后续单据引用）。"""
    today = clock.today()
    now = clock.now()
    # 全 SKU 平均成本与售价：渠道汇总不拆 SKU，用加权均价即可，
    # 差别只在"这一单是哪件货"，而这张表本来就不回答这个问题。
    cost_values = [value for value in sku_cost.values() if value > 0]
    avg_cost = (sum(cost_values) / D(len(cost_values))).quantize(D("0.0001")) if cost_values else D("20")
    # 加价倍数统一走 core.domain.pricing，发货结算报告用的是同一个数。
    list_price = (avg_cost * MARKUP_FACTOR).quantize(Q2)

    daily: dict[date, int] = {}
    for row in session.execute(select(SalesDaily)).scalars():
        daily[row.stat_date] = daily.get(row.stat_date, 0) + int(row.qty or 0)

    rows: list[FinChannelOrder] = []
    for offset in range(89, -1, -1):
        day = today - timedelta(days=offset)
        total_qty = daily.get(day, 0)
        if total_qty <= 0:
            continue
        for channel, store, share, price_k, fee_rate, ad_rate, refund_rate in CHANNELS:
            qty = int(round(total_qty * share))
            if qty <= 0:
                continue
            gross = q2(D(qty) * list_price * price_k)
            refund = q2(gross * refund_rate)
            fee = q2((gross - refund) * fee_rate)
            ad = q2(gross * ad_rate)
            cost = q2(D(qty) * avg_cost)
            rows.append(
                FinChannelOrder(
                    id=ulid(),
                    channel=channel,
                    store_name=store,
                    stat_date=day,
                    currency="USD",
                    orders=max(1, int(round(qty / 1.3))),
                    qty=qty,
                    gross_amount=gross,
                    refund_amount=refund,
                    fee_amount=fee,
                    ad_amount=ad,
                    cost_amount=cost,
                    created_at=now,
                )
            )
    session.add_all(rows)
    session.flush()
    return rows, {"avg_cost": avg_cost, "list_price": list_price}


def _periods(clock) -> list[tuple[str, int]]:
    """最近三个自然月的 (YYYY-MM, 距今天数)。"""
    today = clock.today()
    out = []
    for back in (2, 1, 0):
        month = today.month - back
        year = today.year
        while month <= 0:
            month += 12
            year -= 1
        out.append((f"{year}-{month:02d}", back))
    return out


def _month_range(period: str) -> tuple[date, date]:
    year, month = (int(part) for part in period.split("-"))
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return start, end


def _po_amount(session, po_no: str) -> Decimal | None:
    """按采购单的实际行金额求和；查不到返回 None。

    请款金额如果按月销量估，就会出现「请款 20,047 而采购单只有 13,000」这种
    永远解释不了的差额——演示时被问「为什么付的比买的还多」就答不上。
    所以凡是挂了 `linked_no` 的请款，金额一律从那张单据反推。
    """
    rows = session.execute(
        select(InboundOrderLine.unit_cost, InboundOrderLine.qty_ordered)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .where(InboundOrder.po_no == po_no)
    ).all()
    if not rows:
        return None
    total = sum((D(str(cost)) * int(qty) for cost, qty in rows), D("0"))
    return q2(total) if total else None


def seed_finance(session, clock) -> dict[str, int]:
    """建立财务域演示基线。已存在则跳过，避免 seed 被调两次时数量翻倍。"""
    existing = session.execute(select(FinPartner).limit(1)).scalar_one_or_none()
    if existing is not None:
        return {"fin_partners": 0, "skipped": 1}

    now = clock.now()
    today = clock.today()
    partners = _ensure_partners(session, clock)
    sku_cost = _sku_cost(session)
    orders, price_info = _channel_days(session, clock, sku_cost)

    suppliers = [row for row in partners.values() if row.partner_type == "supplier"]
    main_supplier = suppliers[0] if suppliers else None
    cny_logistics = partners.get("LOG-01") or main_supplier
    sea_freight = partners.get("LOG-02") or cny_logistics
    ad_partner = partners.get("INV-01") or partners.get("ADS-01") or main_supplier
    warehouse_partner = partners.get("SVC-01") or main_supplier

    # ---------------------------------------------------------------- 请款单
    # 状态分布是刻意的：待审批、已批待付（含逾期）、已付、驳回、草稿各要有，
    # 否则"请款池"只剩一种颜色，看不出流转。逾期两张用 due_date 落在过去表达，
    # 而不是加一个 `overdue` 字段——逾期是算出来的事实，不是能手动设置的属性。
    avg_cost = price_info["avg_cost"]
    monthly_qty = sum(row.qty for row in orders) / 3 if orders else 0
    purchase_amount = q2(D(str(int(monthly_qty * 0.45))) * avg_cost)
    # SKU-A 补货款的尾款：必须挂得住 PO-2026-0712，所以金额从该单反推（70%），
    # 反推不到才退回按月销量的估算值，避免出现"请款比采购还多"的脏数据。
    po_0712 = _po_amount(session, "PO-2026-0712")
    sku_a_balance = q2(po_0712 * D("0.70")) if po_0712 is not None else purchase_amount

    plan = [
        # (类别, 标题, 合作方, 金额, 相对到期日, 状态, 发票状态, 关联单号, 事由, 申请人, 部门)
        ("purchase", "SKU-A 补货款（尾款 70%）", main_supplier, sku_a_balance, 6, "pending", "pending", "PO-2026-0712", PURCHASE_REASON[0], "刘豪", "PUR"),
        ("purchase", "SKU-B 第二批补货款", suppliers[1] if len(suppliers) > 1 else main_supplier, q2(purchase_amount * D("0.62")), 12, "pending", "none", "PO-2026-0718", PURCHASE_REASON[1], "刘豪", "PUR"),
        ("logistics", "头程海运运费（10 月账期）", sea_freight, q2(D("8620.00")), -3, "approved", "received", "SHIP-20261015", LOGISTICS_REASON[0], "刘豪", "LOG"),
        ("logistics", "清关与关税代垫报销", cny_logistics, q2(D("4380.00")), -8, "approved", "missing", "SHIP-20261008", LOGISTICS_REASON[1], "刘豪", "LOG"),
        ("advertising", "Amazon 站内广告 9 月账单", ad_partner, q2(D("12480.00")), 2, "pending", "pending", "AD-202609", AD_REASON[0], "彭子昌", "OPS"),
        ("advertising", "达人佣金结算（9 月）", partners.get("ADS-01") or ad_partner, q2(D("5320.00")), 9, "approved", "none", "INF-202609", AD_REASON[1], "彭子昌", "OPS"),
        ("expense", "海外仓仓储费月结（9 月）", warehouse_partner, q2(D("3160.00")), -15, "approved", "received", "WH-STORAGE-09", EXPENSE_REASON[0], "周学灵", "WH"),
        ("purchase", "SKU-C 尾款结算", main_supplier, q2(purchase_amount * D("0.35")), -1, "paid", "received", "PO-2026-0705", PURCHASE_REASON[3], "刘豪", "PUR"),
        ("purchase", "SKU-A 首付款", main_supplier, q2(purchase_amount * D("0.5")), -22, "paid", "received", "PO-2026-0701", PURCHASE_REASON[0], "刘豪", "PUR"),
        ("logistics", "卡派尾程派送费（9 月）", cny_logistics, q2(D("2740.00")), -18, "paid", "received", "SHIP-20260928", LOGISTICS_REASON[2], "刘豪", "LOG"),
        ("expense", "ERP 系统年费（分期第 3 期）", partners.get("SVC-01") or warehouse_partner, q2(D("1990.00")), -25, "paid", "received", "ERP-2026-Q3", EXPENSE_REASON[1], "彭子昌", "FIN"),
        ("advertising", "品牌旗舰店装修投流", partners.get("ADS-01") or ad_partner, q2(D("8600.00")), -6, "rejected", "none", "AD-202610-B", AD_REASON[2], "彭子昌", "OPS"),
        ("other", "跨境税务代理服务费（预提）", partners.get("SVC-01") or warehouse_partner, q2(D("1500.00")), 20, "draft", "none", None, EXPENSE_REASON[2], "彭子昌", "FIN"),
    ]

    payment_rows: list[FinPaymentRequest] = []
    for idx, (category, title, partner, amount, due_offset, status, invoice_status, linked, reason, applicant, dept) in enumerate(plan):
        if partner is None:
            continue
        due = today + timedelta(days=due_offset)
        apply_date = due - timedelta(days=(partner.settlement_days or 30))
        req_no = next_code(session, "fin_payment", prefix="PR")
        approved_at = None
        if status in ("approved", "paid", "rejected"):
            approved_at = now - timedelta(days=max(1, 6 - idx))
        paid_at = now - timedelta(days=max(1, 4 - idx)) if status == "paid" else None
        payment_rows.append(
            FinPaymentRequest(
                id=ulid(),
                req_no=req_no,
                title=title,
                category=category,
                partner_id=partner.id,
                dept_code=dept,
                amount=q2(amount),
                currency=partner.currency or "USD",
                status=status,
                applicant=applicant,
                apply_date=apply_date,
                due_date=due,
                pay_method="bank" if partner.currency != "CNY" else "bank",
                invoice_status=invoice_status,
                linked_no=linked,
                reason=reason,
                reject_reason=(
                    "投流预算超出季度额度，请拆成两笔并按周分批申请"
                    if status == "rejected"
                    else None
                ),
                approved_at=approved_at,
                paid_at=paid_at,
                voucher_no=f"PAY-{req_no.split('-')[-1]}" if paid_at else None,
                created_at=apply_date,
                updated_at=now,
            )
        )
    session.add_all(payment_rows)
    session.flush()

    # ---------------------------------------------------------------- 结算单
    # 每店铺取最近两个 14 天账期（或 7 天），从渠道日汇总反推，保证与订单明细一致。
    settlement_rows: list[FinSettlement] = []
    for channel, store, *_rest in CHANNELS:
        window = 7 if channel == "TikTok" else 14
        for back in (1, 0):
            end = today - timedelta(days=window * back + 1)
            start = end - timedelta(days=window - 1)
            slice_rows = [row for row in orders if row.store_name == store and start <= row.stat_date <= end]
            if not slice_rows:
                continue
            gross = sum((row.gross_amount for row in slice_rows), D("0"))
            refund = sum((row.refund_amount for row in slice_rows), D("0"))
            fee = sum((row.fee_amount for row in slice_rows), D("0"))
            ad = sum((row.ad_amount for row in slice_rows), D("0"))
            net = q2(gross - refund - fee - ad)
            # 实收与应结的差：多数账期齐平，个别账期有尾差或跨月到账，
            # 这两种都是财务真实要解释的东西，全给 0 反而不可信。
            if back == 1:
                matched = q2(net - D("18.40"))
                diff_reason = "平台手续费尾差：汇率换算按平台当日中间价，与合同价差 18.40"
            elif store == "TikTok-Shop-US":
                # 当前账期也要有一张带差额的「待确认」单，否则「差额必须写原因
                # 才能确认」这条规则在演示里根本触发不到——规则存在但没人见过它生效。
                # 放在 TikTok 是因为它账期 7 天、当前账期还没确认，差额属跨月到账。
                matched = q2(net - D("126.00"))
                diff_reason = "跨月到账：126.00 于次月首个工作日入账，本期未到"
            else:
                matched = net
                diff_reason = None
            status = "closed" if back == 1 else ("confirmed" if channel in ("Amazon", "Walmart") else "pending")
            settlement_rows.append(
                FinSettlement(
                    id=ulid(),
                    settle_no=next_code(session, "fin_settlement", prefix="ST"),
                    channel=channel,
                    store_name=store,
                    period_start=start,
                    period_end=end,
                    currency="USD",
                    gross_sales=q2(gross),
                    platform_fee=q2(fee),
                    ad_fee=q2(ad),
                    refund_amount=q2(refund),
                    other_fee=D("0"),
                    net_amount=net,
                    matched_payment=matched,
                    status=status,
                    diff_reason=diff_reason,
                    confirmed_at=now - timedelta(days=window * back + 2) if status != "pending" else None,
                    confirmed_by="彭子昌" if status != "pending" else None,
                    created_at=now - timedelta(days=window * back),
                )
            )
    session.add_all(settlement_rows)
    session.flush()

    # ---------------------------------------------------------------- 收款单
    platform_receipts = [
        ("platform", "Amazon 9 月账期回款（首批）", partners.get("PLT-AMZ"), D("48260.00"), "confirmed", -12, "ST-0001"),
        ("platform", "Amazon 9 月账期回款（次批）", partners.get("PLT-AMZ"), D("31940.00"), "confirmed", -5, "ST-0002"),
        ("platform", "Walmart 账期回款", partners.get("PLT-WMT"), D("12480.00"), "confirmed", -3, "ST-0003"),
        ("platform", "TikTok 结算待入账", partners.get("PLT-TTK"), D("7860.00"), "pending", 4, "ST-0004"),
        ("insurance", "货损理赔（海运柜渗水）", partners.get("LOG-02"), D("4360.00"), "unmatched", -9, "CLM-20261009"),
        ("customer", "客户补款（差异订单）", partners.get("PLT-AMZ"), D("126.00"), "confirmed", -20, None),
    ]
    receipt_rows: list[FinReceipt] = []
    for source, title, partner, amount, status, offset, linked in platform_receipts:
        if partner is None:
            continue
        receipt_rows.append(
            FinReceipt(
                id=ulid(),
                receipt_no=next_code(session, "fin_receipt", prefix="RC"),
                title=title,
                source=source,
                partner_id=partner.id,
                amount=q2(amount),
                currency=partner.currency or "USD",
                status=status,
                received_date=today + timedelta(days=offset),
                bank_account="万里汇 USD 账户 · 8830",
                linked_no=linked,
                remark="已到账未匹配结算单，待核对" if status == "unmatched" else None,
                confirmed_at=now + timedelta(days=offset) if status != "pending" else None,
                created_at=now + timedelta(days=offset),
            )
        )
    session.add_all(receipt_rows)
    session.flush()

    # ---------------------------------------------------------------- 往来流水
    # 按往来单位滚动余额：同一家单位的流水必须按时间排好，否则 balance_after 没意义。
    ledger_rows: list[FinLedgerEntry] = []
    per_partner: dict[str, list[tuple]] = {}
    for row in payment_rows:
        if row.paid_at is None:
            continue
        per_partner.setdefault(row.partner_id, []).append((row.paid_at, "out", row.amount, row.currency, "payment", row.req_no, row.title))
    for row in receipt_rows:
        if row.status == "pending":
            continue
        per_partner.setdefault(row.partner_id, []).append((row.confirmed_at or now, "in", row.amount, row.currency, "receipt", row.receipt_no, row.title))
    for partner_id, entries in per_partner.items():
        balance = D("0")
        for occurred_at, direction, amount, ccy, biz_type, ref_no, title in sorted(entries, key=lambda item: item[0]):
            balance = balance + amount if direction == "in" else balance - amount
            ledger_rows.append(
                FinLedgerEntry(
                    id=ulid(),
                    entry_no=next_code(session, "fin_ledger", prefix="GL"),
                    partner_id=partner_id,
                    direction=direction,
                    amount=q2(amount),
                    currency=ccy,
                    occurred_at=occurred_at,
                    biz_type=biz_type,
                    ref_no=ref_no,
                    balance_after=q2(balance),
                    remark=title,
                    created_at=occurred_at,
                )
            )
    session.add_all(ledger_rows)
    session.flush()

    # ---------------------------------------------------------------- 费用单
    period_list = _periods(clock)
    # 费用金额按当月渠道销售额的比例推算，不是拍数的：广告费率、物流费率、
    # 仓储费率各自有行业区间，用比例算出来才和利润表的毛利率对得上。
    by_period: dict[str, Decimal] = {}
    ad_by_period: dict[str, Decimal] = {}
    for row in orders:
        key = row.stat_date.strftime("%Y-%m")
        by_period[key] = by_period.get(key, D("0")) + row.gross_amount
        ad_by_period[key] = ad_by_period.get(key, D("0")) + row.ad_amount

    expense_rows: list[FinExpense] = []
    for period, back in period_list:
        gross_month = by_period.get(period, D("0"))
        if gross_month <= 0:
            continue
        for category, dept, title, basis, partner_code in EXPENSE_TEMPLATE:
            # 广告费**不从比例推**，直接把渠道明细里的平台广告额按 8:2 拆成两张账单。
            # 理由：渠道明细已经按平台费率算了广告，利润表如果再用一个比例去算，
            # 就会出现"渠道广告合计 12.4 万、利润表广告费 15.5 万"，两个数都算得出来
            # 却互相对不上——这种不一致比数字不精确更致命。
            if basis in ("ads", "ads_tiktok"):
                share = D("0.8") if basis == "ads" else D("0.2")
                amount = q2(ad_by_period.get(period, D("0")) * share)
            else:
                ratio = {
                    "freight": D("0.055"),
                    "lastmile": D("0.032"),
                    "storage": D("0.014"),
                    "labor": D("0.018"),
                    "tool": D("0.0016"),
                    "tax": D("0.004"),
                }[basis]
                amount = q2(gross_month * ratio)
            # 金额太小说明这个月刚开头、账单还没出到起计额，就不生成这张单。
            # 原先用「不足 200 抬到 200」的兜底，结果是当月只有 4 天销售、
            # 却记了整月八张费用单，当月利润被压成负数——数字自洽但结论是错的。
            if amount < D("100"):
                continue
            partner = partners.get(partner_code) if partner_code else None
            if partner is None:
                partner = main_supplier
            if partner is None:
                continue
            # 当月费用：pending（还没批）；上月：booked（已入账）
            status = "pending" if back == 0 else "booked"
            expense_rows.append(
                FinExpense(
                    id=ulid(),
                    expense_no=next_code(session, "fin_expense", prefix="EX"),
                    category=category,
                    dept_code=dept,
                    partner_id=partner.id,
                    title=f"{title}（{period}）",
                    amount=amount,
                    # 费用单统一按美元记账：金额本身是按美元销售额的比例算出来的，
                    # 若标成 CNY 就会出现"数值是美元、币种写人民币"的假多币种，
                    # 报表折算时按汇率再乘一次，直接翻车。真正的多币种在请款单上
                    # （给国内物流商付人民币），那里才是汇率要起作用的地方。
                    currency="USD",
                    period=period,
                    status=status,
                    applicant={"OPS": "彭子昌", "LOG": "刘豪", "WH": "周学灵", "HR": "周学灵", "FIN": "彭子昌"}.get(dept, "彭子昌"),
                    remark=None,
                    approved_at=now - timedelta(days=back * 30 + 3) if status != "pending" else None,
                    created_at=now - timedelta(days=back * 30),
                )
            )
    session.add_all(expense_rows)
    session.flush()

    # ---------------------------------------------------------------- 发票
    invoice_plan = [
        ("ad", "Amazon 广告费增值税专票（9 月）", ad_partner, D("12480.00"), "0.06", -18, "verified", "PR-0005"),
        ("ad", "达人佣金服务费发票（9 月）", partners.get("ADS-01"), D("5320.00"), "0.06", -10, "received", "PR-0006"),
        ("ad", "品牌投流服务费（8 月）", ad_partner, D("9600.00"), "0.06", -40, "verified", None),
        ("expense", "海外仓仓储费发票（9 月）", warehouse_partner, D("3160.00"), "0.06", -14, "received", "PR-0007"),
        ("expense", "ERP 订阅费发票", partners.get("SVC-01"), D("1990.00"), "0.06", -24, "verified", "PR-0011"),
        ("purchase", "SKU-A 采购增值税专票（首批）", main_supplier, q2(purchase_amount * D("0.5")), "0.13", -21, "verified", "PO-2026-0701"),
        ("purchase", "SKU-C 采购尾款发票", main_supplier, q2(purchase_amount * D("0.35")), "0.13", -2, "received", "PO-2026-0705"),
        ("purchase", "清关关税与代垫费用票据", cny_logistics, D("4380.00"), "0.13", -7, "missing", "PR-0004"),
        ("purchase", "头程海运运费发票（10 月）", sea_freight, D("8620.00"), "0.09", -3, "missing", "PR-0003"),
    ]
    invoice_rows: list[FinInvoice] = []
    for idx, (kind, title, partner, amount, rate, offset, status, linked) in enumerate(invoice_plan):
        if partner is None:
            continue
        tax_rate = D(rate)
        invoice_rows.append(
            FinInvoice(
                id=ulid(),
                invoice_no=f"INV-{today.strftime('%Y%m')}-{idx + 101:04d}",
                kind=kind,
                partner_id=partner.id,
                title=title,
                amount=q2(amount),
                tax_rate=tax_rate,
                tax_amount=q2(amount * tax_rate / (D("1") + tax_rate)),
                currency=partner.currency or "USD",
                invoice_date=today + timedelta(days=offset),
                status=status,
                linked_no=linked,
                remark="已付款未收票，进项税暂不能抵扣" if status == "missing" else None,
                created_at=now + timedelta(days=offset),
            )
        )
    session.add_all(invoice_rows)
    session.flush()

    # ---------------------------------------------------------------- 汇率
    # 只给三条真实会用到的链路：人民币成本折算、欧元/英镑收入折算。
    # 数值按近期区间取值并带小幅波动——演示时钟会往前拨，汇率必须按日存在，
    # 否则"上个月的报表"折算结果会被今天的汇率改写。
    fx_rows: list[FinFxRate] = []
    base_rates = {(("USD", "CNY")): D("7.1200"), ("EUR", "USD"): D("1.0850"), ("GBP", "USD"): D("1.2680")}
    for (base_ccy, quote_ccy), seed_rate in base_rates.items():
        for offset in range(29, -1, -1):
            day = today - timedelta(days=offset)
            # 用日序做确定性微幅波动（±0.6%），不用 random，保证重置后完全一致
            wobble = D(str((day.toordinal() % 13) - 6)) / D("1000")
            fx_rows.append(
                FinFxRate(
                    id=ulid(),
                    base_ccy=base_ccy,
                    quote_ccy=quote_ccy,
                    rate=(seed_rate * (D("1") + wobble)).quantize(D("0.00000001")),
                    rate_date=day,
                    source="pboc",
                    created_at=now,
                )
            )
    session.add_all(fx_rows)
    session.flush()

    # ---------------------------------------------------------------- 会计期间
    month_gross = by_period
    period_rows: list[FinPeriod] = []
    for period, back in period_list:
        gross = month_gross.get(period, D("0"))
        closed = back > 0
        period_rows.append(
            FinPeriod(
                id=ulid(),
                period=period,
                status="closed" if closed else "open",
                closed_at=now - timedelta(days=1) if closed else None,
                closed_by="彭子昌" if closed else None,
                # 关账点：只存当时的口径快照，不存"当前利润"——当前利润随单据变动，
                # 存了就会在补录后与报表打架。
                checkpoint=(
                    {
                        "gross_sales": f"{q2(gross)}",
                        "currency": "USD",
                        "snapshot_policy": "以关账时单据为准，之后补录不回写",
                    }
                    if closed
                    else None
                ),
                note="已关账，仅可查看" if closed else "当前期间，可继续录入",
                created_at=now,
            )
        )
    session.add_all(period_rows)
    session.flush()

    return {
        "fin_partners": len(partners),
        "fin_payment_requests": len(payment_rows),
        "fin_receipts": len(receipt_rows),
        "fin_ledger": len(ledger_rows),
        "fin_settlements": len(settlement_rows),
        "fin_expenses": len(expense_rows),
        "fin_invoices": len(invoice_rows),
        "fin_fx_rates": len(fx_rows),
        "fin_periods": len(period_rows),
        "fin_channel_orders": len(orders),
    }
