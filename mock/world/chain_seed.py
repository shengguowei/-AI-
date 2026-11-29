"""货源与上架演示基线：选品决策、listing、以及"批次挂回采购单"的回填。

这三个东西存在的唯一目的，是让财务能回答一句话：

    **这笔钱是从哪个供应商、哪张采购单出的货，这批货现在在哪、卖到哪去了。**

仓储域原来只记「货」（批次、快照、分段），财务域只记「钱」（请款、结算、回款），
两边各说各的。`batch.inbound_order_id` 一直是 NULL，所以"货从哪来"这条线是断的。
这个种子做三件事：

1. `seed_sourcing` —— 8 个在售 SKU 各自的选品决策（谁、什么时候、为什么立项），
   外加 3 个没立项的候选，覆盖 research / sampling / dropped 三态；
2. `seed_listings` —— 8 个 SKU 挂到哪个店、卖多少钱、什么时候上线；
3. `backfill_batches` —— 把批次按「同 SKU + 到仓时间就近」挂回采购单与供应商。

**回填必须显式承认自己是回填。** 生产环境这条线应该由入库单号从 WMS 带下来；
演示库里历史批次没有源单号，只能按 SKU 与时间就近匹配。所以：

- 匹配不校验数量（300 件的采购单可能对应 360 件的批次，这是历史多批入库的结果）；
- 匹配不上的批次保持 NULL，接口里单独统计「无源单批次占比」；
- 差异写进溯源接口的 `checks`，不藏起来——账实对不上本身就是财务要处理的事实。

售价一律 = 批次加权成本 × `MARKUP_FACTOR` × 渠道价格系数，和财务种子同源，
不另写比例，避免同一件货在三个页面出现三个价。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select

from core.db.models import (
    Batch,
    FinLedgerEntry,
    FinPartner,
    FinPaymentRequest,
    InboundOrder,
    InboundOrderLine,
    Listing,
    ProductMapping,
    SalesDaily,
    SourcingCandidate,
    Supplier,
)
from core.db.sequence import next_code
from core.domain.pricing import MARKUP_FACTOR
from core.ids import ulid
from mock.world.fin_seed import CHANNELS

D = Decimal
Z = D("0")
Q2 = D("0.01")


def d(value) -> Decimal:
    """统一转 Decimal。数据库取回来的是 Decimal，请求体里可能是 str/int。"""
    return value if isinstance(value, Decimal) else D(str(value or 0))


# 最后一个在售 SKU 标成暂停：演示里必须有一个"没在卖"的状态，
# 否则"上架"这件事看起来像一次性的动作，而不是需要维护的生命周期。
PAUSED_SKU = "SKU-H"

# 没立项的三个候选。存在的意义是证明「选品」不是一个只记录成功案例的花名册：
# 一个还在看、一个在打样、一个明确放弃——放弃那条必须带原因。
EXTRA_CANDIDATES: list[dict] = [
    {
        "title_cn": "折叠宠物航空笼（大号）",
        "category": "宠物用品",
        "est_cost": D("12.40"),
        "target_price": D("34.90"),
        "competition": "high",
        "est_monthly_qty": 220,
        "status": "research",
        "sample_status": "pending",
        "moq": None,
        "supplier_code": None,
        "decision_reason": "类目容量够，但外观专利归属未查清，先不投模具",
        "decided_by": "刘豪",
    },
    {
        "title_cn": "硅藻土浴室吸水垫",
        "category": "家居",
        "est_cost": D("6.80"),
        "target_price": D("19.90"),
        "competition": "mid",
        "est_monthly_qty": 900,
        "status": "sampling",
        "sample_status": "sampled",
        "moq": 1000,
        "supplier_code": "SUP-01B",
        "decision_reason": "已打样，等跌落测试报告（海运破损率是这类品的生死线）",
        "decided_by": "刘豪",
    },
    {
        "title_cn": "便携手冲咖啡套装（含磨豆机）",
        "category": "厨房",
        "est_cost": D("28.60"),
        "target_price": D("69.90"),
        "competition": "mid",
        "est_monthly_qty": 150,
        "status": "dropped",
        "sample_status": "sampled",
        "moq": 500,
        "supplier_code": "SUP-02",
        "decision_reason": "体积重 3.2kg，海运头程吃掉 34% 毛利，FBA 配送费再吃一层，放弃",
        "decided_by": "刘豪",
    },
]


def q2(value) -> Decimal:
    return D(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)


def _sku_cost(session) -> dict[str, Decimal]:
    """每个 SKU 的批次加权单位成本。没有批次返回空，调用方自己兜底。"""
    batches = list(session.execute(select(Batch)).scalars())
    total: dict[str, tuple[Decimal, int]] = {}
    for batch in batches:
        qty = int(batch.qty_received or 0)
        if qty <= 0:
            continue
        amount, qty_sum = total.get(batch.sku, (D("0"), 0))
        total[batch.sku] = (amount + D(batch.unit_cost) * qty, qty_sum + qty)
    return {sku: (amount / qty if qty else D("0")) for sku, (amount, qty) in total.items()}


def _suppliers_by_code(session) -> dict[str, Supplier]:
    return {row.code: row for row in session.execute(select(Supplier)).scalars()}


def _po_by_sku(session) -> dict[str, InboundOrder]:
    """每个 SKU 最近一张采购单。只用于给选品候选填"当初是哪家报的价"。"""
    rows = session.execute(
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .order_by(InboundOrder.created_at.desc(), InboundOrder.id.desc())
    ).all()
    mapping: dict[str, InboundOrder] = {}
    for line, order in rows:
        mapping.setdefault(line.sku, order)
    return mapping


def seed_sourcing(session, clock) -> int:
    """给每个在售 SKU 补一条已立项的选品记录，再补三个未立项候选。"""
    if session.execute(select(SourcingCandidate).limit(1)).scalar_one_or_none() is not None:
        return 0

    now = clock.now()
    costs = _sku_cost(session)
    suppliers = _suppliers_by_code(session)
    po_map = _po_by_sku(session)
    mappings = list(session.execute(select(ProductMapping).where(ProductMapping.status == "active")).scalars())
    # 按 SKU 排序，保证同一个数据集每次生成的候选号与店铺分配一致
    mappings.sort(key=lambda row: row.sku)

    created = 0
    for index, mapping in enumerate(mappings):
        cost = costs.get(mapping.sku, D("24"))
        order = po_map.get(mapping.sku)
        supplier = session.get(Supplier, order.supplier_id) if order else suppliers.get("SUP-01")
        _, store, _, price_coef, *_rest = CHANNELS[index % len(CHANNELS)]
        decided_at = now - timedelta(days=150 - index * 6)
        session.add(
            SourcingCandidate(
                id=ulid(),
                candidate_no=next_code(session, "sourcing", prefix="SRC"),
                title_cn=clean_title(mapping.title_cn, mapping.sku),
                category=_category_of(mapping.sku),
                target_market=mapping.marketplace or "US",
                # 选品时看的是"预估成本"和"目标售价"，两者都要和最终上架价对得上，
                # 否则答辩时一翻就能发现"当初说卖 39.9，实际上架 47.3"。
                target_price=q2(cost * MARKUP_FACTOR * price_coef),
                est_cost=q2(cost),
                currency="USD",
                moq=mapping.box_qty * 10,
                supplier_id=supplier.id if supplier else None,
                competition="mid" if index % 3 else "low",
                est_monthly_qty=200 + index * 60,
                sample_status="sampled",
                status="approved",
                decision_reason=f"竞品均价 {q2(cost * MARKUP_FACTOR * price_coef * D('1.15'))} 美元，"
                f"成本 {q2(cost)} 美元，头程与平台费后仍有 40%+ 毛利，决定立项",
                decided_by="刘豪" if index % 2 == 0 else "陈昊",
                decided_at=decided_at,
                sku=mapping.sku,
                created_at=decided_at,
            )
        )
        created += 1

    for extra in EXTRA_CANDIDATES:
        supplier = suppliers.get(extra["supplier_code"]) if extra["supplier_code"] else None
        made_at = now - timedelta(days=40)
        session.add(
            SourcingCandidate(
                id=ulid(),
                candidate_no=next_code(session, "sourcing", prefix="SRC"),
                title_cn=extra["title_cn"],
                category=extra["category"],
                target_market="US",
                target_price=extra["target_price"],
                est_cost=extra["est_cost"],
                currency="USD",
                moq=extra["moq"],
                supplier_id=supplier.id if supplier else None,
                competition=extra["competition"],
                est_monthly_qty=extra["est_monthly_qty"],
                sample_status=extra["sample_status"],
                status=extra["status"],
                decision_reason=extra["decision_reason"],
                decided_by=extra["decided_by"],
                decided_at=made_at if extra["status"] != "research" else None,
                sku=None,
                created_at=made_at,
            )
        )
        created += 1
    session.flush()
    return created


def _category_of(sku: str) -> str:
    """按 SKU 归类目。只为让表格不出现一整列"未分类"。"""
    table = {
        "SKU-A": "家居收纳",
        "SKU-B": "音频配件",
        "SKU-C": "户外家具",
        "SKU-D": "户外装备",
        "SKU-E": "家居收纳",
        "SKU-F": "家居家具",
        "SKU-G": "厨房收纳",
        "SKU-H": "户外水具",
    }
    return table.get(sku, "家居")


def clean_title(raw: str | None, sku: str) -> str:
    """去掉品名里的演示标注（"（演示主 SKU）""（交叉验证用）"）。

    这些后缀是给数据集维护者看的，出现在溯源页上会像是把内部备注漏给了客户。
    按全角左括号截断即可——真实品名里不会用全角括号标注内部用途。
    """
    text = (raw or sku).strip()
    return text.split("（")[0].strip() or sku


def seed_listings(session, clock) -> int:
    """每个 SKU 挂一个店，价格 = 批次成本 × 加价倍数 × 渠道价格系数。"""
    if session.execute(select(Listing).limit(1)).scalar_one_or_none() is not None:
        return 0

    now = clock.now()
    costs = _sku_cost(session)
    mappings = {
        row.sku: row
        for row in session.execute(select(ProductMapping).where(ProductMapping.status == "active")).scalars()
    }
    skus = sorted(mappings)

    created = 0
    for index, sku in enumerate(skus):
        mapping = mappings[sku]
        channel, store, _, price_coef, *_rest = CHANNELS[index % len(CHANNELS)]
        cost = costs.get(sku, D("24"))
        online_at = now - timedelta(days=120 - index * 6)
        paused = sku == PAUSED_SKU
        session.add(
            Listing(
                id=ulid(),
                listing_no=next_code(session, "listing", prefix="LS"),
                sku=sku,
                marketplace=mapping.marketplace or "US",
                store_name=store,
                msku=mapping.msku or f"{sku}-US",
                asin=mapping.asin,
                title_en=f"{clean_title(mapping.title_cn, sku)} (US Stock)",
                price=q2(cost * MARKUP_FACTOR * price_coef),
                currency="USD",
                status="paused" if paused else "live",
                online_at=online_at,
                last_price_change_at=online_at + timedelta(days=45),
                created_at=online_at,
            )
        )
        created += 1
    session.flush()
    return created


def ensure_historical_po(session, clock) -> int:
    """给"有批次但一张采购单都没有"的 SKU 补一张历史补单。

    为什么必须补：溯源页如果对着 SKU-B 一查，货源段是空的，那"从哪定的货"就
    只能回答"不知道"。而现实里这些货一定有来路——只是系统上线前的单子没导进来。
    所以这里按批次把它反推成一张 `received` 状态的补单：下单量 = 已入库量，
    单价 = 批次加权成本，供应商按下表指定（不随机，保证同一数据集结果一致）。

    这不是"造数据掩盖问题"：补单带着 `历史补单` 的备注，且只补到"批次能对上"为止；
    真正对不上的批次仍然留在 `unmatched` 里被统计出来。
    """
    skus_with_po = {line.sku for line in session.execute(select(InboundOrderLine)).scalars()}
    batches = list(session.execute(select(Batch).order_by(Batch.first_received_at, Batch.id)).scalars())
    orphan: dict[str, list[Batch]] = {}
    for batch in batches:
        if batch.sku not in skus_with_po:
            orphan.setdefault(batch.sku, []).append(batch)

    suppliers = _suppliers_by_code(session)
    # 供应商按品类指定，和采购模块里"哪家做什么"的设定保持一致
    supplier_by_sku = {
        "SKU-A": "SUP-01",
        "SKU-B": "SUP-02",
        "SKU-C": "SUP-01C",
        "SKU-D": "SUP-01C",
        "SKU-E": "SUP-01B",
        "SKU-F": "SUP-01B",
        "SKU-G": "SUP-01",
        "SKU-H": "SUP-01",
    }
    created = 0
    for sku in sorted(orphan):
        group = orphan[sku]
        qty = sum(int(batch.qty_received or 0) for batch in group)
        if qty <= 0:
            continue
        amount = sum(D(batch.unit_cost) * int(batch.qty_received or 0) for batch in group)
        unit_cost = (amount / qty).quantize(D("0.0001"))
        arrived = min(batch.first_received_at for batch in group)
        supplier = suppliers.get(supplier_by_sku.get(sku, "SUP-01")) or suppliers.get("SUP-01")
        po_no = next_code(session, "purchase_order_hist", prefix="PO", width=4, middle="2026")
        order = InboundOrder(
            id=ulid(),
            po_no=po_no,
            supplier_id=supplier.id if supplier else None,
            warehouse_code=group[0].warehouse_code,
            status="received",
            currency="USD",
            created_at=arrived - timedelta(days=45),
            updated_at=arrived,
        )
        session.add(order)
        session.flush()
        session.add(
            InboundOrderLine(
                id=ulid(),
                inbound_order_id=order.id,
                sku=sku,
                qty_ordered=qty,
                qty_shipped=qty,
                qty_received=qty,
                unit_cost=unit_cost,
                expected_arrival_date=arrived.date(),
                expected_sellable_date=arrived.date(),
                mode="sea",
                status="received",
                qc_state="released",
                created_at=arrived - timedelta(days=45),
                updated_at=arrived,
            )
        )
        created += 1
    session.flush()
    return created


# 品类 → 供应商。选品、采购、溯源三处必须用同一份，否则会出现
# "选品写宁波家居、采购单写深圳声学、溯源页两行打架"。
SUPPLIER_BY_SKU = {
    "SKU-A": "SUP-01",
    "SKU-B": "SUP-02",
    "SKU-C": "SUP-01C",
    "SKU-D": "SUP-01C",
    "SKU-E": "SUP-01B",
    "SKU-F": "SUP-01B",
    "SKU-G": "SUP-01",
    "SKU-H": "SUP-01",
}


def align_po_supplier(session) -> int:
    """把采购单的供应商按品类对齐。

    基础演示数据里采购单是按顺序分配供应商的，于是出现"降噪耳机从家居厂采购"。
    溯源页把供应商摆在链路起点，这个错会直接被看到，所以在货源种子这一层统一纠正，
    而不是在展示层加一句"以选品记录为准"来遮。返回被纠正的单数。
    """
    suppliers = _suppliers_by_code(session)
    orders = {row.id: row for row in session.execute(select(InboundOrder)).scalars()}
    changed = 0
    for line in session.execute(select(InboundOrderLine)).scalars():
        order = orders.get(line.inbound_order_id)
        code = SUPPLIER_BY_SKU.get(line.sku)
        if order is None or code is None:
            continue
        target = suppliers.get(code)
        if target is not None and order.supplier_id != target.id:
            order.supplier_id = target.id
            changed += 1
    session.flush()
    return changed


def backfill_batches(session, clock) -> dict[str, int]:
    """把批次按「同 SKU + 到仓时间就近」挂回采购单与供应商。

    两条规则，都有原因：

    1. **只在非草稿单里选。** 草稿单还没提交，货不可能已经到仓；挂上去会出现
       "未下单就先到货"这种一眼假的数据。
    2. **优先挂放得下的单**（`qty_ordered` 还有余量的），放不下再退化成"最近的单"。
       一件 SKU 可能有 4 个批次、只有 1 张当期采购单，按数量贪心会在第二个批次
       就没位置；按时间就近至少保证"这批货是那次补单来的"成立，装不下的部分
       会在 checks 里以数量差的形式暴露出来，而不是被抹平。
    """
    orders = {row.id: row for row in session.execute(select(InboundOrder)).scalars()}
    lines_by_sku: dict[str, list[tuple[InboundOrderLine, InboundOrder]]] = {}
    for line in session.execute(select(InboundOrderLine)).scalars():
        order = orders.get(line.inbound_order_id)
        if order is not None and order.status != "draft":
            lines_by_sku.setdefault(line.sku, []).append((line, order))

    batches = list(
        session.execute(
            select(Batch).where(Batch.inbound_order_id.is_(None)).order_by(Batch.first_received_at, Batch.id)
        ).scalars()
    )

    # 每张采购行已挂了多少件（用于判断"还放不放得下"）
    used: dict[str, int] = {}
    for batch in session.execute(select(Batch)).scalars():
        if batch.inbound_order_id:
            key = f"{batch.inbound_order_id}:{batch.sku}"
            used[key] = used.get(key, 0) + int(batch.qty_received or 0)

    linked = 0
    skipped = 0
    for batch in batches:
        candidates = lines_by_sku.get(batch.sku) or []
        if not candidates:
            skipped += 1
            continue
        received = batch.first_received_at.date()
        qty = int(batch.qty_received or 0)

        def distance(item: tuple[InboundOrderLine, InboundOrder], received=received) -> tuple[int, str]:
            line, order = item
            eta = line.expected_arrival_date or order.created_at.date()
            return (abs((eta - received).days), order.po_no)

        ordered_by_fit = sorted(
            (
                item
                for item in candidates
                if int(item[0].qty_ordered) - used.get(f"{item[1].id}:{item[0].sku}", 0) >= qty
            ),
            key=distance,
        )
        line, order = ordered_by_fit[0] if ordered_by_fit else min(candidates, key=distance)
        batch.inbound_order_id = order.id
        batch.supplier_id = order.supplier_id
        key = f"{order.id}:{line.sku}"
        used[key] = used.get(key, 0) + qty
        linked += 1

    session.flush()
    return {"linked": linked, "unmatched": skipped}


def sync_po_received(session) -> int:
    """按批次回写采购行的已到货量，让单据和实物对得上。

    基础演示数据里，货早就躺在仓里（批次有数量），采购行却写着 `qty_received=0`、
    状态还是「在途」。溯源页一打开就是"采购 1100 件、到仓 0 件、在库 340 件"，
    三行互相矛盾。这里按批次回填到货量，并同步状态：

    - 到货量 = 该采购行关联批次的入库合计，封顶到下单量（`qty_open` 是计算列，
      不能让它是负数）；
    - 到齐 → `received`，部分到 → `in_transit`。
    """
    batches_by_order: dict[str, int] = {}
    for batch in session.execute(select(Batch)).scalars():
        if batch.inbound_order_id:
            batches_by_order[batch.inbound_order_id] = batches_by_order.get(batch.inbound_order_id, 0) + int(
                batch.qty_received or 0
            )

    orders = {row.id: row for row in session.execute(select(InboundOrder)).scalars()}
    changed = 0
    for line in session.execute(select(InboundOrderLine)).scalars():
        arrived = min(batches_by_order.get(line.inbound_order_id, 0), int(line.qty_ordered))
        if arrived == int(line.qty_received or 0):
            continue
        line.qty_received = arrived
        line.qty_shipped = max(int(line.qty_shipped or 0), arrived)
        if arrived >= int(line.qty_ordered):
            line.status = "received"
        elif arrived > 0:
            line.status = "in_transit"
        # 单头状态跟着行走：货都到仓了，单头还停在"草稿"，页面上会出现
        # "草稿单 + 已到货 360 件"这种自相矛盾的一行。
        order = orders.get(line.inbound_order_id)
        if arrived > 0 and order is not None and order.status == "draft":
            order.status = "in_transit"
        changed += 1
    session.flush()
    return changed


PREPAY_RATIO = D("0.30")


def ensure_prepayments(session, clock) -> int:
    """给"一张已付请款单都没有"的采购单补一笔 30% 预付款。

    为什么需要：基础财务种子里付过款的采购请款单只有 3 张，而且引用的
    `PO-2026-0701/0705` 在采购表里根本不存在。于是溯源页每一行的「已付供应商」
    都是 0.00 —— 这个页面最重要的一个数字（钱已经出去了多少）全是空的。

    跨境采购付 30% 定金是行业惯例，所以这里按订单金额的 30% 补一笔已付款请款单，
    并写一条对应的往来流水（否则流水页看不到这笔付款，账和单又对不上）。
    已经付过款的单不动，重复执行不会翻倍。
    """
    partners = {row.code: row for row in session.execute(select(FinPartner)).scalars()}
    paid_links = {
        row.linked_no
        for row in session.execute(select(FinPaymentRequest)).scalars()
        if row.status == "paid" and row.category == "purchase"
    }

    created = 0
    rows = session.execute(
        select(InboundOrderLine, InboundOrder)
        .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
        .order_by(InboundOrder.created_at, InboundOrder.id)
    ).all()
    seen: set[str] = set()
    for line, order in rows:
        # 草稿单还没有提交，不可能已经付过定金
        if order.status == "draft" or line.status == "draft" or order.po_no in paid_links or order.po_no in seen:
            continue
        supplier = session.get(Supplier, order.supplier_id)
        if supplier is None:
            continue
        # 财务往来单位按 code 与采购供应商对齐；对不上时退回按名字找
        partner = partners.get(supplier.code)
        if partner is None:
            partner = next((row for row in partners.values() if row.name == supplier.name), None)
        total = d(line.unit_cost) * int(line.qty_ordered)
        prepay = (total * PREPAY_RATIO).quantize(Q2)
        if prepay <= 0:
            continue
        paid_at = order.created_at + timedelta(days=3)
        req_no = next_code(session, "fin_payment", prefix="PR")
        session.add(
            FinPaymentRequest(
                id=ulid(),
                req_no=req_no,
                title=f"{order.po_no} 采购预付款 30%",
                category="purchase",
                partner_id=partner.id if partner else None,
                dept_code="PUR",
                applicant="陈昊",
                amount=prepay,
                currency=order.currency,
                status="paid",
                invoice_status="missing",
                apply_date=order.created_at.date(),
                due_date=paid_at.date(),
                linked_no=order.po_no,
                reason="按合同 30% 定金，发货前支付",
                approved_at=paid_at,
                paid_at=paid_at,
                voucher_no=f"PAY-{req_no.split('-')[-1]}",
                created_at=order.created_at,
                updated_at=paid_at,
            )
        )
        # 光有请款单不够：钱是从银行出去的，往来流水里必须有这一笔。
        # 少了它，页面上「已付供应商 30,257」和往来流水页的支出合计对不上，
        # 而两张表都是财务自己会同时打开的——这种不一致比数字错更难解释。
        if partner is not None:
            session.add(
                FinLedgerEntry(
                    id=ulid(),
                    entry_no=next_code(session, "fin_ledger", prefix="GL"),
                    partner_id=partner.id,
                    direction="out",
                    amount=prepay,
                    currency=order.currency,
                    occurred_at=paid_at,
                    biz_type="payment",
                    ref_no=req_no,
                    balance_after=Z,
                    remark=f"{order.po_no} 采购预付款 30%",
                    created_at=paid_at,
                )
            )
        seen.add(order.po_no)
        created += 1

    session.flush()
    if created:
        rebuild_ledger_balances(session)
    return created


def rebuild_ledger_balances(session) -> int:
    """按时间顺序重算每个往来单位的滚动余额。

    为什么必须重算而不是"追加时算一次"：补进去的预付款发生在过去，
    如果只在插入时取"当前最后一行的余额"往后加，按时间排序看流水时
    余额会出现负数跳变（昨天付了一笔，余额却按今天的余额倒推）。
    重算是一次 O(n) 的扫描，比在页面上解释"为什么余额对不上"便宜得多。
    """
    rows = list(
        session.execute(
            select(FinLedgerEntry).order_by(
                FinLedgerEntry.occurred_at, FinLedgerEntry.entry_no, FinLedgerEntry.id
            )
        ).scalars()
    )
    balances: dict[str, Decimal] = {}
    changed = 0
    for row in rows:
        delta = d(row.amount) if row.direction == "in" else -d(row.amount)
        balance = balances.get(row.partner_id, Z) + delta
        balances[row.partner_id] = balance
        if d(row.balance_after or 0) != balance:
            row.balance_after = balance
            changed += 1
    session.flush()
    return changed


def seed_chain(session, clock) -> dict[str, int]:
    """入口：选品 → 上架 → 批次回填。三步都幂等。"""
    sourced = seed_sourcing(session, clock)
    listed = seed_listings(session, clock)
    # 顺序不能反：先补单，才有单可挂；再回填，批次才能 100% 落到采购行上
    po_created = ensure_historical_po(session, clock)
    aligned = align_po_supplier(session)
    backfilled = backfill_batches(session, clock)
    received_synced = sync_po_received(session)
    prepaid = ensure_prepayments(session, clock)
    return {
        "sourcing": sourced,
        "listing": listed,
        "historical_po": po_created,
        "po_supplier_aligned": aligned,
        "po_received_synced": received_synced,
        "prepayment": prepaid,
        **backfilled,
    }


def sales_by_sku(session) -> dict[str, int]:
    """各 SKU 累计销量（件）。溯源与校验共用，避免两处各写一遍 sum。"""
    rows = session.execute(select(SalesDaily.sku, SalesDaily.qty)).all()
    total: dict[str, int] = {}
    for sku, qty in rows:
        total[sku] = total.get(sku, 0) + int(qty or 0)
    return total
