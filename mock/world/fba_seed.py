"""FBA 演示基线：七种状态的货件各一票 + 接收差异索赔 + 库存快照。

为什么基线必须覆盖到"难看的状态"，而不是只造几票正常在途的货：

- **`booked` 且 ETA 已过**：这是国内团队最容易漏掉的一类——货代说到了，平台没回传，
  没人去看就一直是"在途"。基线里放一票，页面一打开就能看到"超期未入仓 3 天"。
- **`received` 且窗口只剩 18 天**：索赔这件事的核心是倒计时。只造窗口还剩 200 多天的
  工单，演示时看不出"要来不及了"是什么样子。
- **`draft` 且从未回看过平台**：数据新鲜度这一块需要一条"从没同步过"的记录才会红。
- **`cancelled`**：说明取消必须留原因，而不是删行。

库存快照同理：必须有长库龄（365 天以上）与不可售，否则"滞销"这一列永远是 0。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from core.db.models import FbaClaim, FbaInventory, FbaShipment, FbaShipmentLine, ProductMapping
from core.db.sequence import next_code
from core.ids import ulid


def seed_fba(session, clock) -> dict[str, int]:
    if session.execute(select(FbaShipment).limit(1)).first() is not None:
        return {"fba_shipments": 0, "fba_claims": 0, "fba_inventory": 0}

    products = list(
        session.execute(
            select(ProductMapping).where(ProductMapping.status == "active").order_by(ProductMapping.sku)
        ).scalars()
    )
    if not products:
        return {"fba_shipments": 0, "fba_claims": 0, "fba_inventory": 0}

    def sku_at(index: int) -> ProductMapping:
        return products[index % len(products)]

    now = clock.now()
    today = clock.today()
    actor = "system:seed"
    created_shipments = 0
    created_claims = 0

    def add_shipment(
        *,
        seq: int,
        status: str,
        store: str,
        fc: str,
        mode: str,
        forwarder: str | None,
        tracking: str | None,
        platform_id: str | None,
        etd_days: int | None,
        eta_days: int | None,
        ata_days: int | None,
        sync_days: int | None,
        lines: list[tuple[int, int, int, int, int]],
        cost: tuple[float, float, float],
        note: str | None = None,
        cancel_reason: str | None = None,
        shipped_by: str | None = None,
        received_by: str | None = None,
        closed_by: str | None = None,
        sync_note: str | None = None,
    ) -> tuple[FbaShipment, list[FbaShipmentLine]]:
        nonlocal created_shipments
        shipment = FbaShipment(
            id=ulid(),
            # 单号走同一个序列：基线手工拼号会让后续新建撞唯一键（0001 已存在）
            shipment_no=next_code(session, "fba_shipment", prefix="FB", middle=today.strftime("%Y%m")),
            platform_shipment_id=platform_id,
            store_name=store,
            marketplace="US",
            fulfillment_center=fc,
            destination_country="US",
            status=status,
            mode=mode,
            forwarder=forwarder,
            tracking_no=tracking,
            container_no=f"CSNU{today.year % 100}{seq:04d}" if mode == "sea" and tracking else None,
            etd=today + timedelta(days=etd_days) if etd_days is not None else None,
            eta=today + timedelta(days=eta_days) if eta_days is not None else None,
            atd=today + timedelta(days=etd_days + 1) if etd_days is not None and status not in ("draft", "packed", "booked") else None,
            ata=today + timedelta(days=ata_days) if ata_days is not None else None,
            qty_shipped=sum(item[2] for item in lines),
            qty_received=sum(item[3] for item in lines),
            box_count=sum(item[4] for item in lines),
            weight_kg=Decimal(str(round(sum(item[2] for item in lines) * 0.42, 1))),
            volume_cbm=Decimal(str(round(sum(item[4] for item in lines) * 0.058, 3))),
            first_leg_cost_usd=Decimal(str(cost[0])),
            duty_cost_usd=Decimal(str(cost[1])),
            inbound_config_fee_usd=Decimal(str(cost[2])),
            created_by=actor,
            shipped_by=shipped_by,
            received_by=received_by,
            closed_by=closed_by,
            source="manual",
            last_synced_at=now - timedelta(days=sync_days) if sync_days is not None else None,
            sync_note=sync_note,
            note=note,
            cancel_reason=cancel_reason,
            created_at=now - timedelta(days=abs(etd_days or 0) + 10),
            updated_at=now - timedelta(days=sync_days or 0),
        )
        session.add(shipment)
        session.flush()
        created_shipments += 1
        row_lines: list[FbaShipmentLine] = []
        by_sku: dict[str, FbaShipmentLine] = {}
        for product_idx, planned, shipped, received, boxes in lines:
            product = sku_at(product_idx)
            # 一票货里同一 SKU 只能有一行（uk_fba_line_ship_sku）。数据集 SKU 数量少于
            # 基线写死的条数时，下标会绕回同一个 SKU——按 SKU 合并数量，而不是让唯一键
            # 在首次建库时直接炸掉；row_lines 仍按原下标返回，调用方取行语义不变。
            existing = by_sku.get(product.sku)
            if existing is not None:
                existing.qty_planned += planned
                existing.qty_shipped += shipped
                existing.qty_received += received
                existing.box_count += boxes
                row_lines.append(existing)
                continue
            line = FbaShipmentLine(
                id=ulid(),
                shipment_id=shipment.id,
                sku=product.sku,
                asin=product.asin,
                msku=product.msku,
                product_title=product.title_cn,
                qty_planned=planned,
                qty_shipped=shipped,
                qty_received=received,
                box_count=boxes,
                note=None,
                created_at=shipment.created_at,
            )
            session.add(line)
            by_sku[product.sku] = line
            row_lines.append(line)
        session.flush()
        return shipment, row_lines

    def add_claim(
        shipment: FbaShipment,
        sku: str,
        claim_type: str,
        qty_short: int,
        qty_damaged: int,
        window_end_days: int,
        evidence: list[str],
        note: str,
    ) -> None:
        nonlocal created_claims
        session.add(
            FbaClaim(
                id=ulid(),
                claim_no=next_code(session, "fba_claim", prefix="CL", middle=today.strftime("%Y%m")),
                shipment_id=shipment.id,
                shipment_no=shipment.shipment_no,
                platform_shipment_id=shipment.platform_shipment_id,
                sku=sku,
                claim_type=claim_type,
                qty_short=qty_short,
                qty_damaged=qty_damaged,
                status="open",
                window_days=270,
                window_end=today + timedelta(days=window_end_days),
                amount_usd=Decimal("0"),
                evidence=evidence,
                note=note,
                created_at=now,
                updated_at=now,
            )
        )
        created_claims += 1

    # ① 在途：正常海运，ETA 还有 12 天，前天刚去后台看过
    add_shipment(
        seq=1,
        status="in_transit",
        store="US-Flagship",
        fc="ONT8",
        mode="sea",
        forwarder="深圳顺捷国际货运",
        tracking="SJSH2611008",
        platform_id="FBA15K7M2Q1",
        etd_days=-18,
        eta_days=12,
        ata_days=None,
        sync_days=2,
        lines=[(0, 600, 600, 0, 12), (1, 400, 400, 0, 8)],
        cost=(1860.0, 742.5, 180.0),
        note="旺季前备货，头程走美森快船",
        shipped_by="wujun",
    )

    # ② 已订舱但 ETA 已过 3 天：货代说到了、平台还没回传 —— 这就是"超期未入仓"
    add_shipment(
        seq=2,
        status="booked",
        store="US-Flagship",
        fc="FTW1",
        mode="air",
        forwarder="上海畅航物流",
        tracking=None,
        platform_id="FBA15J9P4R6",
        etd_days=-9,
        eta_days=-3,
        ata_days=None,
        sync_days=9,
        lines=[(2, 300, 300, 0, 6)],
        cost=(2400.0, 588.0, 90.0),
        note="空运补货，货代反馈已到港待预约入库",
        shipped_by="wujun",
    )

    # ③ 已入仓、有短少，索赔窗口只剩 18 天（红色临期）—— 基线里必须有这一票
    shipment_urgent, lines_urgent = add_shipment(
        seq=3,
        status="received",
        store="US-Flagship",
        fc="IND9",
        mode="sea",
        forwarder="深圳顺捷国际货运",
        tracking="SJSH2609013",
        platform_id="FBA15H2C8T5",
        etd_days=-285,
        eta_days=-255,
        ata_days=-252,
        sync_days=1,
        lines=[(0, 500, 500, 488, 10), (3, 200, 200, 200, 4)],
        cost=(1520.0, 610.0, 150.0),
        note="到仓即发现短少 12 件，已拍开箱照片",
        shipped_by="wujun",
        received_by="wujun",
        sync_note="后台显示 Received 488 / Shipped 500，差异 12 件",
    )
    add_claim(
        shipment_urgent,
        lines_urgent[0].sku,
        "shortage",
        12,
        0,
        18,
        ["装箱单 PL-FB0003.pdf", "签收单 POD-IND9.jpg", "开箱照片 IMG_2311.jpg"],
        "实发 500，平台接收 488；货代签收单显示整柜交付，差异在入库扫描环节",
    )

    # ④ 已入仓、短少 + 破损，窗口还很宽 —— 正常待处理的样子
    shipment_normal, lines_normal = add_shipment(
        seq=4,
        status="received",
        store="US-Outlet",
        fc="ONT8",
        mode="express",
        forwarder="递四方",
        tracking="4PX2610US88231",
        platform_id="FBA15G6N3W9",
        etd_days=-44,
        eta_days=-40,
        ata_days=-40,
        sync_days=1,
        lines=[(1, 240, 240, 237, 5), (4, 120, 120, 118, 3)],
        cost=(980.0, 260.0, 60.0),
        note="快递直送，外箱有两箱压损",
        shipped_by="wujun",
        received_by="wujun",
        sync_note="后台显示 3 件短少、2 件破损不可售",
    )
    add_claim(
        shipment_normal,
        lines_normal[0].sku,
        "shortage",
        3,
        0,
        230,
        ["装箱单 PL-FB0004.pdf", "POD-4PX.pdf"],
        "实发 240，接收 237",
    )
    add_claim(
        shipment_normal,
        lines_normal[1].sku,
        "damaged",
        0,
        2,
        230,
        ["开箱照片 IMG_2418.jpg", "外箱破损照片 IMG_2419.jpg"],
        "2 件判定不可售，外箱压损",
    )

    # ⑤ 已完结：全部收齐，无差异，用来展示"干净收尾"长什么样
    add_shipment(
        seq=5,
        status="closed",
        store="US-Flagship",
        fc="ONT8",
        mode="sea",
        forwarder="深圳顺捷国际货运",
        tracking="SJSH2607021",
        platform_id="FBA15F1B7Y3",
        etd_days=-118,
        eta_days=-86,
        ata_days=-84,
        sync_days=20,
        lines=[(5, 800, 800, 800, 16)],
        cost=(2100.0, 880.0, 240.0),
        note="数量全对，已关单",
        shipped_by="wujun",
        received_by="wujun",
        closed_by="wujun",
        sync_note="接收数与实发一致",
    )

    # ⑥ 草稿：还没装箱，也从来没回看过平台（数据新鲜度会标红）
    add_shipment(
        seq=6,
        status="draft",
        store="US-Flagship",
        fc="ONT8",
        mode="sea",
        forwarder=None,
        tracking=None,
        platform_id=None,
        etd_days=None,
        eta_days=None,
        ata_days=None,
        sync_days=None,
        lines=[(2, 360, 0, 0, 0)],
        cost=(0.0, 0.0, 0.0),
        note="等工厂包装确认后装箱",
    )

    # ⑦ 已取消：必须带原因，不能靠删行
    add_shipment(
        seq=7,
        status="cancelled",
        store="US-Outlet",
        fc="FTW1",
        mode="sea",
        forwarder="上海畅航物流",
        tracking=None,
        platform_id=None,
        etd_days=None,
        eta_days=None,
        ata_days=None,
        sync_days=12,
        lines=[(6, 200, 0, 0, 0)],
        cost=(0.0, 0.0, 0.0),
        note=None,
        cancel_reason="亚马逊分仓到 FTW1 后入库配置费翻倍，改发海外仓中转",
    )

    # 库存快照：可售/预留/在途/不可售 + 库龄结构
    created_inventory = 0
    inventory_by_key: dict[tuple[str, str, object], FbaInventory] = {}
    inventory_spec = [
        (0, "ONT8", 820, 60, 600, 8, 420, 260, 90, 40, 10, 268.4, 42.0),
        (1, "ONT8", 310, 18, 400, 0, 250, 40, 12, 8, 0, 96.2, 0.0),
        (2, "FTW1", 640, 32, 300, 6, 120, 180, 200, 120, 20, 214.8, 96.5),
        (3, "IND9", 1280, 90, 500, 12, 900, 260, 70, 40, 10, 322.1, 38.0),
        (4, "ONT8", 180, 8, 120, 22, 60, 40, 30, 30, 20, 88.6, 64.2),
        (5, "ONT8", 460, 40, 0, 0, 380, 60, 20, 0, 0, 112.4, 0.0),
    ]
    for idx, (product_idx, fc, av, rv, inb, un, a90, a180, a270, a365, a365p, fee, lt_fee) in enumerate(inventory_spec):
        product = sku_at(product_idx)
        # 快照的唯一键是 (sku, 仓, 日期)。小数据集里下标会绕回同一个 SKU，同一仓同一天
        # 就会出现两行——合并数量与费用，保持"一行 = 一个 SKU 在一个仓一天的快照"。
        snapshot_date = today - timedelta(days=5 if idx == len(inventory_spec) - 1 else 0)
        key = (product.sku, fc, snapshot_date)
        merged_row = inventory_by_key.get(key)
        if merged_row is not None:
            merged_row.available_qty += av
            merged_row.reserved_qty += rv
            merged_row.inbound_qty += inb
            merged_row.unfulfillable_qty += un
            merged_row.age_0_90 += a90
            merged_row.age_91_180 += a180
            merged_row.age_181_270 += a270
            merged_row.age_271_365 += a365
            merged_row.age_365_plus += a365p
            merged_row.storage_fee_usd += Decimal(str(fee))
            merged_row.long_term_storage_fee_usd += Decimal(str(lt_fee))
            continue
        row = FbaInventory(
            id=ulid(),
            sku=product.sku,
            marketplace="US",
            fulfillment_center=fc,
            # 最后一条故意用 5 天前的快照：数据过期要有真实样本
            snapshot_date=snapshot_date,
            available_qty=av,
            reserved_qty=rv,
            inbound_qty=inb,
            unfulfillable_qty=un,
            age_0_90=a90,
            age_91_180=a180,
            age_181_270=a270,
            age_271_365=a365,
            age_365_plus=a365p,
            storage_fee_usd=Decimal(str(fee)),
            long_term_storage_fee_usd=Decimal(str(lt_fee)),
            source="import",
            synced_at=now - timedelta(days=1),
            created_at=now - timedelta(days=1),
        )
        session.add(row)
        inventory_by_key[key] = row
        created_inventory += 1

    session.flush()
    return {
        "fba_shipments": created_shipments,
        "fba_claims": created_claims,
        "fba_inventory": created_inventory,
    }
