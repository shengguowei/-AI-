"""商品与运营演示基线：平台订单、自发货规则、调价队列、NFe 发票、运营日志与待办。

基线的设计原则与 FBA 那套一致：**必须覆盖"难看的状态"**，否则页面一打开全是绿色，
演示时讲不出"这套系统在防什么"。

具体到这一域，四个必须造出来的难看状态：

1. **已过承诺发货时间仍未标发**。这是账号健康指标里最先掉的一项（迟发率 > 4% 就警告），
   也是"运营待办"里唯一该是 P0 的那类事。只造正常待标发，看不出紧迫感从哪来。
2. **已交运但没有跟踪号**。承运商接口回传失败时就是这个样子：状态推过去了、号没回来。
   页面上必须能看出"这行不可信"，而不是当成已发货。
3. **已发货之后客户退款**。退款是平台回传的，发货是我方动作，两者不同步是常态。
   基线里放两条，用来证明 `status` 与 `ship_status` 确实分开记。
4. **作废的 NFe 与被驳回的 NFe**。巴西发票作废要留理由，驳回要知道是哪个字段错
   （税号 / CFOP / 金额）。只造"已签发"，这一页就只是个数字列表。

价格队列同理：pending / approved / applied / rejected / expired 五态都要有，
其中 `expired` 那条要写明"审批拖过了生效窗口"——这是真实会发生、且没人主动上报的事。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from core.db.models import (
    ChannelOrder,
    Listing,
    NfeInvoice,
    OpsLog,
    OpsTodo,
    PriceChangeTask,
    ProductMapping,
    ShipmentRule,
)
from core.db.sequence import next_code
from core.ids import ulid

# 店铺 → 渠道前缀，用来拼订单号。真实订单号各平台格式不同，这里保持"看起来像"，
# 但不假装能反解——系统里真正的主键是 order_no 本身。
_STORE_PREFIX = {
    "Amazon-US-主店": "113",
    "Amazon-US-配件店": "114",
    "Walmart-US": "WM",
    "TikTok-Shop-US": "TT",
    "独立站-US": "WEB",
}


def _bootstrap_listings(session, products: list[ProductMapping], now) -> list[Listing]:
    """没有 Listing 时按商品档案造一批。

    为什么需要有这个兜底：`listing` 原本只由 `chain_seed`（货源链路演示）创建，
    而"重置数据集"只装库存与流水，不会跑货源链路——于是重置后打开商品管理
    就是一张空表，订单、调价、缺货看板三页也跟着空。演示时这会被理解成
    "功能没做"，而不是"这批数据还没生成"。

    这里造的 Listing 只保证字段自洽（价格按 ASIN 末位取一个稳定值，便于复现），
    不假装是真实刊登数据——真实数据由 `chain_seed` 负责，两者不会同时跑。
    """
    stores = ["Amazon-US-主店", "Amazon-US-配件店", "Walmart-US", "TikTok-Shop-US", "独立站-US"]
    created: list[Listing] = []
    seen: set[str] = set()
    for index, product in enumerate(products):
        if product.sku in seen:
            continue
        seen.add(product.sku)
        store = stores[index % len(stores)]
        listing = Listing(
            id=ulid(),
            listing_no=next_code(session, "listing", prefix="LS", width=5),
            sku=product.sku,
            marketplace=product.marketplace,
            store_name=store,
            msku=product.msku or f"MSKU-{product.sku}",
            asin=product.asin,
            title_en=product.title_cn,
            # 价格锚定在 19.90–49.90 之间，按序号稳定分布：同一个 SKU 每次重置都同价，
            # 断言和演示截图才能对得上。
            price=Decimal("19.90") + Decimal(index % 7) * Decimal("5.00"),
            currency="USD",
            status="live",
            online_at=now,
            created_at=now,
        )
        session.add(listing)
        created.append(listing)
    session.flush()
    return created


def seed_catalog_ops(session, clock) -> dict[str, int]:
    """灌入商品与运营域基线。已存在则整体跳过（重置数据集时会一起清空）。

    两件事分开判断（订单 / Listing）：`/mock/reset` 会把两者一起清空，但演示里
    也有人只清了业务单而保留商品。如果只按订单判断，就会出现"订单列表说有 51 条、
    商品管理页却一张 Listing 都没有"的错位——那种状态在页面上表现为"功能坏了"。
    """
    has_orders = session.execute(select(ChannelOrder).limit(1)).first() is not None

    products = {p.sku: p for p in session.execute(select(ProductMapping)).scalars()}
    if not products:
        return {"channel_orders": 0, "shipment_rules": 0, "price_tasks": 0, "nfe": 0}

    now = clock.now()
    listings = list(session.execute(select(Listing).order_by(Listing.sku)).scalars())
    if not listings:
        listings = _bootstrap_listings(session, list(products.values()), now)
    if has_orders:
        return {"channel_orders": 0, "shipment_rules": 0, "price_tasks": 0, "nfe": 0}
    counts = {"channel_orders": 0, "shipment_rules": 0, "price_tasks": 0, "nfe": 0}

    # ------------------------------------------------------------------
    # 0. 补齐 listing 的四个新列（迁移只加了列，值是默认值）
    #    A+ 状态刻意不全置 live：真实店铺里"在售但 A+ 被驳回"是最常见的组合。
    # ------------------------------------------------------------------
    a_plus_cycle = ["live", "live", "rejected", "draft", "live", "none", "draft", "live"]
    desc_cycle = ["live", "live", "live", "draft", "live", "live", "none", "live"]
    for index, listing in enumerate(listings):
        listing.a_plus_status = a_plus_cycle[index % len(a_plus_cycle)]
        listing.description_status = desc_cycle[index % len(desc_cycle)]
        # 同步状态：让其中一个仓的 listing 停在 stale，用来演示"数字是什么时候的"
        if index == 2:
            listing.sync_status = "stale"
            listing.synced_at = now - timedelta(days=5)
        elif index == 5:
            listing.sync_status = "failed"
            listing.synced_at = now - timedelta(days=2)
        else:
            listing.sync_status = "idle"
            listing.synced_at = now - timedelta(hours=6)

    # ------------------------------------------------------------------
    # 1. 平台订单：每个 SKU 六种生命周期各一条，另补异常行
    # ------------------------------------------------------------------
    daily_ship_promise = timedelta(days=2)
    order_index = 0
    for sku_index, listing in enumerate(listings):
        price = Decimal(listing.price)
        prefix = _STORE_PREFIX.get(listing.store_name, "ORD")
        for variant in range(6):
            order_index += 1
            order_no = f"{prefix}-{2610000 + order_index:07d}"
            qty = 1 + (variant % 3)
            item_amount = (price * qty).quantize(Decimal("0.0001"))
            fee_amount = (item_amount * Decimal("0.15")).quantize(Decimal("0.0001"))
            ordered_at = now - timedelta(days=(sku_index * 2 + variant) % 24, hours=variant * 2)
            promised = ordered_at + daily_ship_promise

            row = ChannelOrder(
                id=ulid(),
                order_no=order_no,
                channel="Amazon" if listing.store_name.startswith("Amazon") else listing.store_name.split("-")[0],
                store_name=listing.store_name,
                marketplace=listing.marketplace,
                sku=listing.sku,
                msku=listing.msku,
                qty=qty,
                currency=listing.currency,
                item_amount=item_amount,
                shipping_amount=Decimal("4.9900") if variant % 2 else Decimal("0"),
                fee_amount=fee_amount,
                refund_amount=Decimal("0"),
                buyer_country="US" if listing.marketplace == "US" else listing.marketplace,
                ordered_at=ordered_at,
                promised_ship_at=promised,
                created_at=ordered_at,
            )

            if variant == 0:
                # 正常待标发：承诺时间还没到
                row.status = "paid"
                row.fulfillment = "FBM"
                row.ship_status = "pending"
            elif variant == 1:
                # 已过承诺时间仍未标发：P0 待办，页面第一行就是要看它
                row.status = "paid"
                row.fulfillment = "FBM"
                row.ship_status = "pending"
                row.ordered_at = now - timedelta(days=4)
                row.promised_ship_at = row.ordered_at + daily_ship_promise
            elif variant == 2:
                # 已交运，有跟踪号
                row.status = "shipped"
                row.fulfillment = "FBM"
                row.ship_status = "shipped"
                row.carrier = "UPS"
                row.tracking_no = f"1Z{9000000 + order_index}"
                row.shipped_at = promised - timedelta(hours=6)
            elif variant == 3:
                # 已签收，FBA 履约（无需我方标发）
                row.status = "delivered"
                row.fulfillment = "FBA"
                row.ship_status = "not_required"
                row.carrier = "AMAZON"
                row.tracking_no = f"TBA{300000000 + order_index}"
                row.shipped_at = promised - timedelta(hours=12)
            elif variant == 4:
                # 已发货后客户退款：status 变了，ship_status 保持 shipped
                row.status = "refunded"
                row.fulfillment = "FBA"
                row.ship_status = "not_required"
                row.refund_amount = item_amount
                row.carrier = "AMAZON"
                row.tracking_no = f"TBA{400000000 + order_index}"
                row.shipped_at = promised - timedelta(hours=20)
            else:
                # 售后中：货已发，客户开了 A-to-z / 退货
                row.status = "after_sale"
                row.fulfillment = "FBM"
                row.ship_status = "shipped"
                row.carrier = "USPS"
                row.tracking_no = f"9400{70000000 + order_index}"
                row.shipped_at = promised - timedelta(hours=4)
                row.refund_amount = (item_amount / 2).quantize(Decimal("0.0001"))

            session.add(row)
            counts["channel_orders"] += 1

    # 3 条承运商异常：状态推过去了，但跟踪号没回来 —— 这行不可信，必须能看出来
    for index in range(3):
        listing = listings[index % len(listings)]
        ordered_at = now - timedelta(days=6 + index, hours=3)
        session.add(
            ChannelOrder(
                id=ulid(),
                order_no=f"113-{2620000 + index:07d}",
                channel="Amazon",
                store_name=listing.store_name,
                marketplace=listing.marketplace,
                sku=listing.sku,
                msku=listing.msku,
                qty=1,
                currency=listing.currency,
                item_amount=Decimal(listing.price),
                shipping_amount=Decimal("4.9900"),
                fee_amount=(Decimal(listing.price) * Decimal("0.15")).quantize(Decimal("0.0001")),
                refund_amount=Decimal("0"),
                status="shipped",
                fulfillment="FBM",
                ship_status="exception",
                carrier="FedEx" if index % 2 else "UPS",
                tracking_no=None,
                buyer_country="US",
                ordered_at=ordered_at,
                promised_ship_at=ordered_at + daily_ship_promise,
                shipped_at=ordered_at + timedelta(hours=30),
                created_at=ordered_at,
            )
        )
        counts["channel_orders"] += 1

    # ------------------------------------------------------------------
    # 2. 自发货规则：一条长期不命中的规则也要有（它才是"该删的规则"）
    # ------------------------------------------------------------------
    rules = [
        ("SR-001", "美国本土小件走 UPS Ground", 10, "目的国 = US 且 重量 ≤ 2kg", "指定承运商 UPS Ground", "assign_carrier", True, 412),
        ("SR-002", "承诺 24h 内发货的订单自动标发", 20, "承诺发货时间 − 现在 ≤ 24h 且 库存可用", "自动标发并回传跟踪号", "auto_ship", True, 268),
        ("SR-003", "高价值订单挂起人工复核", 30, "订单金额 ≥ 200 USD", "挂起，待运营确认后再标发", "hold", True, 19),
        ("SR-004", "含电池商品禁空运", 40, "商品属性 = 含锂电池", "禁止空运，改海运渠道", "hold", True, 0),
        ("SR-005", "加拿大订单合并发货", 50, "同一买家 24h 内 ≥ 2 单", "拆单改合单", "split", False, 37),
    ]
    for rule_no, name, priority, cond, action, action_type, enabled, hits in rules:
        session.add(
            ShipmentRule(
                id=ulid(),
                rule_no=rule_no,
                name=name,
                priority=priority,
                condition_text=cond,
                action_text=action,
                action_type=action_type,
                enabled=enabled,
                hit_count=hits,
                last_hit_at=(now - timedelta(hours=hits % 48)) if hits else None,
                created_at=now - timedelta(days=90),
                updated_at=now - timedelta(days=hits % 30),
            )
        )
        counts["shipment_rules"] += 1

    # ------------------------------------------------------------------
    # 3. 调价队列：五态齐全
    # ------------------------------------------------------------------
    price_rows = [
        # (sku索引, 目标价比例, 原因码, 原因, 状态)
        (0, "0.92", "price_war", "竞品 B0TEST0009 连续 3 天低于我们 8%，跟到 44.30 保排名", "pending"),
        (1, "0.85", "clearance", "库龄 210 天，按清货候选建议降到 28.90 回笼资金", "pending"),
        (2, "1.05", "cost_up", "供应商 11 月调价 +6%，成本上涨需传导到售价", "approved"),
        (3, "0.90", "promo", "黑五促销价，与促销活动 PR-003 联动", "applied"),
        (4, "0.70", "clearance", "尾货 60 件，一次性清仓", "rejected"),
        (5, "1.08", "manual", "手工提价试探价格弹性", "expired"),
    ]
    for index, (listing_index, ratio, reason_code, reason_text, status) in enumerate(price_rows):
        # 取模而不是直接下标：重置成单数据集（sku_a_v1）时这里只有一个 SKU，
        # 直接下标会让整个种子在测试库里 IndexError，而演示库（全数据集）却正常——
        # 这种"只在某种数据规模下崩"的写法必须避免。
        listing = listings[listing_index % len(listings)]
        current = Decimal(listing.price)
        target = (current * Decimal(ratio)).quantize(Decimal("0.01"))
        created = now - timedelta(days=12 - index, hours=index)
        decided = created + timedelta(hours=6 + index) if status in ("approved", "applied", "rejected") else None
        session.add(
            PriceChangeTask(
                id=ulid(),
                task_no=f"PC-2611-{index + 1:04d}",
                sku=listing.sku,
                store_name=listing.store_name,
                market=listing.marketplace,
                current_price=current,
                target_price=target,
                currency=listing.currency,
                reason_code=reason_code,
                reason_text=reason_text,
                status=status,
                requested_by="zhaomin",
                decided_by="liuyang" if status in ("approved", "applied", "rejected") else None,
                decided_at=decided,
                effective_at=(decided + timedelta(days=1)) if status == "applied" else None,
                created_at=created,
            )
        )
        counts["price_tasks"] += 1

    # ------------------------------------------------------------------
    # 4. NFe 发票：已签发 / 已作废 / 被驳回 / 待签发
    # ------------------------------------------------------------------
    nfe_rows = [
        ("NFE-000112", "issued", "BRL", "1250.4000", "150.0480", "5102", None),
        ("NFE-000113", "issued", "BRL", "980.0000", "117.6000", "5102", None),
        ("NFE-000114", "issued", "BRL", "2140.8000", "256.8960", "6108", None),
        ("NFE-000108", "cancelled", "BRL", "760.0000", "91.2000", "5102", "客户取消订单，签发后 4 小时内作废"),
        ("NFE-000115", "rejected", "BRL", "1580.0000", "189.6000", "5102", "买方 CNPJ 校验位不通过，需客户更正税号后重开"),
        ("NFE-000116", "draft", "BRL", "430.0000", "51.6000", "5102", None),
    ]
    for index, (nfe_no, status, currency, amount, tax, cfop, reason) in enumerate(nfe_rows):
        created = now - timedelta(days=9 - index)
        session.add(
            NfeInvoice(
                id=ulid(),
                nfe_no=nfe_no,
                access_key=f"35{2611}{index:022d}"[:44] if status == "issued" else None,
                order_no=f"ML-{2611000 + index:07d}",
                store_name="MercadoLivre-BR",
                buyer_doc=f"12.345.{678 + index:03d}/0001-90",
                currency=currency,
                amount=Decimal(amount),
                tax_amount=Decimal(tax),
                cfop=cfop,
                status=status,
                reject_reason=reason,
                issued_at=(created + timedelta(hours=2)) if status in ("issued", "cancelled") else None,
                cancelled_at=(created + timedelta(hours=6)) if status == "cancelled" else None,
                created_at=created,
            )
        )
        counts["nfe"] += 1

    # ------------------------------------------------------------------
    # 5. 运营日志：写成人话，不是操作流水
    # ------------------------------------------------------------------
    log_rows = [
        ("zhaomin", "listing", "SKU-C", "a_plus_rejected", "A+ 图文被驳回：第 3 张对比图含绝对化用语，已让设计改"),
        ("zhaomin", "price", "SKU-A", "price_task_created", "创建调价申请 PC-2611-0001，跟价到 44.30"),
        ("liuyang", "price", "SKU-A", "price_task_approved", "同意跟价，但要求观察 7 天毛利率"),
        ("zhaomin", "listing", "SKU-H", "listing_paused", "SKU-H 缺货下架，等补货到仓再上"),
        ("sunli", "service", "SKU-B", "ticket_escalated", "客户投诉收到刮花件，升级为退货定级"),
        ("zhaomin", "promotion", "SKU-D", "promotion_created", "黑五促销方案已提交，等库存确认"),
        ("liuyang", "stock", "SKU-C", "stockout_warning", "SKU-C 预计 9 天后断货，已提醒采购跟单"),
        ("zhaomin", "listing", "SKU-E", "sync_failed", "库存同步失败：平台接口 429，一小时后重试成功"),
        ("zhangwei", "promotion", "SKU-D", "promotion_approved", "批准黑五方案，注意不要超过可售天数"),
        ("zhaomin", "price", "SKU-D", "price_task_applied", "调价 PC-2611-0004 已生效，线上价格 27.88"),
        ("sunli", "service", "SKU-F", "return_created", "退货单已创建，等待质检定级"),
        ("zhaomin", "other", "SKU-G", "note", "供应商反馈 SKU-G 包装改版，下批到货注意核对"),
        ("liuyang", "stock", "SKU-H", "replenishment_checked", "SKU-H 补货建议已核对，MOQ 按 500 下单"),
        ("zhaomin", "listing", "SKU-B", "description_updated", "五点描述补充了尺寸对照表，转化率待观察"),
    ]
    for index, (actor, obj_type, obj_ref, action, summary) in enumerate(log_rows):
        created = now - timedelta(hours=index * 7 + 2)
        session.add(
            OpsLog(
                id=ulid(),
                actor=actor,
                object_type=obj_type,
                object_ref=obj_ref,
                action=action,
                summary=summary,
                detail={"source": "seed", "seq": index + 1},
                created_at=created,
            )
        )

    # ------------------------------------------------------------------
    # 6. 运营待办：每条都指回一个真实对象
    # ------------------------------------------------------------------
    todo_rows = [
        ("订单 113-0026102 已过承诺发货时间 2 天，仍未标发", "order", "113-0026102", "P0", "open", "zhaomin", 1),
        ("3 单承运商异常：状态已推、跟踪号未回传", "order", "113-0026201", "P0", "open", "zhaomin", 1),
        ("SKU-C 预计 9 天后断货，确认补货单是否已提交", "stockout", "SKU-C", "P1", "doing", "liuyang", 3),
        ("调价申请 PC-2611-0002 待审批（清货降价 15%）", "price", "PC-2611-0002", "P1", "open", "liuyang", 2),
        ("SKU-C 的 A+ 图文被驳回，需重新提交", "listing", "SKU-C", "P1", "doing", "zhaomin", 5),
        ("NFe-000115 被驳回，联系客户更正 CNPJ", "order", "NFE-000115", "P1", "open", "zhangwei", 2),
        ("SKU-H 已下架，补货到仓后恢复上架", "listing", "SKU-H", "P2", "open", "zhaomin", 7),
        ("规则 SR-004 上线 90 天命中 0 次，确认是否该删", "listing", "SR-004", "P2", "open", "liuyang", 14),
        ("黑五促销方案已批，确认库存可支撑促销期", "promotion", "SKU-D", "P1", "done", "zhaomin", 4),
    ]
    for index, (title, source_type, source_ref, priority, status, role, due_days) in enumerate(todo_rows):
        created = now - timedelta(hours=index * 5 + 3)
        session.add(
            OpsTodo(
                id=ulid(),
                todo_no=f"TD-2611-{index + 1:04d}",
                title=title,
                source_type=source_type,
                source_ref=source_ref,
                priority=priority,
                status=status,
                assign_role=role,
                due_at=created + timedelta(days=due_days),
                created_at=created,
                closed_at=(created + timedelta(hours=4)) if status == "done" else None,
            )
        )

    return counts
