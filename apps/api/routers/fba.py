"""FBA 板块：发往亚马逊运营中心的货件，在国内平台里管到底。

## 这个模块存在的理由

货是发到海外 FBA 仓（亚马逊运营中心，FC）卖的，但团队在国内。现实约束有三条，
每一条都直接决定接口长什么样：

1. **亚马逊侧数据靠"抄"回来，不是"流"进来。** 一线运营登不上/不便登卖家后台，
   日常动作是"去后台看一眼，回来把数字录进我们系统"。所以每个写接口都要能
   记清来源与采集时间，每个读接口都要能回答"这个数字是什么时候看回来的"。
2. **接收差异必须本地算、本地倒计时。** 亚马逊不会提醒"你还有 12 天可以索赔"，
   窗口一过钱就永久没了。所以差异不是行上的一个数字，而是一张有截止日的工单。
3. **没填就不能往下走。** 没有提单号点"已发出"、没有回传数点"已接收"，
   会让在途件数、差异、索赔三张报表同时失真——失真的报表比空报表更危险。

## 与 `logistics` 模块的分工

`logistics` 管的是**发往自有仓**的采购在途（收货方是我们，收货数我们说了算）；
这里管的是**发往亚马逊**的货件（收货方是平台，收货数对方说了算，少了要索赔）。
两者共用"头程运输"这件事，但后续动作完全不同，所以分表分页，不强行合并。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, select

from apps.api import audit
from apps.api.deps import Ctx, StoreQ, require_any
from apps.api.envelope import respond
from core.db.models import (
    FbaClaim,
    FbaInventory,
    FbaShipment,
    FbaShipmentLine,
    ProductMapping,
)
from core.db.sequence import next_code
from core.errors import invalid_argument, not_found, state_conflict
from core.ids import ulid

router = APIRouter(prefix="/fba", tags=["fba"], dependencies=[Depends(require_any("fba:read"))])

STATUS_LABELS = {
    "draft": "草稿",
    "packed": "已装箱",
    "booked": "已订舱",
    "in_transit": "在途",
    "customs": "清关中",
    "received": "已入仓",
    "closed": "已完结",
    "cancelled": "已取消",
}

MODE_LABELS = {"sea": "海运", "air": "空运", "express": "快递"}

SOURCE_LABELS = {"manual": "手工录入", "import": "表格导入", "api": "接口同步"}

# 单向状态机。`customs` 可跳过：空运/快递直飞不单独报清关，允许 in_transit → received。
STATUS_FLOW: dict[str, tuple[str, ...]] = {
    "draft": ("packed", "cancelled"),
    "packed": ("booked", "cancelled"),
    "booked": ("in_transit", "cancelled"),
    "in_transit": ("customs", "received"),
    "customs": ("received",),
    "received": ("closed",),
    "closed": (),
    "cancelled": (),
}

# 索赔窗口：亚马逊入库差异默认按 270 天（约 9 个月）计。写在常量里、落到工单行上，
# 政策变了历史工单不改口——它记录的是"当时按多少天算的"。
CLAIM_WINDOW_DAYS = 270
# 临期提醒阈值：只剩 30 天还没提交，基本等于要来不及了（补证据、走审批都要时间）。
CLAIM_URGENT_DAYS = 30
# 超过这个天数没从平台"看回来"，这条记录的接收数/状态就不该再被拿来做判断。
STALE_SYNC_DAYS = 7
# FBA 库存快照超过 3 天没更新，滞销与补货判断都会失真。
STALE_INVENTORY_DAYS = 3
# 长库龄占比超过这个比例判为滞销候选（长期仓储费从 181 天起跳，271 天开始肉疼）。
AGED_ALERT_RATIO = 0.25


def _f(value: Decimal | float | int | None) -> float:
    return round(float(value or 0), 4)


def _days_between(later: date, earlier: date | None) -> int | None:
    if earlier is None:
        return None
    return (later - earlier).days


class LineIn(BaseModel):
    sku: str
    qty_planned: int = Field(gt=0, description="计划发运数量")
    qty_shipped: int = Field(0, ge=0, description="实际装箱数量")
    box_count: int = Field(0, ge=0, description="该 SKU 占用箱数")


class CreateRequest(BaseModel):
    store_name: str = Field(min_length=1, max_length=64)
    marketplace: str = Field("US", max_length=8)
    fulfillment_center: str = Field(min_length=2, max_length=16, description="亚马逊运营中心代码，如 ONT8")
    destination_country: str | None = Field(None, max_length=8)
    mode: str = Field("sea", description="sea / air / express")
    forwarder: str | None = Field(None, max_length=64)
    platform_shipment_id: str | None = Field(None, max_length=32)
    etd: date | None = None
    eta: date | None = None
    note: str = ""
    lines: list[LineIn] = Field(default_factory=list)


class LineUpdate(BaseModel):
    sku: str
    qty_planned: int | None = Field(None, gt=0)
    qty_shipped: int | None = Field(None, ge=0)
    box_count: int | None = Field(None, ge=0)


class LinesUpdateRequest(BaseModel):
    lines: list[LineUpdate] = Field(min_length=1)


class TransitionRequest(BaseModel):
    target: str
    reason: str = ""
    # 允许在流转时顺手补齐缺失的字段——现实里"订舱了才拿到货代和 ETD"就是这样。
    forwarder: str | None = None
    tracking_no: str | None = None
    container_no: str | None = None
    platform_shipment_id: str | None = None
    etd: date | None = None
    eta: date | None = None
    atd: date | None = None
    ata: date | None = None
    box_count: int | None = Field(None, ge=0)
    weight_kg: float | None = Field(None, ge=0)
    volume_cbm: float | None = Field(None, ge=0)
    first_leg_cost_usd: float | None = Field(None, ge=0)
    duty_cost_usd: float | None = Field(None, ge=0)
    inbound_config_fee_usd: float | None = Field(None, ge=0)


class SyncLine(BaseModel):
    sku: str
    qty_received: int = Field(ge=0, description="亚马逊回传的接收数量")
    qty_damaged: int = Field(0, ge=0, description="其中判定为破损不可售的数量")


class SyncRequest(BaseModel):
    """把"在卖家后台看到的结果"登记回本地。

    这是本模块最核心的一个写接口：国内团队能做的只有这件事——**看回来、录进来**。
    它同时做四件事：回填平台货件号/FC、重算接收数、按实发-实收生成差异、给每个差异
    开一张带截止日的索赔工单。
    """

    platform_shipment_id: str | None = Field(None, max_length=32)
    fulfillment_center: str | None = Field(None, max_length=16)
    ata: date | None = Field(None, description="实际到仓日；不给则按今天")
    lines: list[SyncLine] = Field(min_length=1)
    evidence: list[str] = Field(default_factory=list, description="装箱单/签收单/照片，索赔要用")
    note: str = ""


class ClaimSubmitRequest(BaseModel):
    evidence: list[str] = Field(min_length=1, description="索赔证据清单，空着提交基本必被驳回")
    note: str = ""


class ClaimResolveRequest(BaseModel):
    result: str = Field(description="accepted / rejected")
    amount_usd: float = Field(0, ge=0)
    note: str = ""


def _get_shipment(ctx: Ctx, shipment_id: str) -> FbaShipment:
    row = ctx.session.get(FbaShipment, shipment_id)
    if row is None:
        raise not_found("FBA 货件", shipment_id)
    return row


def _lines_of(session, shipment_id: str) -> list[FbaShipmentLine]:
    return list(
        session.execute(
            select(FbaShipmentLine)
            .where(FbaShipmentLine.shipment_id == shipment_id)
            .order_by(FbaShipmentLine.sku)
        ).scalars()
    )


def _recount(shipment: FbaShipment, lines: list[FbaShipmentLine]) -> None:
    """按行明细重算汇总列。状态每变一次就重算一次，避免冗余列与明细长期漂移。"""
    shipment.qty_shipped = sum(line.qty_shipped for line in lines)
    shipment.qty_received = sum(line.qty_received for line in lines)
    if shipment.box_count in (None, 0):
        shipment.box_count = sum(line.box_count for line in lines)


def _open_claims(session, shipment_id: str) -> list[FbaClaim]:
    return list(
        session.execute(
            select(FbaClaim).where(
                FbaClaim.shipment_id == shipment_id,
                FbaClaim.status.in_(("open", "submitted")),
            )
        ).scalars()
    )


def _blockers(shipment: FbaShipment, lines: list[FbaShipmentLine], claims: list[FbaClaim], target: str) -> list[str]:
    """把"为什么不能推进到 target"说成人话。

    前端按钮靠它做 disabled + 提示。只返回 true/false 的接口会让人反复点、
    反复被拒，最后绕过系统走线下——那是最坏的结果。
    """
    reasons: list[str] = []
    if target == "packed":
        if not lines:
            reasons.append("还没有 SKU 明细，先添加要发的货")
        missing = [line.sku for line in lines if line.qty_shipped <= 0]
        if missing:
            reasons.append(f"以下 SKU 还没填实际装箱数量：{', '.join(missing[:3])}")
        if sum(line.box_count for line in lines) <= 0 and not shipment.box_count:
            reasons.append("箱数为 0，装箱信息还没填")
    elif target == "booked":
        if not shipment.forwarder:
            reasons.append("还没填货代，无法确认已订舱")
        if not shipment.etd:
            reasons.append("还没填预计开船/起飞日（ETD）")
    elif target == "in_transit":
        if not shipment.tracking_no:
            reasons.append("没有提单号/运单号，无法证明货已发出")
    elif target == "received":
        if not shipment.ata:
            reasons.append("还没填实际到仓日（ATA）")
        if not any(line.qty_received > 0 for line in lines):
            reasons.append("还没有平台回传的接收数量，请用「登记平台回执」录入")
    elif target == "closed":
        if claims:
            open_nos = ", ".join(claim.claim_no for claim in claims[:3])
            reasons.append(f"还有未结案的索赔工单：{open_nos}，处理完才能关单")
    return reasons


def _next_actions(shipment: FbaShipment, lines: list[FbaShipmentLine], claims: list[FbaClaim]) -> list[dict]:
    return [
        {
            "target": target,
            "label": STATUS_LABELS.get(target, target),
            "allowed": not _blockers(shipment, lines, claims, target),
            "blockers": _blockers(shipment, lines, claims, target),
        }
        for target in STATUS_FLOW.get(shipment.status, ())
    ]


def _shipment_row(shipment: FbaShipment, lines: list[FbaShipmentLine], claims: list[FbaClaim], today: date) -> dict[str, Any]:
    qty_short = sum(claim.qty_short for claim in claims)
    qty_damaged = sum(claim.qty_damaged for claim in claims)
    # 差异只对"平台已回传过接收数"的货件成立。货还在海上时接收数是 0，
    # 直接拿实发减它会把"还没到"算成"少了 1000 件"——这是台账上最吓人的一种错误报表。
    receipt_synced = shipment.status in ("received", "closed")
    received_diff = max(0, shipment.qty_shipped - shipment.qty_received) if receipt_synced else 0
    age_days = None
    if shipment.last_synced_at:
        age_days = (today - shipment.last_synced_at.date()).days
    return {
        "shipment_id": shipment.id,
        "shipment_no": shipment.shipment_no,
        "platform_shipment_id": shipment.platform_shipment_id,
        "store_name": shipment.store_name,
        "marketplace": shipment.marketplace,
        "fulfillment_center": shipment.fulfillment_center,
        "destination_country": shipment.destination_country,
        "status": shipment.status,
        "status_label": STATUS_LABELS.get(shipment.status, shipment.status),
        "mode": shipment.mode,
        "mode_label": MODE_LABELS.get(shipment.mode, shipment.mode),
        # 运输信息单独一块：货代/提单号是"货真的走了"的唯一证据，页面要能一眼看到，
        # 而不是只给一个"在途"标签。
        "transport": {
            "forwarder": shipment.forwarder,
            "tracking_no": shipment.tracking_no,
            "container_no": shipment.container_no,
            "etd": shipment.etd.isoformat() if shipment.etd else None,
            "eta": shipment.eta.isoformat() if shipment.eta else None,
            "atd": shipment.atd.isoformat() if shipment.atd else None,
            "ata": shipment.ata.isoformat() if shipment.ata else None,
            "weight_kg": _f(shipment.weight_kg),
            "volume_cbm": _f(shipment.volume_cbm),
        },
        "sku_count": len(lines),
        "box_count": shipment.box_count,
        "qty_shipped": shipment.qty_shipped,
        "qty_received": shipment.qty_received,
        "qty_diff": received_diff,
        "qty_damaged": qty_damaged,
        "claim_count": len(claims),
        "claim_qty": qty_short,
        "etd": shipment.etd.isoformat() if shipment.etd else None,
        "eta": shipment.eta.isoformat() if shipment.eta else None,
        "ata": shipment.ata.isoformat() if shipment.ata else None,
        # 预计到仓已过但货还没到 / 平台还没回传 → 这是需要立刻去查的一票
        "overdue_days": max(0, (today - shipment.eta).days)
        if shipment.eta and shipment.status in ("booked", "in_transit", "customs") and shipment.eta < today
        else 0,
        "cost": {
            "first_leg_usd": _f(shipment.first_leg_cost_usd),
            "duty_usd": _f(shipment.duty_cost_usd),
            "inbound_config_fee_usd": _f(shipment.inbound_config_fee_usd),
            "total_usd": _f(
                (shipment.first_leg_cost_usd or 0)
                + (shipment.duty_cost_usd or 0)
                + (shipment.inbound_config_fee_usd or 0)
            ),
        },
        "handlers": {
            "created_by": shipment.created_by,
            "shipped_by": shipment.shipped_by,
            "received_by": shipment.received_by,
            "closed_by": shipment.closed_by,
        },
        "source": shipment.source,
        "source_label": SOURCE_LABELS.get(shipment.source, shipment.source),
        "last_synced_at": shipment.last_synced_at.isoformat() if shipment.last_synced_at else None,
        "sync_age_days": age_days,
        "sync_stale": shipment.status not in ("closed", "cancelled")
        and (shipment.last_synced_at is None or (age_days or 0) > STALE_SYNC_DAYS),
        "note": shipment.note,
    }


def _create_claim(
    ctx: Ctx,
    shipment: FbaShipment,
    sku: str,
    claim_type: str,
    qty_short: int,
    qty_damaged: int,
    base_date: date,
    evidence: list[str],
    note: str,
) -> FbaClaim:
    today = ctx.clock.today()
    claim = FbaClaim(
        id=ulid(),
        claim_no=next_code(ctx.session, "fba_claim", prefix="CL", middle=today.strftime("%Y%m")),
        shipment_id=shipment.id,
        shipment_no=shipment.shipment_no,
        platform_shipment_id=shipment.platform_shipment_id,
        sku=sku,
        claim_type=claim_type,
        qty_short=qty_short,
        qty_damaged=qty_damaged,
        status="open",
        window_days=CLAIM_WINDOW_DAYS,
        window_end=base_date + timedelta(days=CLAIM_WINDOW_DAYS),
        amount_usd=Decimal("0"),
        evidence=evidence or None,
        note=note or None,
        created_at=ctx.clock.now(),
        updated_at=ctx.clock.now(),
    )
    ctx.session.add(claim)
    return claim


def expire_claims(session, today: date) -> int:
    """把过了索赔窗口还没提交的工单标成 expired。

    为什么在读取时做而不是等定时任务：这是**时间本身造成的状态变化**，不是某个
    动作的结果。演示环境没有常驻 Worker，读的时候顺手结算一次，比"等下次重启"诚实。
    只处理 `open`：`submitted` 的权利已经在窗口内行使过了，窗口到期不影响裁定。
    """
    rows = list(
        session.execute(
            select(FbaClaim).where(FbaClaim.status == "open", FbaClaim.window_end < today)
        ).scalars()
    )
    for row in rows:
        row.status = "expired"
        # 用窗口到期日的最后一刻而不是"现在"：这条记录的失效原因是时间到了，
        # 记成"今天被谁改过"会让审计看起来像一次人工操作。
        row.updated_at = datetime.combine(row.window_end, time.min, tzinfo=UTC)
    if rows:
        session.flush()
    return len(rows)


# ---------------------------------------------------------------------------
# 看板
# ---------------------------------------------------------------------------


@router.get("/overview")
def overview(ctx: Ctx) -> dict:
    """FBA 首页看板：在途、待入仓、差异待索赔、库存健康、数据新鲜度。"""
    ctx.require("read")
    today = ctx.clock.today()
    expired = expire_claims(ctx.session, today)
    shipments = list(ctx.session.execute(select(FbaShipment)).scalars())
    claims = list(ctx.session.execute(select(FbaClaim)).scalars())

    in_transit = [row for row in shipments if row.status in ("booked", "in_transit", "customs")]
    overdue = [
        row
        for row in in_transit
        if row.eta and row.eta < today and row.status != "received"
    ]
    open_claims = [row for row in claims if row.status == "open"]
    urgent = [row for row in open_claims if (row.window_end - today).days <= CLAIM_URGENT_DAYS]
    stale = [
        row
        for row in shipments
        if row.status not in ("closed", "cancelled")
        and (
            row.last_synced_at is None
            or (today - row.last_synced_at.date()).days > STALE_SYNC_DAYS
        )
    ]

    latest = _latest_inventory(ctx.session)
    available = sum(item.available_qty for item in latest)
    inbound_qty = sum(item.inbound_qty for item in latest)
    aged = sum(item.age_181_270 + item.age_271_365 + item.age_365_plus for item in latest)
    storage_fee = sum(item.storage_fee_usd or 0 for item in latest)
    long_term_fee = sum(item.long_term_storage_fee_usd or 0 for item in latest)
    slow_movers = [item for item in latest if _is_slow_mover(item)]

    return respond(
        ctx,
        {
            "shipments": {
                "total": len(shipments),
                "in_transit": len(in_transit),
                "in_transit_qty": sum(row.qty_shipped - row.qty_received for row in in_transit),
                "overdue": len(overdue),
                # 已入仓但还没关单的：通常是差异没处理完，不是"已完结"
                "received_pending_close": len([row for row in shipments if row.status == "received"]),
                "stale_sync": len(stale),
            },
            "claims": {
                "open": len(open_claims),
                "open_qty": sum(row.qty_short + row.qty_damaged for row in open_claims),
                "urgent": len(urgent),
                "expired": len([row for row in claims if row.status == "expired"]),
                "accepted_amount_usd": _f(
                    sum(row.amount_usd or 0 for row in claims if row.status == "accepted")
                ),
            },
            "inventory": {
                "available_qty": available,
                "inbound_qty": inbound_qty,
                "aged_qty": aged,
                "aged_ratio": round(aged / available, 3) if available else 0,
                "slow_mover_skus": len(slow_movers),
                "storage_fee_usd": _f(storage_fee),
                "long_term_storage_fee_usd": _f(long_term_fee),
            },
            "freshness": {
                "stale_shipments": len(stale),
                "inventory_snapshot_date": latest[0].snapshot_date.isoformat() if latest else None,
                "expired_claims_marked": expired,
                "stale_days_threshold": STALE_SYNC_DAYS,
            },
        },
    )


def _latest_inventory(session) -> list[FbaInventory]:
    """每个 SKU × FC 取最新一天的快照。

    历史快照全部保留（对比两天才能看出库存是卖掉了还是被移除了），
    但页面只看最新一份——所以这里必须做一次 group-by 取 max 再回连，
    不能简单地 `SELECT * ORDER BY snapshot_date DESC LIMIT n`：那样只会拿到
    最近录入的那几个 SKU，其余 SKU 直接从页面上消失。
    """
    latest_date = (
        select(
            FbaInventory.sku.label("sku"),
            FbaInventory.fulfillment_center.label("fc"),
            func.max(FbaInventory.snapshot_date).label("snapshot_date"),
        )
        .group_by(FbaInventory.sku, FbaInventory.fulfillment_center)
        .subquery()
    )
    stmt = select(FbaInventory).join(
        latest_date,
        and_(
            FbaInventory.sku == latest_date.c.sku,
            FbaInventory.fulfillment_center == latest_date.c.fc,
            FbaInventory.snapshot_date == latest_date.c.snapshot_date,
        ),
    )
    return list(session.execute(stmt).scalars())


def _is_slow_mover(item: FbaInventory) -> bool:
    if item.age_365_plus > 0:
        return True
    total = item.available_qty or 0
    if total <= 0:
        return False
    return (item.age_271_365 + item.age_365_plus) / total >= AGED_ALERT_RATIO


# ---------------------------------------------------------------------------
# 货件台账
# ---------------------------------------------------------------------------


@router.get("/shipments")
def shipments(
    ctx: Ctx,
    sf: StoreQ,
    status: str | None = Query(None, description="按状态过滤：draft/packed/booked/in_transit/customs/received/closed"),
    marketplace: str | None = None,
    store_name: str | None = None,
    keyword: str | None = Query(None, description="货件号 / 平台货件号 / SKU 模糊匹配"),
    limit: int = Query(200, ge=1, le=500),
) -> dict:
    """货件台账，一行 = 一票货件（含 SKU 数、件数、差异、费用、经手人）。

    `store_name`（本页自己的筛选项）优先于顶栏注入的 `store`：用户在这张表上
    显式选了一家店，不该被顶栏的全局选择盖掉。两个都过期了才回到全部。
    """
    ctx.require("read")
    today = ctx.clock.today()
    expire_claims(ctx.session, today)

    # 排序即"待办优先级"，不是"最新优先"：
    # 在途/待入仓 → 已入仓待处理差异 → 还没发的草稿 → 已完结的历史。
    # 按创建时间倒序会让刚建的草稿永远排第一，而真正需要盯的在途货被挤到第二屏。
    status_rank = case(
        (FbaShipment.status.in_(("booked", "in_transit", "customs")), 0),
        (FbaShipment.status == "received", 1),
        (FbaShipment.status.in_(("draft", "packed")), 2),
        else_=3,
    )
    eta_missing = case((FbaShipment.eta.is_(None), 1), else_=0)
    stmt = select(FbaShipment).order_by(
        status_rank, eta_missing, FbaShipment.eta.asc(), FbaShipment.created_at.desc()
    )
    if status:
        stmt = stmt.where(FbaShipment.status == status)
    if marketplace:
        stmt = stmt.where(FbaShipment.marketplace == marketplace)
    if store_name:
        stmt = stmt.where(FbaShipment.store_name == store_name)
    elif sf.active:
        stmt = stmt.where(FbaShipment.store_name.in_(sf.names))
    if keyword:
        like = f"%{keyword.strip()}%"
        matched_ids = select(FbaShipmentLine.shipment_id).where(FbaShipmentLine.sku.like(like))
        stmt = stmt.where(
            FbaShipment.shipment_no.like(like)
            | FbaShipment.platform_shipment_id.like(like)
            | FbaShipment.id.in_(matched_ids)
        )
    rows = list(ctx.session.execute(stmt.limit(limit)).scalars())

    line_map: dict[str, list[FbaShipmentLine]] = {}
    for line in ctx.session.execute(
        select(FbaShipmentLine).where(FbaShipmentLine.shipment_id.in_([row.id for row in rows] or [""]))
    ).scalars():
        # 同一货件有多行，必须 append 而不是按 shipment_id 做键覆盖——
        # 覆盖的结果是"SKU 数永远是 1"，而页面看起来完全正常。
        line_map.setdefault(line.shipment_id, []).append(line)
    claim_map: dict[str, list[FbaClaim]] = {}
    for claim in ctx.session.execute(
        select(FbaClaim).where(FbaClaim.shipment_id.in_([row.id for row in rows] or [""]))
    ).scalars():
        claim_map.setdefault(claim.shipment_id, []).append(claim)

    items = [
        _shipment_row(row, sorted(line_map.get(row.id, []), key=lambda x: x.sku), claim_map.get(row.id, []), today)
        for row in rows
    ]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "count": len(items),
                "qty_shipped": sum(item["qty_shipped"] for item in items),
                "qty_diff": sum(item["qty_diff"] for item in items),
                "in_transit": len([item for item in items if item["status"] in ("booked", "in_transit", "customs")]),
                "overdue": len([item for item in items if item["overdue_days"] > 0]),
                "stale_sync": len([item for item in items if item["sync_stale"]]),
                "cost_total_usd": _f(sum(item["cost"]["total_usd"] for item in items)),
            },
            "filters": {
                "statuses": [{"value": key, "label": label} for key, label in STATUS_LABELS.items()],
                # 店铺下拉取全表的店，而不是本次结果里的店：从结果里取的话，
                # 一旦顶栏切到 A 店，这个下拉就只剩 A 店，等于把路走死了。
                "stores": sorted(
                    name
                    for name in ctx.session.execute(select(FbaShipment.store_name).distinct()).scalars()
                    if name
                ),
            },
        },
    )


@router.get("/shipments/{shipment_id}")
def shipment_detail(ctx: Ctx, shipment_id: str) -> dict:
    ctx.require("read")
    today = ctx.clock.today()
    expire_claims(ctx.session, today)
    shipment = _get_shipment(ctx, shipment_id)
    lines = _lines_of(ctx.session, shipment.id)
    claims = list(
        ctx.session.execute(
            select(FbaClaim).where(FbaClaim.shipment_id == shipment.id).order_by(FbaClaim.created_at, FbaClaim.id)
        ).scalars()
    )
    data = _shipment_row(shipment, lines, [c for c in claims if c.status in ("open", "submitted")], today)
    receipt_synced = shipment.status in ("received", "closed")
    data["lines"] = [
        {
            "line_id": line.id,
            "sku": line.sku,
            "asin": line.asin,
            "msku": line.msku,
            "product_title": line.product_title,
            "qty_planned": line.qty_planned,
            "qty_shipped": line.qty_shipped,
            "qty_received": line.qty_received,
            "qty_diff": max(0, line.qty_shipped - line.qty_received) if receipt_synced else 0,
            "box_count": line.box_count,
            "note": line.note,
        }
        for line in lines
    ]
    data["claims"] = [_claim_row(claim, today) for claim in claims]
    data["next_actions"] = _next_actions(shipment, lines, _open_claims(ctx.session, shipment.id))
    # 时间轴只放真实发生过的节点，不放"还没到"的预计节点——
    # 预计节点混在里面会让人误以为货已经到了。
    timeline = [
        {
            "key": "created",
            "at": shipment.created_at.isoformat(),
            "actor": shipment.created_by,
            "label": "建单",
            "note": shipment.note or "",
        }
    ]
    if shipment.atd or shipment.etd:
        timeline.append(
            {
                "key": "shipped",
                "at": (shipment.atd or shipment.etd).isoformat(),
                "actor": shipment.shipped_by or "",
                "label": "实际开船/起飞" if shipment.atd else "计划开船/起飞",
                "note": shipment.tracking_no or "",
            }
        )
    if shipment.ata:
        timeline.append(
            {
                "key": "received",
                "at": shipment.ata.isoformat(),
                "actor": shipment.received_by or "",
                "label": "到仓并回传接收数",
                "note": shipment.sync_note or "",
            }
        )
    if shipment.status == "closed":
        timeline.append(
            {
                "key": "closed",
                "at": shipment.updated_at.isoformat(),
                "actor": shipment.closed_by or "",
                "label": "关单",
                "note": shipment.sync_note or "",
            }
        )
    data["timeline"] = timeline
    data["cancel_reason"] = shipment.cancel_reason
    return respond(ctx, data)


@router.post("/shipments")
def create_shipment(ctx: Ctx, payload: CreateRequest) -> dict:
    """新建 FBA 货件（草稿）。

    本地先有单号、平台后给货件号，这是国内团队的真实顺序：先在自家系统立货件、
    装箱、订舱，等亚马逊后台建好计划才拿到 FBA15xxxx。
    """
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    if payload.mode not in MODE_LABELS:
        raise invalid_argument("运输方式只能是 sea / air / express", mode=payload.mode)
    seen: set[str] = set()
    for line in payload.lines:
        if line.sku in seen:
            raise invalid_argument("同一货件里同一 SKU 只能有一行，请合并数量", sku=line.sku)
        seen.add(line.sku)
        exists = ctx.session.execute(
            select(ProductMapping.id).where(ProductMapping.sku == line.sku).limit(1)
        ).scalar_one_or_none()
        if exists is None:
            raise invalid_argument("SKU 不在商品档案里，请先在选品与建档中建好", sku=line.sku)

    now = ctx.clock.now()
    shipment = FbaShipment(
        id=ulid(),
        shipment_no=next_code(ctx.session, "fba_shipment", prefix="FB", middle=ctx.clock.today().strftime("%Y%m")),
        platform_shipment_id=payload.platform_shipment_id,
        store_name=payload.store_name,
        marketplace=payload.marketplace,
        fulfillment_center=payload.fulfillment_center.upper(),
        destination_country=payload.destination_country or payload.marketplace,
        status="draft",
        mode=payload.mode,
        forwarder=payload.forwarder,
        etd=payload.etd,
        eta=payload.eta,
        box_count=sum(line.box_count for line in payload.lines),
        qty_shipped=sum(line.qty_shipped for line in payload.lines),
        qty_received=0,
        first_leg_cost_usd=Decimal("0"),
        duty_cost_usd=Decimal("0"),
        inbound_config_fee_usd=Decimal("0"),
        created_by=ctx.actor,
        source="manual",
        note=payload.note or None,
        created_at=now,
        updated_at=now,
    )
    ctx.session.add(shipment)
    ctx.session.flush()
    for line in payload.lines:
        ctx.session.add(
            FbaShipmentLine(
                id=ulid(),
                shipment_id=shipment.id,
                sku=line.sku,
                qty_planned=line.qty_planned,
                qty_shipped=line.qty_shipped,
                qty_received=0,
                box_count=line.box_count,
                created_at=now,
            )
        )
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_shipment_created",
        {
            "shipment_no": shipment.shipment_no,
            "store_name": shipment.store_name,
            "fulfillment_center": shipment.fulfillment_center,
            "sku_count": len(payload.lines),
            "qty_shipped": shipment.qty_shipped,
        },
    )
    return respond(
        ctx,
        {
            "shipment_id": shipment.id,
            "shipment_no": shipment.shipment_no,
            "status": shipment.status,
            "status_label": STATUS_LABELS[shipment.status],
            "note": "货件已建为草稿；装箱完成后推进到「已装箱」，再订舱获取货件号",
        },
    )


@router.put("/shipments/{shipment_id}/lines")
def update_lines(ctx: Ctx, shipment_id: str, payload: LinesUpdateRequest) -> dict:
    """填/改装箱明细（计划数、实发数、箱数）。只在货件发出之前允许改。

    为什么装箱数量必须单独有一个接口：新建货件时往往只有"打算发多少"，
    真正装箱才知道这一箱装几个、共几箱。没有这个接口，草稿货件永远推进不到
    「已装箱」——而演示时那一步正好是"人能操作"的最直观的一段。
    """
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    shipment = _get_shipment(ctx, shipment_id)
    if shipment.status not in ("draft", "packed"):
        raise state_conflict(
            f"货件已经是「{STATUS_LABELS.get(shipment.status, shipment.status)}」，"
            "发出后不能改装箱数量（提单与报关单会对不上）",
            current=shipment.status,
        )
    lines = {line.sku: line for line in _lines_of(ctx.session, shipment.id)}
    now = ctx.clock.now()
    for item in payload.lines:
        line = lines.get(item.sku)
        if line is None:
            exists = ctx.session.execute(
                select(ProductMapping.id).where(ProductMapping.sku == item.sku).limit(1)
            ).scalar_one_or_none()
            if exists is None:
                raise invalid_argument("SKU 不在商品档案里，请先在选品与建档中建好", sku=item.sku)
            line = FbaShipmentLine(
                id=ulid(),
                shipment_id=shipment.id,
                sku=item.sku,
                qty_planned=item.qty_planned or 0,
                qty_shipped=item.qty_shipped or 0,
                qty_received=0,
                box_count=item.box_count or 0,
                created_at=now,
            )
            ctx.session.add(line)
            lines[item.sku] = line
        if item.qty_planned is not None:
            line.qty_planned = item.qty_planned
        if item.qty_shipped is not None:
            if item.qty_shipped > line.qty_planned:
                raise invalid_argument(
                    "实发数量不能大于计划数量；确需多发请先改计划数",
                    sku=item.sku,
                    qty_planned=line.qty_planned,
                    qty_shipped=item.qty_shipped,
                )
            line.qty_shipped = item.qty_shipped
        if item.box_count is not None:
            line.box_count = item.box_count
    ctx.session.flush()
    all_lines = _lines_of(ctx.session, shipment.id)
    shipment.box_count = 0
    _recount(shipment, all_lines)
    shipment.updated_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_packing_updated",
        {
            "shipment_no": shipment.shipment_no,
            "sku_count": len(all_lines),
            "qty_shipped": shipment.qty_shipped,
            "box_count": shipment.box_count,
        },
    )
    return respond(
        ctx,
        {
            "shipment_id": shipment.id,
            "shipment_no": shipment.shipment_no,
            "sku_count": len(all_lines),
            "qty_shipped": shipment.qty_shipped,
            "box_count": shipment.box_count,
            "next_actions": _next_actions(
                shipment, all_lines, _open_claims(ctx.session, shipment.id)
            ),
        },
    )


@router.post("/shipments/{shipment_id}/transition")
def transition(ctx: Ctx, shipment_id: str, payload: TransitionRequest) -> dict:
    """推进货件状态。单向、不可跳级，缺字段就拒绝并说清缺什么。"""
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    shipment = _get_shipment(ctx, shipment_id)
    target = payload.target
    allowed = STATUS_FLOW.get(shipment.status, ())
    if target not in allowed:
        raise state_conflict(
            f"货件当前是「{STATUS_LABELS.get(shipment.status, shipment.status)}」，"
            f"不能直接变成「{STATUS_LABELS.get(target, target)}」",
            current=shipment.status,
            target=target,
            allowed=list(allowed),
        )
    if target == "cancelled" and payload.reason.strip() == "":
        raise invalid_argument("取消货件必须写原因", shipment_no=shipment.shipment_no)

    now = ctx.clock.now()
    today = ctx.clock.today()
    # 允许在流转时补字段：现实里"订舱了才拿到货代与 ETD"，不让顺手补就会逼人去改数据库。
    for field in (
        "forwarder",
        "tracking_no",
        "container_no",
        "platform_shipment_id",
        "etd",
        "eta",
        "atd",
        "ata",
    ):
        value = getattr(payload, field)
        if value is not None:
            setattr(shipment, field, value)
    if payload.box_count is not None:
        shipment.box_count = payload.box_count
    if payload.weight_kg is not None:
        shipment.weight_kg = Decimal(str(payload.weight_kg))
    if payload.volume_cbm is not None:
        shipment.volume_cbm = Decimal(str(payload.volume_cbm))
    for field in ("first_leg_cost_usd", "duty_cost_usd", "inbound_config_fee_usd"):
        value = getattr(payload, field)
        if value is not None:
            setattr(shipment, field, Decimal(str(value)))

    # 发运即记实际开船日：没有实际日，入仓及时率永远只能拿"计划"比"计划"。
    if target == "in_transit" and not shipment.atd:
        shipment.atd = today
    lines = _lines_of(ctx.session, shipment.id)
    _recount(shipment, lines)

    reasons = _blockers(shipment, lines, _open_claims(ctx.session, shipment.id), target)
    if reasons:
        raise state_conflict(
            "还不能推进到该状态：" + "；".join(reasons),
            current=shipment.status,
            target=target,
            blockers=reasons,
        )

    before = shipment.status
    shipment.status = target
    shipment.updated_at = now
    if target in ("booked", "in_transit"):
        shipment.shipped_by = shipment.shipped_by or ctx.actor
        # 发运这个动作本身也是一次"我从平台/货代那边确认过了"
        shipment.last_synced_at = shipment.last_synced_at or now
    if target == "cancelled":
        shipment.cancel_reason = payload.reason.strip()
    if target == "closed":
        shipment.closed_by = ctx.actor
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_shipment_transition",
        {
            "shipment_no": shipment.shipment_no,
            "from": before,
            "to": target,
            "reason": payload.reason.strip() or None,
        },
    )
    return respond(
        ctx,
        {
            "shipment_id": shipment.id,
            "shipment_no": shipment.shipment_no,
            "status": shipment.status,
            "status_label": STATUS_LABELS[shipment.status],
            "next_actions": _next_actions(shipment, lines, _open_claims(ctx.session, shipment.id)),
        },
    )


@router.post("/shipments/{shipment_id}/sync")
def sync_from_platform(ctx: Ctx, shipment_id: str, payload: SyncRequest) -> dict:
    """登记平台回执：把"在卖家后台看到的接收结果"录回本地。

    一次调用做四件事：
    ① 回填平台货件号 / FC / ATA（国内团队真正能拿到的三样东西）；
    ② 重算每一行的接收数；
    ③ 按「实发 − 实收」生成短少差异，破损单独记；
    ④ 给每个有差异的 SKU 开一张带截止日的索赔工单。

    已回过执的货件不允许再改接收数：亚马逊可能二次回传，但改历史接收数会让已经
    提交的索赔失去依据。二次回传只能写 `sync_note` 留痕，差异以首次为准。
    """
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    shipment = _get_shipment(ctx, shipment_id)
    # `booked` 也允许登记：现实里最常见的就是"货代说到港了、平台也扫了，
    # 但我们的状态还停在已订舱"——这时不允许录回执，人就只能先去改状态再回来，
    # 而"改状态"这一步恰恰需要接收数才能判断。状态机要为现实让路，不是反过来。
    if shipment.status not in ("booked", "in_transit", "customs", "received"):
        raise state_conflict(
            f"货件当前是「{STATUS_LABELS.get(shipment.status, shipment.status)}」，"
            "还没发出，不可能有接收结果",
            current=shipment.status,
        )
    if shipment.status == "received" and shipment.qty_received > 0:
        raise state_conflict(
            "这票货已经登记过平台回执，接收数不能改（改了已提交的索赔就失去依据）；"
            "如有二次回传，请写在备注里并另开工单",
            current=shipment.status,
            qty_received=shipment.qty_received,
        )

    today = ctx.clock.today()
    now = ctx.clock.now()
    lines = {line.sku: line for line in _lines_of(ctx.session, shipment.id)}
    unknown = [item.sku for item in payload.lines if item.sku not in lines]
    if unknown:
        raise invalid_argument("以下 SKU 不在这票货件的明细里", skus=unknown)

    if payload.platform_shipment_id:
        shipment.platform_shipment_id = payload.platform_shipment_id
    if payload.fulfillment_center:
        shipment.fulfillment_center = payload.fulfillment_center.upper()
    shipment.ata = payload.ata or shipment.ata or today

    created: list[dict[str, Any]] = []
    for item in payload.lines:
        line = lines[item.sku]
        if item.qty_received > line.qty_shipped:
            raise invalid_argument(
                "接收数不能大于实发数，请核对后再录",
                sku=item.sku,
                qty_shipped=line.qty_shipped,
                qty_received=item.qty_received,
            )
        line.qty_received = item.qty_received
        short = max(0, line.qty_shipped - item.qty_received)
        if short > 0:
            claim = _create_claim(
                ctx,
                shipment,
                item.sku,
                "shortage",
                short,
                0,
                shipment.ata,
                payload.evidence,
                f"平台回传接收 {item.qty_received}，实发 {line.qty_shipped}",
            )
            created.append(
                {
                    "claim_no": claim.claim_no,
                    "sku": item.sku,
                    "claim_type": "shortage",
                    "qty": short,
                    "window_end": claim.window_end.isoformat(),
                }
            )
        if item.qty_damaged > 0:
            claim = _create_claim(
                ctx,
                shipment,
                item.sku,
                "damaged",
                0,
                item.qty_damaged,
                shipment.ata,
                payload.evidence,
                f"平台判定破损不可售 {item.qty_damaged} 件",
            )
            created.append(
                {
                    "claim_no": claim.claim_no,
                    "sku": item.sku,
                    "claim_type": "damaged",
                    "qty": item.qty_damaged,
                    "window_end": claim.window_end.isoformat(),
                }
            )

    # 没有回传的 SKU 保持 qty_received=0，**不默认"收到了"**：整箱丢失时平台回传里
    # 根本没有这个 SKU，把缺席当成功会让最大的一笔差异凭空消失。
    _recount(shipment, list(lines.values()))
    shipment.status = "received"
    shipment.received_by = ctx.actor
    shipment.last_synced_at = now
    shipment.sync_note = payload.note or shipment.sync_note
    shipment.updated_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_receipt_synced",
        {
            "shipment_no": shipment.shipment_no,
            "platform_shipment_id": shipment.platform_shipment_id,
            "qty_shipped": shipment.qty_shipped,
            "qty_received": shipment.qty_received,
            "claims": [item["claim_no"] for item in created],
        },
    )
    return respond(
        ctx,
        {
            "shipment_id": shipment.id,
            "shipment_no": shipment.shipment_no,
            "status": shipment.status,
            "status_label": STATUS_LABELS[shipment.status],
            "qty_shipped": shipment.qty_shipped,
            "qty_received": shipment.qty_received,
            "qty_diff": max(0, shipment.qty_shipped - shipment.qty_received),
            "claims": created,
            "note": "已按首次回传锁定接收数；差异已开索赔工单，请在窗口内提交"
            if created
            else "接收数与实发一致，无需索赔",
        },
    )


# ---------------------------------------------------------------------------
# 索赔
# ---------------------------------------------------------------------------


def _claim_row(claim: FbaClaim, today: date) -> dict[str, Any]:
    days_left = (claim.window_end - today).days
    return {
        "claim_id": claim.id,
        "claim_no": claim.claim_no,
        "shipment_id": claim.shipment_id,
        "shipment_no": claim.shipment_no,
        "platform_shipment_id": claim.platform_shipment_id,
        "sku": claim.sku,
        "claim_type": claim.claim_type,
        "claim_type_label": "短少" if claim.claim_type == "shortage" else "破损",
        "qty_short": claim.qty_short,
        "qty_damaged": claim.qty_damaged,
        "qty_total": claim.qty_short + claim.qty_damaged,
        "status": claim.status,
        "status_label": {
            "open": "待提交",
            "submitted": "已提交",
            "accepted": "已赔付",
            "rejected": "被驳回",
            "expired": "已过期（损失）",
        }.get(claim.status, claim.status),
        "window_days": claim.window_days,
        "window_end": claim.window_end.isoformat(),
        "days_left": days_left,
        # 临期只对"待提交"有意义：已提交的窗口已经用掉了。
        "urgent": claim.status == "open" and 0 <= days_left <= CLAIM_URGENT_DAYS,
        "overdue": claim.status == "open" and days_left < 0,
        "submitted_at": claim.submitted_at.isoformat() if claim.submitted_at else None,
        "resolved_at": claim.resolved_at.isoformat() if claim.resolved_at else None,
        "amount_usd": _f(claim.amount_usd),
        "evidence": claim.evidence or [],
        "note": claim.note,
    }


@router.get("/claims")
def claims(ctx: Ctx, status: str | None = None) -> dict:
    """接收差异索赔台账。带窗口剩余天数——这是亚马逊不会提醒你的那件事。"""
    ctx.require("read")
    today = ctx.clock.today()
    expired = expire_claims(ctx.session, today)
    stmt = select(FbaClaim).order_by(FbaClaim.window_end, FbaClaim.id)
    if status:
        stmt = stmt.where(FbaClaim.status == status)
    rows = list(ctx.session.execute(stmt).scalars())
    items = [_claim_row(row, today) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "open": len([item for item in items if item["status"] == "open"]),
                "submitted": len([item for item in items if item["status"] == "submitted"]),
                "urgent": len([item for item in items if item["urgent"]]),
                "expired": len([item for item in items if item["status"] == "expired"]),
                "expired_just_marked": expired,
                "open_qty": sum(item["qty_total"] for item in items if item["status"] == "open"),
                "accepted_amount_usd": _f(
                    sum(item["amount_usd"] for item in items if item["status"] == "accepted")
                ),
            },
            "note": "过期索赔无法追回，会计入月度损耗；这是国内平台唯一能替团队记住的时间",
        },
    )


@router.post("/claims/{claim_id}/submit")
def submit_claim(ctx: Ctx, claim_id: str, payload: ClaimSubmitRequest) -> dict:
    """提交索赔。窗口外与无证据一律拒绝——这两条是驳回率最高的原因。"""
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    claim = ctx.session.get(FbaClaim, claim_id)
    if claim is None:
        raise not_found("索赔工单", claim_id)
    today = ctx.clock.today()
    if claim.status != "open":
        raise state_conflict(
            f"工单当前是「{_claim_row(claim, today)['status_label']}」，不能重复提交",
            current=claim.status,
        )
    if claim.window_end < today:
        raise state_conflict(
            f"索赔窗口已于 {claim.window_end.isoformat()} 到期，不能提交；这笔差异记为损失",
            window_end=claim.window_end.isoformat(),
        )
    if not payload.evidence:
        raise invalid_argument("提交索赔必须附带证据（装箱单 / 签收单 / 开箱照片），否则基本必被驳回")

    now = ctx.clock.now()
    claim.status = "submitted"
    claim.submitted_at = now
    claim.evidence = payload.evidence
    if payload.note:
        claim.note = payload.note
    claim.updated_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_claim_submitted",
        {
            "claim_no": claim.claim_no,
            "shipment_no": claim.shipment_no,
            "sku": claim.sku,
            "qty": claim.qty_short + claim.qty_damaged,
            "window_end": claim.window_end.isoformat(),
            "evidence": payload.evidence,
        },
    )
    return respond(ctx, _claim_row(claim, today))


@router.post("/claims/{claim_id}/resolve")
def resolve_claim(ctx: Ctx, claim_id: str, payload: ClaimResolveRequest) -> dict:
    """登记裁定结果（赔付 / 驳回）。赔付金额进台账，驳回保留原因供复盘。"""
    ctx.require("draft")
    ctx.require_perm("fba:manage")
    claim = ctx.session.get(FbaClaim, claim_id)
    if claim is None:
        raise not_found("索赔工单", claim_id)
    if claim.status != "submitted":
        raise state_conflict(
            "只有已提交的工单才能登记结果",
            current=claim.status,
        )
    if payload.result not in ("accepted", "rejected"):
        raise invalid_argument("结果只能是 accepted / rejected", result=payload.result)
    if payload.result == "accepted" and payload.amount_usd <= 0:
        raise invalid_argument("赔付金额必须大于 0", amount_usd=payload.amount_usd)
    if payload.result == "rejected" and not payload.note.strip():
        raise invalid_argument("驳回必须写原因，否则下个月还会犯同样的错")

    now = ctx.clock.now()
    claim.status = payload.result
    claim.resolved_at = now
    claim.amount_usd = Decimal(str(payload.amount_usd))
    if payload.note:
        claim.note = payload.note
    claim.updated_at = now
    ctx.session.flush()
    audit.record(
        ctx,
        "fba_claim_resolved",
        {
            "claim_no": claim.claim_no,
            "result": payload.result,
            "amount_usd": payload.amount_usd,
            "note": payload.note or None,
        },
    )
    return respond(ctx, _claim_row(claim, ctx.clock.today()))


# ---------------------------------------------------------------------------
# FBA 库存
# ---------------------------------------------------------------------------


@router.get("/inventory")
def inventory(ctx: Ctx) -> dict:
    """FBA 库存：可售/预留/在途/不可售 + 库龄结构 + 仓储费。"""
    ctx.require("read")
    today = ctx.clock.today()
    rows = _latest_inventory(ctx.session)
    titles = {
        row.sku: row.title_cn
        for row in ctx.session.execute(select(ProductMapping)).scalars()
        if row.title_cn
    }
    items = []
    for row in rows:
        total_age = row.age_0_90 + row.age_91_180 + row.age_181_270 + row.age_271_365 + row.age_365_plus
        aged = row.age_181_270 + row.age_271_365 + row.age_365_plus
        items.append(
            {
                "sku": row.sku,
                "title": titles.get(row.sku),
                "marketplace": row.marketplace,
                "fulfillment_center": row.fulfillment_center,
                "snapshot_date": row.snapshot_date.isoformat(),
                "snapshot_age_days": (today - row.snapshot_date).days,
                "snapshot_stale": (today - row.snapshot_date).days > STALE_INVENTORY_DAYS,
                "available_qty": row.available_qty,
                "reserved_qty": row.reserved_qty,
                "inbound_qty": row.inbound_qty,
                "unfulfillable_qty": row.unfulfillable_qty,
                "total_qty": row.available_qty + row.reserved_qty + row.inbound_qty + row.unfulfillable_qty,
                "age": {
                    "d0_90": row.age_0_90,
                    "d91_180": row.age_91_180,
                    "d181_270": row.age_181_270,
                    "d271_365": row.age_271_365,
                    "d365_plus": row.age_365_plus,
                },
                "aged_qty": aged,
                "aged_ratio": round(aged / total_age, 3) if total_age else 0,
                "slow_mover": _is_slow_mover(row),
                "storage_fee_usd": _f(row.storage_fee_usd),
                "long_term_storage_fee_usd": _f(row.long_term_storage_fee_usd),
                "source": row.source,
                "source_label": SOURCE_LABELS.get(row.source, row.source),
                "synced_at": row.synced_at.isoformat(),
            }
        )
    items.sort(key=lambda item: (-item["aged_qty"], item["sku"]))
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "sku_count": len(items),
                "available_qty": sum(item["available_qty"] for item in items),
                "reserved_qty": sum(item["reserved_qty"] for item in items),
                "inbound_qty": sum(item["inbound_qty"] for item in items),
                "unfulfillable_qty": sum(item["unfulfillable_qty"] for item in items),
                "aged_qty": sum(item["aged_qty"] for item in items),
                "slow_mover_skus": len([item for item in items if item["slow_mover"]]),
                "storage_fee_usd": _f(sum(item["storage_fee_usd"] for item in items)),
                "long_term_storage_fee_usd": _f(
                    sum(item["long_term_storage_fee_usd"] for item in items)
                ),
                "stale_snapshots": len([item for item in items if item["snapshot_stale"]]),
            },
        },
    )


# ---------------------------------------------------------------------------
# 数据新鲜度：国内平台管理海外 FBA 的唯一证据链
# ---------------------------------------------------------------------------


@router.get("/sync-status")
def sync_status(ctx: Ctx) -> dict:
    """数据新鲜度：哪些数字是"什么时候看回来的"。

    这个接口不是锦上添花。整套 FBA 管理的前提是"数据靠人抄回来"，那么页面上的
    任何一个数字都必须能回答两件事：**谁录的、什么时候录的**。答不出来的数字，
    就不该被用来做补货和索赔决策——而这件事只能由系统主动说，不能靠人自觉。
    """
    ctx.require("read")
    today = ctx.clock.today()
    expire_claims(ctx.session, today)
    shipments = list(ctx.session.execute(select(FbaShipment)).scalars())
    active = [row for row in shipments if row.status not in ("closed", "cancelled")]
    latest_inventory = _latest_inventory(ctx.session)
    open_claims = list(
        ctx.session.execute(
            select(FbaClaim).where(FbaClaim.status.in_(("open", "submitted")))
        ).scalars()
    )

    def _age(ts) -> int | None:
        return (today - ts.date()).days if ts else None

    stale_shipments = [
        row
        for row in active
        if _age(row.last_synced_at) is None or (_age(row.last_synced_at) or 0) > STALE_SYNC_DAYS
    ]
    inv_dates = sorted({row.snapshot_date for row in latest_inventory})
    inv_age = (today - inv_dates[-1]).days if inv_dates else None

    items = [
        {
            "key": "shipment_status",
            "label": "货件状态与接收数",
            "source": "人工去卖家后台查，回来登记",
            "source_code": "manual",
            "last_synced_at": max(
                (row.last_synced_at for row in active if row.last_synced_at), default=None
            ).isoformat()
            if any(row.last_synced_at for row in active)
            else None,
            "age_days": min(
                (_age(row.last_synced_at) for row in active if _age(row.last_synced_at) is not None),
                default=None,
            ),
            "threshold_days": STALE_SYNC_DAYS,
            "stale": bool(stale_shipments),
            "stale_count": len(stale_shipments),
            "note": "超过 7 天没更新的货件，其接收数不能用来判断是否要索赔",
        },
        {
            "key": "fba_inventory",
            "label": "FBA 库存与库龄",
            "source": "卖家后台库存报表导出后导入",
            "source_code": "import",
            "last_synced_at": (
                max(row.synced_at for row in latest_inventory).isoformat()
                if latest_inventory
                else None
            ),
            "age_days": inv_age,
            "threshold_days": STALE_INVENTORY_DAYS,
            "stale": inv_age is None or inv_age > STALE_INVENTORY_DAYS,
            "stale_count": len([item for item in latest_inventory if (today - item.snapshot_date).days > STALE_INVENTORY_DAYS]),
            "note": "库存快照超过 3 天，滞销与补货判断都会失真",
        },
        {
            "key": "claim_window",
            "label": "索赔窗口",
            "source": "本地按到仓日 + 270 天计算",
            "source_code": "derived",
            "last_synced_at": None,
            "age_days": None,
            "threshold_days": CLAIM_URGENT_DAYS,
            "stale": len([row for row in open_claims if (row.window_end - today).days <= CLAIM_URGENT_DAYS]) > 0
            if open_claims
            else False,
            "stale_count": len(
                [row for row in open_claims if (row.window_end - today).days <= CLAIM_URGENT_DAYS]
            ),
            "note": "剩余不足 30 天的工单会在这里和索赔台账同时标红",
        },
    ]

    return respond(
        ctx,
        {
            "items": items,
            "stale_shipments": [
                {
                    "shipment_no": row.shipment_no,
                    "status": row.status,
                    "status_label": STATUS_LABELS.get(row.status, row.status),
                    "last_synced_at": row.last_synced_at.isoformat() if row.last_synced_at else None,
                    "age_days": _age(row.last_synced_at),
                }
                for row in stale_shipments
            ],
            "rules": [
                f"货件状态超 {STALE_SYNC_DAYS} 天未回看 → 标为数据过期，不进补货与索赔判断",
                f"库存快照超 {STALE_INVENTORY_DAYS} 天未更新 → 标为数据过期",
                f"索赔工单剩余不足 {CLAIM_URGENT_DAYS} 天 → 标红提醒",
                "本平台不直连亚马逊卖家后台，所有平台侧数据均为人工/导入回填，均记录采集时间",
            ],
        },
    )
