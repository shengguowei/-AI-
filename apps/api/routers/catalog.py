"""商品主数据与选品：新品从「想不想做」到「能不能下单」。

三件事在这一个模块里接上，因为它们本来就是一条链上的三步：

1. **选品候选**（`sourcing_candidate`）——要不要做这个品、谁决定的、为什么放弃；
2. **商品建档**（`product_mapping`）——这个品在哪个店铺、哪个仓，ASIN 与 MSKU 是什么；
3. **首笔报价**（`supplier_quote`）——向谁买、多少钱、多久到。

**为什么建档必须带报价**：`POST /purchasing/orders` 的第一步就是找这个 SKU 的
「最近一次入库的供应商」，找不到直接 400「该 SKU 没有可用的供应商」。只建档不写报价，
就会造出一批"档案里有、采购下不了单"的 SKU——错误被推迟到采购员点下单那一刻才暴露，
而且没人知道该去找谁。所以这里把「建档」定义成 **SKU + 首笔报价** 两件事一起落，
并在界面上写明。

**为什么选品立项必须绑定已建档的 SKU**：`approved` 的含义是"这个品要做"，
但"要做"的下一个动作一定是下单，而下单需要一个能查到的 SKU。
允许 approved 却没有 SKU，等于让候选停在一个人人看着满意、实际推不动的状态。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import (
    Batch,
    InboundOrderLine,
    ProductMapping,
    SourcingCandidate,
    Supplier,
    SupplierLeadtime,
    SupplierQuote,
)
from core.db.sequence import next_code
from core.errors import duplicate, invalid_argument, not_found, state_conflict
from core.ids import ulid

router = APIRouter(
    prefix="/catalog",
    tags=["catalog"],
    dependencies=[Depends(require_any("purchase:read", "promotion:read"))],
)

MARKETPLACES = {"US": "美国", "EU": "欧洲", "JP": "日本"}
COMPETITION = {"low": "低", "mid": "中", "high": "高"}
SOURCING_STATUS = {"research": "调研中", "sampling": "打样中", "approved": "已立项", "dropped": "已放弃"}
SAMPLE_STATUS = {"pending": "未打样", "requested": "已索样", "received": "样品到手", "passed": "样品通过", "failed": "样品不合格"}
# 状态机只允许往前走，不允许回退：立项后再"退回调研"会让已经花掉的打样钱
# 和已经下过的单失去归属；真发现选错了品，正确做法是新建一个候选并放弃旧的。
SOURCING_FLOW: dict[str, set[str]] = {
    "research": {"sampling", "approved", "dropped"},
    "sampling": {"approved", "dropped"},
    "approved": set(),
    "dropped": set(),
}
MIN_REASON = 8
Z = Decimal("0")


class ProductCreate(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    title_cn: str = Field(min_length=1, max_length=200)
    marketplace: str = "US"
    warehouse_code: str = "WH-A"
    asin: str | None = None
    msku: str | None = None
    unit: str = "EA"
    box_qty: int = Field(default=50, ge=1, le=10000)
    # 首笔报价三件套：没有它们，新 SKU 在采购侧等于不存在。
    supplier_code: str
    unit_price: Decimal = Field(gt=Z)
    leadtime_days: int = Field(default=35, ge=1, le=365)
    currency: str = "USD"
    note: str | None = None


class SourcingCreate(BaseModel):
    title_cn: str = Field(min_length=2, max_length=120)
    category: str = Field(min_length=1, max_length=32)
    target_price: Decimal = Field(default=Z, ge=Z)
    est_cost: Decimal = Field(default=Z, ge=Z)
    supplier_code: str | None = None
    moq: int | None = Field(default=None, ge=1)
    competition: str = "mid"
    est_monthly_qty: int | None = Field(default=None, ge=0)
    target_market: str = "US"
    note: str | None = None


class SourcingPatch(BaseModel):
    status: str
    sku: str | None = None
    decision_reason: str | None = None
    sample_status: str | None = None
    supplier_code: str | None = None


def _money(value: Any) -> str | None:
    if value is None:
        return None
    return f"{Decimal(str(value)):.2f}"


def _supplier_map(session) -> dict[str, Supplier]:
    return {row.code: row for row in session.execute(select(Supplier)).scalars()}


def _last_quote(session, sku: str, today: date) -> SupplierQuote | None:
    """取该 SKU 当前最该被引用的那张报价：先按有效期，再按单价。

    为什么不是"最近录入的一张"：补录一张更贵的旧合同会把采购单价悄悄抬上去，
    而这张单并没有生效。有效期内取最低价，是唯一能让"档案里的价格"和
    "比价列里的最低价"对得上的口径。
    """
    rows = session.execute(
        select(SupplierQuote).where(
            SupplierQuote.sku == sku,
            SupplierQuote.valid_from <= today,
            (SupplierQuote.valid_to.is_(None)) | (SupplierQuote.valid_to >= today),
        )
    ).scalars()
    return min(rows, key=lambda row: (Decimal(str(row.unit_price)), row.quote_no), default=None)


def _next_free(session, model, field, *, name: str, prefix: str, width: int = 4) -> str:
    """取一个真正没被占用的单号。

    不能只信序列：种子数据里的号是脚本按自己的顺序写的，序列从 0 开始时
    第一次取号就会撞唯一键（财务补录已经踩过一次）。这里循环查重，
    宁可多一次查询，也不要让用户看到 500。
    """
    for _ in range(200):
        candidate = next_code(session, name, prefix=prefix, width=width)
        exists = session.execute(select(getattr(model, field)).where(getattr(model, field) == candidate)).first()
        if exists is None:
            return candidate
    raise invalid_argument("单号分配失败，请稍后重试")


def _batch_cost(session, sku: str) -> Decimal | None:
    """最近一次入库的批次成本。它是"已经付过的钱"，比报价更有约束力。"""
    row = session.execute(
        select(Batch.unit_cost).where(Batch.sku == sku).order_by(Batch.first_received_at.desc(), Batch.id.desc()).limit(1)
    ).first()
    if row is None or row[0] in (None, 0):
        return None
    return Decimal(str(row[0]))


def _product_view(session, row: ProductMapping, today: date, quote: SupplierQuote | None, po_count: int) -> dict:
    supplier = session.get(Supplier, quote.supplier_id) if quote is not None else None
    batch_cost = _batch_cost(session, row.sku)
    # 「能不能下单」的判定必须和采购侧一致：采购的兜底顺序是 批次成本 → 报价，
    # 所以这里任一存在就视为可下单。只看报价会把一批明明能下单的老 SKU 标成不可下单。
    if quote is not None:
        price, currency, basis = Decimal(str(quote.unit_price)), quote.currency, "quote"
    elif batch_cost is not None:
        price, currency, basis = batch_cost, "USD", "batch_cost"
    else:
        price, currency, basis = None, None, None
    return {
        "sku": row.sku,
        "asin": row.asin,
        "msku": row.msku,
        "marketplace": row.marketplace,
        "marketplace_label": MARKETPLACES.get(row.marketplace, row.marketplace),
        "warehouse_code": row.warehouse_code,
        "title_cn": row.title_cn,
        "unit": row.unit,
        "box_qty": row.box_qty,
        "status": row.status,
        "supplier": {"code": supplier.code if supplier else None, "name": supplier.name if supplier else None},
        "unit_price": _money(price),
        "currency": currency,
        "cost_basis": basis,
        "batch_cost": _money(batch_cost),
        "has_quote": quote is not None,
        "moq": supplier.moq if supplier else None,
        "leadtime_days": float(quote.leadtime_days) if quote and quote.leadtime_days is not None else None,
        "quote_no": quote.quote_no if quote else None,
        "quote_valid_to": quote.valid_to.isoformat() if quote and quote.valid_to else None,
        # 没有报价的 SKU 在采购侧是下不了单的，这个标记让界面能直接点出来，
        # 而不是等采购员撞 400 才发现。
        "purchasable": price is not None,
        "po_count": po_count,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/products")
def list_products(ctx: Ctx) -> dict:
    """SKU 档案清单。采购新建单的下拉也读这里——两处必须是同一份口径。"""
    today = ctx.clock.today()
    rows = session_rows = ctx.session.execute(select(ProductMapping).order_by(ProductMapping.sku)).scalars().all()
    counts = dict(
        ctx.session.execute(
            select(InboundOrderLine.sku, func.count(InboundOrderLine.id)).group_by(InboundOrderLine.sku)
        ).all()
    )
    items = [_product_view(ctx.session, row, today, _last_quote(ctx.session, row.sku, today), int(counts.get(row.sku, 0))) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "count": len(items),
                "without_quote": sum(1 for item in items if not item["has_quote"]),
                "not_purchasable": sum(1 for item in items if not item["purchasable"]),
                "skus": sorted({row.sku for row in session_rows}),
            },
        },
    )


@router.post("/products")
def create_product(ctx: Ctx, payload: ProductCreate) -> dict:
    """新品建档：SKU 档案 + 首笔报价一次落库。

    建档不是"往主数据里加一行"，而是**让这个 SKU 从今天起可以被采购**：
    没有供应商报价的 SKU，采购单创建会直接 400，仓库也永远等不到第一批货。
    """
    ctx.require_perm("catalog:write")
    sku = payload.sku.strip().upper()
    if not sku:
        raise invalid_argument("SKU 不能为空")
    if payload.marketplace not in MARKETPLACES:
        raise invalid_argument(f"站点必须是 {'/'.join(MARKETPLACES)} 之一", marketplace=payload.marketplace)

    exists = ctx.session.execute(
        select(ProductMapping).where(
            ProductMapping.sku == sku,
            ProductMapping.marketplace == payload.marketplace,
            ProductMapping.warehouse_code == payload.warehouse_code,
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise duplicate(
            f"{sku} 在 {payload.marketplace}/{payload.warehouse_code} 已建档，改档案请走商品维护",
            sku=sku,
            marketplace=payload.marketplace,
            warehouse_code=payload.warehouse_code,
        )

    supplier = ctx.session.execute(select(Supplier).where(Supplier.code == payload.supplier_code)).scalar_one_or_none()
    if supplier is None:
        raise invalid_argument("供应商不存在", supplier_code=payload.supplier_code)

    now = ctx.clock.now()
    today: date = ctx.clock.today()
    mapping = ProductMapping(
        id=ulid(),
        sku=sku,
        asin=payload.asin,
        msku=payload.msku,
        marketplace=payload.marketplace,
        warehouse_code=payload.warehouse_code,
        title_cn=payload.title_cn.strip(),
        unit=payload.unit,
        pack_qty=1,
        box_qty=payload.box_qty,
        status="active",
        created_at=now,
        updated_at=now,
    )
    ctx.session.add(mapping)

    quote_no = _next_free(ctx.session, SupplierQuote, "quote_no", name="supplier_quote", prefix="Q", width=4)
    quote = SupplierQuote(
        id=ulid(),
        quote_no=quote_no,
        supplier_id=supplier.id,
        sku=sku,
        currency=payload.currency,
        min_qty=0,
        unit_price=payload.unit_price,
        leadtime_days=Decimal(payload.leadtime_days),
        valid_from=today,
        # 首笔报价按一年有效期：新品报价通常是年度框架价，给一个明确的到期日，
        # 是为了让它到期后必须被重新确认，而不是永远"看不见地"生效。
        valid_to=today + timedelta(days=365),
        source="quote:new_product",
        created_at=now,
    )
    ctx.session.add(quote)

    ctx.session.add(
        SupplierLeadtime(
            id=ulid(),
            supplier_id=supplier.id,
            sku=sku,
            mean_days=Decimal(payload.leadtime_days),
            p90_days=Decimal(payload.leadtime_days) * Decimal("1.2"),
            source="quote",
            effective_from=today,
            created_at=now,
        )
    )
    ctx.session.flush()

    audit.record(
        ctx,
        "product_created",
        {
            "sku": sku,
            "title_cn": payload.title_cn,
            "marketplace": payload.marketplace,
            "warehouse_code": payload.warehouse_code,
            "supplier": supplier.code,
            "quote_no": quote_no,
            "unit_price": f"{payload.unit_price:.4f}",
            "leadtime_days": payload.leadtime_days,
            "note": payload.note,
        },
    )
    return respond(
        ctx,
        {
            **_product_view(ctx.session, mapping, today, quote, 0),
            "next": "商品已可下单：去采购管理点「新建采购单」，或让选品候选立项时绑定这个 SKU",
        },
    )


def _candidate_view(session, row: SourcingCandidate, supplier: Supplier | None, mapped: bool) -> dict:
    target = Decimal(str(row.target_price or 0))
    cost = Decimal(str(row.est_cost or 0))
    # 预估毛利率只在这里算一次：前端再算一遍，两边迟早对不上，
    # 而"这个品到底赚不赚钱"是最容易被追问的数字。
    margin = (target - cost) / target if target > 0 else None
    return {
        "candidate_no": row.candidate_no,
        "title_cn": row.title_cn,
        "category": row.category,
        "target_market": row.target_market,
        "target_price": _money(row.target_price),
        "est_cost": _money(row.est_cost),
        "currency": row.currency,
        "est_margin": f"{margin:.2%}" if margin is not None else None,
        "moq": row.moq,
        "supplier": {"code": supplier.code if supplier else None, "name": supplier.name if supplier else None},
        "competition": row.competition,
        "competition_label": COMPETITION.get(row.competition, row.competition),
        "est_monthly_qty": row.est_monthly_qty,
        "sample_status": row.sample_status,
        "sample_status_label": SAMPLE_STATUS.get(row.sample_status, row.sample_status),
        "status": row.status,
        "status_label": SOURCING_STATUS.get(row.status, row.status),
        "decision_reason": row.decision_reason,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "sku": row.sku,
        # 立项要求 SKU 已建档：这个标记让界面在点「立项」之前就能提示去建档。
        "sku_ready": bool(row.sku) and mapped,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/sourcing")
def list_sourcing(ctx: Ctx, status: str | None = None) -> dict:
    query = select(SourcingCandidate).order_by(SourcingCandidate.created_at.desc(), SourcingCandidate.id.desc())
    if status:
        if status not in SOURCING_STATUS:
            raise invalid_argument(f"状态必须是 {'/'.join(SOURCING_STATUS)} 之一", status=status)
        query = query.where(SourcingCandidate.status == status)
    rows = ctx.session.execute(query).scalars().all()
    suppliers = _supplier_map(ctx.session)
    by_id = {supplier.id: supplier for supplier in suppliers.values()}
    skus = {row.sku for row in rows if row.sku}
    mapped = (
        set(ctx.session.execute(select(ProductMapping.sku).where(ProductMapping.sku.in_(skus))).scalars())
        if skus
        else set()
    )
    items = [
        _candidate_view(ctx.session, row, by_id.get(row.supplier_id), bool(row.sku) and row.sku in mapped)
        for row in rows
    ]
    by_status = {key: 0 for key in SOURCING_STATUS}
    for row in rows:
        by_status[row.status] = by_status.get(row.status, 0) + 1
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "count": len(items),
                "by_status": by_status,
                "awaiting_build": sum(1 for item in items if item["status"] == "approved" and not item["sku_ready"]),
            },
        },
    )


@router.post("/sourcing")
def create_sourcing(ctx: Ctx, payload: SourcingCreate) -> dict:
    """新建选品候选。此刻只有市场判断，没有 SKU——这是 research 状态的全部含义。"""
    ctx.require_perm("catalog:write")
    supplier = None
    if payload.supplier_code:
        supplier = ctx.session.execute(
            select(Supplier).where(Supplier.code == payload.supplier_code)
        ).scalar_one_or_none()
        if supplier is None:
            raise invalid_argument("供应商不存在", supplier_code=payload.supplier_code)
    if payload.competition not in COMPETITION:
        raise invalid_argument(f"竞争度必须是 {'/'.join(COMPETITION)} 之一", competition=payload.competition)

    now = ctx.clock.now()
    candidate_no = _next_free(
        ctx.session, SourcingCandidate, "candidate_no", name="sourcing", prefix="SRC", width=4
    )
    row = SourcingCandidate(
        id=ulid(),
        candidate_no=candidate_no,
        title_cn=payload.title_cn.strip(),
        category=payload.category.strip(),
        target_market=payload.target_market,
        target_price=payload.target_price,
        est_cost=payload.est_cost,
        currency="USD",
        moq=payload.moq,
        supplier_id=supplier.id if supplier else None,
        competition=payload.competition,
        est_monthly_qty=payload.est_monthly_qty,
        sample_status="pending",
        status="research",
        created_at=now,
    )
    ctx.session.add(row)
    ctx.session.flush()
    audit.record(
        ctx,
        "sourcing_created",
        {
            "candidate_no": candidate_no,
            "title_cn": row.title_cn,
            "category": row.category,
            "target_price": _money(row.target_price),
            "est_cost": _money(row.est_cost),
            "supplier": supplier.code if supplier else None,
            "note": payload.note,
        },
    )
    return respond(ctx, _candidate_view(ctx.session, row, supplier, False))


@router.patch("/sourcing/{candidate_no}")
def patch_sourcing(ctx: Ctx, candidate_no: str, payload: SourcingPatch) -> dict:
    """推进或终结一个选品候选，并把"为什么"写进审计。

    三个状态各有各的硬条件，都是被现实逼出来的：
    - `sampling` 可以是"已在询价"，但供应商与报价得能对上，否则打样打完不知道跟谁买；
    - `approved` 必须绑定**已建档**的 SKU，否则立项完下不了单；
    - `dropped` 必须写原因 ≥ 8 字，否则半年后没人知道这个品为什么没做。
    """
    ctx.require_perm("catalog:write")
    row = ctx.session.execute(
        select(SourcingCandidate).where(SourcingCandidate.candidate_no == candidate_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("选品候选不存在", candidate_no=candidate_no)

    target = payload.status
    if target not in SOURCING_STATUS:
        raise invalid_argument(f"状态必须是 {'/'.join(SOURCING_STATUS)} 之一", status=target)
    if target == row.status:
        raise invalid_argument("状态没有变化", status=target)
    allowed = SOURCING_FLOW.get(row.status, set())
    if target not in allowed:
        raise state_conflict(
            f"{SOURCING_STATUS.get(row.status, row.status)}的候选不能直接变成{SOURCING_STATUS.get(target, target)}",
            from_status=row.status,
            to_status=target,
            allowed=sorted(allowed),
        )

    supplier = ctx.session.get(Supplier, row.supplier_id) if row.supplier_id else None
    if payload.supplier_code:
        supplier = ctx.session.execute(
            select(Supplier).where(Supplier.code == payload.supplier_code)
        ).scalar_one_or_none()
        if supplier is None:
            raise invalid_argument("供应商不存在", supplier_code=payload.supplier_code)
        row.supplier_id = supplier.id

    if payload.sample_status:
        if payload.sample_status not in SAMPLE_STATUS:
            raise invalid_argument(f"打样状态必须是 {'/'.join(SAMPLE_STATUS)} 之一", sample_status=payload.sample_status)
        row.sample_status = payload.sample_status

    if target == "approved":
        sku = (payload.sku or row.sku or "").strip().upper()
        if not sku:
            raise invalid_argument(
                "立项必须绑定 SKU：先去「商品档案」建档，再回来把候选挂到那个 SKU 上",
                candidate_no=candidate_no,
            )
        built = ctx.session.execute(
            select(ProductMapping).where(ProductMapping.sku == sku)
        ).scalars().first()
        if built is None:
            raise invalid_argument(
                f"{sku} 还没有建成商品档案，立项后采购无法下单；请先在「新品建档」里建这个 SKU",
                sku=sku,
            )
        row.sku = sku
        if supplier is None:
            raise invalid_argument("立项需要至少一个供应商：没有供应商的品，采购不知道向谁下单")
    if target == "dropped":
        reason = (payload.decision_reason or "").strip()
        if len(reason) < MIN_REASON:
            raise invalid_argument(
                f"放弃必须写清原因（至少 {MIN_REASON} 个字）：半年后被问「这个品为什么没做」，只有这段字能回答",
                min_length=MIN_REASON,
            )
        row.decision_reason = reason

    before = row.status
    row.status = target
    if target in {"approved", "dropped"}:
        row.decided_by = ctx.display_name or ctx.username or ctx.actor
        row.decided_at = ctx.clock.now()
    elif target == "sampling" and row.decided_by is None:
        row.decided_by = ctx.display_name or ctx.username or ctx.actor
        row.decided_at = ctx.clock.now()

    ctx.session.flush()
    mapped = bool(row.sku) and ctx.session.execute(
        select(ProductMapping.id).where(ProductMapping.sku == row.sku)
    ).first() is not None
    audit.record(
        ctx,
        "sourcing_decided",
        {
            "candidate_no": candidate_no,
            "title_cn": row.title_cn,
            "before": before,
            "after": target,
            "sku": row.sku,
            "supplier": supplier.code if supplier else None,
            "reason": payload.decision_reason,
            "sample_status": row.sample_status,
        },
    )
    return respond(
        ctx,
        {
            **_candidate_view(ctx.session, row, supplier, mapped),
            "next": "已立项：去采购管理「新建采购单」下第一批货"
            if target == "approved"
            else ("已放弃：记录会留在选品清单里，不会被删除" if target == "dropped" else "已进入打样：补齐供应商报价后即可立项"),
        },
    )
