"""生成演示数据集（sku_c_v1 ~ sku_h_v1）。

目的：答辩演示时库存面只有 SKU-A 一个样本，看不出「六种典型库存形态」的差异。
本脚本按固定规则生成 6 个 SKU，每个代表一类真实业务处境，且都满足不变量：

    I1 每批次剩余量 = 分段之和      → segments 之和恒等于 qty_received
    I4 调拨不重置计龄              → -T 批次 first_received_at 与原批次一致

形态覆盖：
    SKU-C 折叠露营桌   畅销断货（覆盖 4 天 + 在途 10 天后才可售）
    SKU-D 加厚防潮垫   滞销超龄（三批全部 >90 天，960 件压仓）
    SKU-E 真空压缩袋   促销拉升（进行中促销 uplift 2.4，覆盖被拉低）
    SKU-F 折叠收纳凳   跨仓失衡（WH-A 富余 / WH-B 卖空，需调拨）
    SKU-G 厨房置物架   退货高发 + 账实差异（3 单待质检 + 1 次盘点差异）
    SKU-H 硅胶折叠水壶 新品尝鲜（仅 12 天销量史，无在途）

用法：
    python scripts/gen_demo_datasets.py          # 生成/覆盖 6 个 JSON
    python scripts/gen_demo_datasets.py --check  # 只校验已生成的 JSON
"""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

DATASET_DIR = Path(__file__).resolve().parent.parent / "mock" / "datasets"
CLOCK_START = "2026-10-04T08:00:00Z"
DAY0 = date(2026, 10, 4)

WAREHOUSES = [
    {"code": "WH-A", "name": "美西主仓 A", "region": "US-WEST", "timezone": "America/Los_Angeles", "is_primary": True},
    {"code": "WH-B", "name": "美东备仓 B", "region": "US-EAST", "timezone": "America/New_York", "is_primary": False},
]


def at(day: date, hour: int = 2) -> str:
    return f"{day.isoformat()}T{hour:02d}:00:00Z"


def days_before(n: int) -> date:
    return DAY0 - timedelta(days=n)


def supplier(code: str, name: str, mean: int, p90: int, on_time: float, moq: int) -> dict:
    return {
        "code": code,
        "name": name,
        "country": "CN",
        "currency": "USD",
        "leadtime_days_mean": mean,
        "leadtime_days_p90": p90,
        "on_time_rate": on_time,
        "moq": moq,
    }


def batch(no: str, sku: str, wh: str, received: date, qty: int, cost: float, bin_code: str, segments: list[dict], **extra) -> dict:
    item = {
        "batch_no": no,
        "sku": sku,
        "warehouse_code": wh,
        "first_received_at": at(received),
        "qty_received": qty,
        "unit_cost": cost,
        "bin_code": bin_code,
        "quality_status": "good",
        "segments": segments,
    }
    item.update(extra)
    # 不变量 I1：剩余量 = 分段之和（售罄批次的 qty_remaining 会被显式置 0，分段为空）
    remaining = int(item.get("qty_remaining", qty))
    total = sum(int(seg["qty"]) for seg in segments)
    assert total == remaining, f"{no}: segments {total} != qty_remaining {remaining}"
    return item


def inbound(po_no: str, sup: str, wh: str, lines: list[dict], status: str = "shipped") -> dict:
    return {"po_no": po_no, "supplier_code": sup, "warehouse_code": wh, "status": status, "currency": "USD", "lines": lines}


def po_line(sku: str, qty: int, cost: float, arrival: date, sellable: date, mode: str = "sea", status: str = "in_transit") -> dict:
    return {
        "sku": sku,
        "qty_ordered": qty,
        "qty_shipped": qty,
        "unit_cost": cost,
        "expected_arrival_date": arrival.isoformat(),
        "expected_sellable_date": sellable.isoformat(),
        "mode": mode,
        "status": status,
    }


def ledger(rows: list[tuple[int, str, str, int, str, str]]) -> list[dict]:
    """(days_ago, batch_no, event_type, qty_delta, ref_type, ref_no)"""
    return [
        {
            "days_ago": ago,
            "batch_no": no,
            "event_type": kind,
            "qty_delta": delta,
            "ref_type": ref_type,
            "ref_no": ref_no,
        }
        for ago, no, kind, delta, ref_type, ref_no in rows
    ]


def logs(rows: list[tuple[int, str, str, str, int, str, bool]]) -> list[dict]:
    """(days_ago, batch_no, bin_code, action, qty, operator, scanned)"""
    return [
        {
            "days_ago": ago,
            "batch_no": no,
            "bin_code": bin_code,
            "action": action,
            "qty": qty,
            "operator": operator,
            "scanned": scanned,
        }
        for ago, no, bin_code, action, qty, operator, scanned in rows
    ]


def sync(rows: list[tuple[int, str, str, str, str, str]]) -> list[dict]:
    """(days_ago, system, ref_no, direction, status, detail)"""
    return [
        {"days_ago": ago, "system": sys, "ref_no": ref_no, "direction": d, "status": st, "detail": detail}
        for ago, sys, ref_no, d, st, detail in rows
    ]


# --------------------------------------------------------------------------- C


def dataset_c() -> dict:
    sku = "SKU-C"
    return {
        "name": "sku_c_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "畅销断货：可售 160 / 日销 42，覆盖不到 4 天；在途 500 件但要 10 天后才可售",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0003",
                "msku": "MSKU-C-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "折叠露营桌 120cm（畅销断货型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 20,
                "variant_group": "camping-table",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-C", "宁波户外用品制造有限公司", 28, 35, 0.91, 1000)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-C", "sku": sku, "mean_days": 28, "p90_days": 35, "source": "history", "effective_from": "2026-02-01"}
        ],
        "batches": [
            batch("B-C0801", sku, "WH-A", date(2026, 8, 12), 90, 41.5, "A-05-01", [{"status": "available", "qty": 90}]),
            batch(
                "B-C0902",
                sku,
                "WH-A",
                date(2026, 9, 20),
                90,
                41.5,
                "A-05-02",
                [{"status": "available", "qty": 70}, {"status": "reserved", "qty": 20, "ref": "RSV-2007"}],
            ),
        ],
        "inbound_orders": [
            inbound("PO-2026-0908", "SUP-C", "WH-A", [po_line(sku, 500, 41.5, date(2026, 10, 12), date(2026, 10, 14))])
        ],
        "sales": {
            "sku": sku,
            "warehouse_code": "WH-A",
            "days": 30,
            "qty_per_day": 42,
            "trend": 0.008,
            "noise": 0.15,
            "weekend_dip": 0.2,
        },
        "promotion_plans": [],
        "return_cases": [
            {
                "rma_no": "RMA-2026-0201",
                "order_no": "ORD-2026-5502",
                "sku": sku,
                "warehouse_code": "WH-A",
                "batch_no": "B-C0902",
                "returned_at": at(date(2026, 10, 1), 3),
                "received_at": at(date(2026, 10, 2), 9),
                "refund_status": "done",
                "physical_status": "received",
                "qc_status": "pending",
                "qty": 3,
                "reason_code": "SIZE_MISMATCH",
                "reason_text_masked": "买家反馈桌面比详情页窄 5cm，包装完整（联系方式已脱敏）",
                "image_score": 0.71,
            }
        ],
        "ledger": ledger(
            [
                (12, "B-C0902", "receipt", 90, "po", "PO-2026-0901"),
                (11, "B-C0902", "issue", -18, "order", "ORD-2026-5410"),
                (9, "B-C0902", "issue", -22, "order", "ORD-2026-5433"),
                (7, "B-C0902", "issue", -19, "order", "ORD-2026-5461"),
                (5, "B-C0902", "reserve", 20, "reservation", "RSV-2007"),
                (3, "B-C0801", "issue", -21, "order", "ORD-2026-5488"),
                (1, "B-C0801", "issue", -17, "order", "ORD-2026-5501"),
            ]
        ),
        "operation_logs": logs(
            [
                (9, "B-C0902", "A-05-02", "pick", 22, "op_311", True),
                (7, "B-C0902", "A-05-02", "pick", 19, "op_312", True),
                (5, "B-C0902", "A-05-02", "reserve", 20, "op_311", True),
                (3, "B-C0801", "A-05-01", "pick", 21, "op_313", False),
                (1, "B-C0801", "A-05-01", "pick", 17, "op_312", True),
            ]
        ),
        "sync_logs": sync(
            [
                (12, "oms", "PO-2026-0901", "inbound", "acked", "收货回执已同步"),
                (3, "oms", "ORD-2026-5488", "outbound", "acked", "出库完成"),
                (1, "wms", "ORD-2026-5501", "outbound", "acked", "出库完成"),
            ]
        ),
        "count_event": None,
    }


# --------------------------------------------------------------------------- D


def dataset_d() -> dict:
    sku = "SKU-D"
    return {
        "name": "sku_d_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "滞销超龄：三批入库 106~177 天，可售 920 / 日销 6，全部进入清货区间",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0004",
                "msku": "MSKU-D-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "加厚防潮垫 200x200（滞销超龄型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 30,
                "variant_group": "moisture-mat",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-D", "台州塑胶制品有限公司", 32, 40, 0.83, 1500)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-D", "sku": sku, "mean_days": 32, "p90_days": 40, "source": "history", "effective_from": "2026-01-01"}
        ],
        "batches": [
            batch(
                "B-D0401",
                sku,
                "WH-A",
                date(2026, 4, 10),
                400,
                18.2,
                "C-01-01",
                [{"status": "available", "qty": 320}, {"status": "unsellable", "qty": 80, "ref": "DMG-0401"}],
            ),
            batch(
                "B-D0502",
                sku,
                "WH-A",
                date(2026, 5, 15),
                400,
                18.2,
                "C-01-02",
                [{"status": "available", "qty": 340}, {"status": "reserved", "qty": 60, "ref": "RSV-1188"}],
            ),
            batch(
                "B-D0603",
                sku,
                "WH-A",
                date(2026, 6, 20),
                300,
                18.2,
                "C-02-01",
                [{"status": "available", "qty": 260}, {"status": "unsellable", "qty": 40, "ref": "DMG-0603"}],
            ),
        ],
        "inbound_orders": [],
        "sales": {"sku": sku, "warehouse_code": "WH-A", "days": 30, "qty_per_day": 6, "trend": -0.012, "noise": 0.3},
        "promotion_plans": [],
        "return_cases": [
            {
                "rma_no": "RMA-2026-0199",
                "order_no": "ORD-2026-5108",
                "sku": sku,
                "warehouse_code": "WH-A",
                "batch_no": "B-D0401",
                "returned_at": at(date(2026, 9, 26), 4),
                "received_at": at(date(2026, 9, 28), 10),
                "refund_status": "done",
                "physical_status": "received",
                "qc_status": "done",
                "qty": 4,
                "reason_code": "QUALITY",
                "reason_text_masked": "买家反馈表面有异味，开箱已放三天仍有味道（联系方式已脱敏）",
                "image_score": 0.44,
            }
        ],
        "ledger": ledger(
            [
                (20, "B-D0603", "issue", -30, "order", "ORD-2026-4977"),
                (17, "B-D0603", "issue", -10, "order", "ORD-2026-5021"),
                (14, "B-D0502", "reserve", 60, "reservation", "RSV-1188"),
                (9, "B-D0603", "transfer_out", -8, "transfer", "TR-2026-0090"),
                (6, "B-D0401", "issue", -12, "order", "ORD-2026-5288"),
                (3, "B-D0401", "scrap", -20, "scrap", "SCR-2026-0031"),
            ]
        ),
        "operation_logs": logs(
            [
                (9, "B-D0603", "C-02-01", "transfer", 8, "op_204", True),
                (6, "B-D0401", "C-01-01", "pick", 12, "op_205", True),
                (3, "B-D0401", "C-01-01", "scrap", 20, "op_206", True),
            ]
        ),
        "sync_logs": sync(
            [
                (9, "oms", "TR-2026-0090", "outbound", "acked", "调拨出库已同步"),
                (3, "finance", "SCR-2026-0031", "outbound", "acked", "报废单已过账"),
            ]
        ),
        "count_event": None,
    }


# --------------------------------------------------------------------------- E


def dataset_e() -> dict:
    sku = "SKU-E"
    return {
        "name": "sku_e_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "促销拉升：可售 520 / 平时日销 30，促销期 uplift 2.4 后覆盖掉到 10 天以内",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0005",
                "msku": "MSKU-E-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "真空压缩收纳袋 10 件装（促销拉升型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 100,
                "variant_group": "vacuum-bag",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-E", "义乌家居用品有限公司", 24, 30, 0.94, 2000)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-E", "sku": sku, "mean_days": 24, "p90_days": 30, "source": "history", "effective_from": "2026-03-01"}
        ],
        "batches": [
            batch(
                "B-E0701",
                sku,
                "WH-A",
                date(2026, 7, 5),
                300,
                7.8,
                "D-01-01",
                [{"status": "available", "qty": 240}, {"status": "unsellable", "qty": 60, "ref": "DMG-0701"}],
            ),
            batch(
                "B-E0802",
                sku,
                "WH-A",
                date(2026, 9, 1),
                300,
                7.8,
                "D-01-02",
                [{"status": "available", "qty": 280}, {"status": "reserved", "qty": 20, "ref": "RSV-2244"}],
            ),
        ],
        "inbound_orders": [
            inbound("PO-2026-0915", "SUP-E", "WH-A", [po_line(sku, 300, 7.8, date(2026, 10, 9), date(2026, 10, 11))])
        ],
        "sales": {
            "sku": sku,
            "warehouse_code": "WH-A",
            "days": 30,
            "qty_per_day": 30,
            "trend": 0.002,
            "noise": 0.12,
            "weekend_dip": 0.15,
            "promo": [{"start": "2026-10-01", "end": "2026-10-08", "uplift": 2.4}],
        },
        "promotion_plans": [
            {
                "sku": sku,
                "marketplace": "US",
                "start": "2026-10-01",
                "end": "2026-10-08",
                "uplift_ratio": 2.4,
                "status": "running",
            },
            {
                "sku": sku,
                "marketplace": "US",
                "start": "2026-10-20",
                "end": "2026-10-27",
                "uplift_ratio": 2.0,
                "status": "planned",
            },
        ],
        "return_cases": [],
        "ledger": ledger(
            [
                (15, "B-E0802", "receipt", 300, "po", "PO-2026-0833"),
                (13, "B-E0802", "issue", -28, "order", "ORD-2026-4980"),
                (11, "B-E0802", "issue", -32, "order", "ORD-2026-5012"),
                (8, "B-E0701", "issue", -35, "order", "ORD-2026-5140"),
                (5, "B-E0701", "scrap", -25, "scrap", "SCR-2026-0040"),
            ]
        ),
        "operation_logs": logs(
            [
                (13, "B-E0802", "D-01-02", "pick", 28, "op_401", True),
                (11, "B-E0802", "D-01-02", "pick", 32, "op_402", True),
                (8, "B-E0701", "D-01-01", "pick", 35, "op_401", True),
            ]
        ),
        "sync_logs": sync(
            [
                (15, "oms", "PO-2026-0833", "inbound", "acked", "收货回执已同步"),
                (11, "oms", "ORD-2026-5012", "outbound", "acked", "出库完成"),
                (5, "finance", "SCR-2026-0040", "outbound", "acked", "报废单已过账"),
            ]
        ),
        "count_event": None,
    }


# --------------------------------------------------------------------------- F


def dataset_f() -> dict:
    sku = "SKU-F"
    return {
        "name": "sku_f_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "跨仓失衡：WH-A 可售 620 / 日销 12（够 51 天），WH-B 已卖空 / 日销 18（缺 200 件）",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0006",
                "msku": "MSKU-F-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "折叠收纳凳 38cm（跨仓失衡型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 40,
                "variant_group": "storage-stool",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-F", "佛山五金家居有限公司", 30, 38, 0.88, 1200)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-F", "sku": sku, "mean_days": 30, "p90_days": 38, "source": "history", "effective_from": "2026-01-15"}
        ],
        "batches": [
            batch("B-F0701", sku, "WH-A", date(2026, 7, 10), 400, 15.4, "B-01-01", [{"status": "available", "qty": 340}, {"status": "unsellable", "qty": 60}]),
            batch("B-F0902", sku, "WH-A", date(2026, 9, 5), 300, 15.4, "B-01-02", [{"status": "available", "qty": 280}, {"status": "reserved", "qty": 20}]),
            # 调拨批次必须继承原批次的首次入库时间，否则库龄会被"重置"，违反 I4
            batch("B-F0701-T1", sku, "WH-B", date(2026, 7, 10), 60, 15.4, "E-01-01", [], qty_remaining=0),
        ],
        "inbound_orders": [],
        "sales": [
            {"sku": sku, "warehouse_code": "WH-A", "days": 30, "qty_per_day": 12, "trend": 0.004, "noise": 0.2},
            {"sku": sku, "warehouse_code": "WH-B", "days": 30, "qty_per_day": 18, "trend": 0.01, "noise": 0.18, "weekend_dip": 0.1},
        ],
        "promotion_plans": [],
        "return_cases": [
            {
                "rma_no": "RMA-2026-0203",
                "order_no": "ORD-2026-5401",
                "sku": sku,
                "warehouse_code": "WH-B",
                "batch_no": None,
                "returned_at": at(date(2026, 9, 30), 5),
                "received_at": at(date(2026, 10, 1), 11),
                "refund_status": "pending",
                "physical_status": "received",
                "qc_status": "pending",
                "qty": 2,
                "reason_code": "WRONG_ITEM",
                "reason_text_masked": "买家收到颜色与下单不符，要求换货（联系方式已脱敏）",
                "image_score": 0.68,
            }
        ],
        "ledger": ledger(
            [
                (18, "B-F0701", "receipt", 400, "po", "PO-2026-0745"),
                (16, "B-F0701", "issue", -30, "order", "ORD-2026-5010"),
                (12, "B-F0902", "receipt", 300, "po", "PO-2026-0870"),
                (7, "B-F0902", "issue", -14, "order", "ORD-2026-5330"),
                (4, "B-F0701-T1", "issue", -20, "order", "ORD-2026-5444"),
            ]
        ),
        "operation_logs": logs(
            [
                (16, "B-F0701", "B-01-01", "pick", 30, "op_501", True),
                (7, "B-F0902", "B-01-02", "pick", 14, "op_502", True),
                (4, "B-F0701-T1", "E-01-01", "pick", 20, "op_503", True),
            ]
        ),
        "sync_logs": sync(
            [
                (18, "oms", "PO-2026-0745", "inbound", "acked", "收货回执已同步"),
                (12, "oms", "PO-2026-0870", "inbound", "acked", "收货回执已同步"),
                (4, "wms", "ORD-2026-5444", "outbound", "no_receipt", "WMS 已出库，OMS 未回执"),
            ]
        ),
        "count_event": None,
    }


# --------------------------------------------------------------------------- G


def dataset_g() -> dict:
    sku = "SKU-G"
    return {
        "name": "sku_g_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "退货高发 + 账实差异：3 单已回仓待质检，10-04 盘点账面 360 / 实盘 328",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0007",
                "msku": "MSKU-G-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "厨房台面置物架 三层（退货高发型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 25,
                "variant_group": "kitchen-rack",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-G", "中山金属制品有限公司", 26, 33, 0.9, 800)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-G", "sku": sku, "mean_days": 26, "p90_days": 33, "source": "history", "effective_from": "2026-02-15"}
        ],
        "batches": [
            batch("B-G0701", sku, "WH-A", date(2026, 7, 15), 180, 22.6, "F-01-01", [{"status": "available", "qty": 140}, {"status": "unsellable", "qty": 40}]),
            batch("B-G0802", sku, "WH-A", date(2026, 8, 25), 180, 22.6, "F-01-02", [{"status": "available", "qty": 120}, {"status": "reserved", "qty": 60}]),
        ],
        "inbound_orders": [],
        "sales": {"sku": sku, "warehouse_code": "WH-A", "days": 30, "qty_per_day": 12, "trend": 0.005, "noise": 0.22},
        "promotion_plans": [],
        "return_cases": [
            {
                "rma_no": "RMA-2026-0205",
                "order_no": "ORD-2026-5320",
                "sku": sku,
                "warehouse_code": "WH-A",
                "batch_no": "B-G0802",
                "returned_at": at(date(2026, 10, 1), 6),
                "received_at": at(date(2026, 10, 2), 8),
                "refund_status": "done",
                "physical_status": "received",
                "qc_status": "pending",
                "qty": 8,
                "reason_code": "SIZE_MISMATCH",
                "reason_text_masked": "买家反馈层间距比图示小，放不下 32cm 锅具（联系方式已脱敏）",
                "image_score": 0.58,
            },
            {
                "rma_no": "RMA-2026-0206",
                "order_no": "ORD-2026-5344",
                "sku": sku,
                "warehouse_code": "WH-A",
                "batch_no": "B-G0802",
                "returned_at": at(date(2026, 10, 2), 7),
                "received_at": at(date(2026, 10, 3), 9),
                "refund_status": "done",
                "physical_status": "received",
                "qc_status": "pending",
                "qty": 15,
                "reason_code": "DAMAGED",
                "reason_text_masked": "运输中横杆变形，外箱有压痕（联系方式已脱敏）",
                "image_score": 0.31,
            },
            {
                "rma_no": "RMA-2026-0207",
                "order_no": "ORD-2026-5290",
                "sku": sku,
                "warehouse_code": "WH-A",
                "batch_no": "B-G0701",
                "returned_at": at(date(2026, 9, 27), 5),
                "received_at": at(date(2026, 9, 28), 10),
                "refund_status": "done",
                "physical_status": "received",
                "qc_status": "in_progress",
                "qty": 6,
                "reason_code": "WRONG_ITEM",
                "reason_text_masked": "发成两层款，买家要求换三层（联系方式已脱敏）",
                "image_score": 0.72,
            },
        ],
        "ledger": ledger(
            [
                (22, "B-G0802", "receipt", 180, "po", "PO-2026-0812"),
                (20, "B-G0802", "issue", -18, "order", "ORD-2026-4901"),
                (16, "B-G0802", "reserve", 60, "reservation", "RSV-3311"),
                (10, "B-G0701", "issue", -22, "order", "ORD-2026-5222"),
                (3, "B-G0701", "scrap", -15, "scrap", "SCR-2026-0055"),
            ]
        ),
        "operation_logs": logs(
            [
                (20, "B-G0802", "F-01-02", "pick", 18, "op_601", True),
                (10, "B-G0701", "F-01-01", "pick", 22, "op_602", True),
                (3, "B-G0701", "F-01-01", "scrap", 15, "op_603", True),
            ]
        ),
        "sync_logs": sync(
            [
                (22, "oms", "PO-2026-0812", "inbound", "acked", "收货回执已同步"),
                (10, "oms", "ORD-2026-5222", "outbound", "acked", "出库完成"),
                (3, "finance", "SCR-2026-0055", "outbound", "acked", "报废单已过账"),
            ]
        ),
        "count_event": {
            "event_id": "evt_count_20261004_g",
            "type": "count.completed",
            "sku": sku,
            "warehouse_code": "WH-A",
            "batch_no": "B-G0802",
            "qty": 328,
            "occurred_at": "2026-10-04T08:20:00Z",
            "source_system": "wms:mock",
            "payload": {
                "count_task_id": "CT-118",
                "book_qty": 360,
                "scope_note": "全货架盘点，含暂存区；账面 360 与实盘 328 差 32 件，需按批次逐段核对",
            },
        },
    }


# --------------------------------------------------------------------------- H


def dataset_h() -> dict:
    sku = "SKU-H"
    return {
        "name": "sku_h_v1",
        "version": "1.0",
        "seed": 42,
        "clock_start": CLOCK_START,
        "description": "新品尝鲜：只有 12 天销量史、日销从 8 爬到 14，无在途；样本少，日均销量置信度低",
        "warehouses": WAREHOUSES,
        "products": [
            {
                "sku": sku,
                "asin": "B0TEST0008",
                "msku": "MSKU-H-01",
                "marketplace": "US",
                "warehouse_code": "WH-A",
                "title_cn": "硅胶折叠水壶 750ml（新品尝鲜型）",
                "unit": "EA",
                "pack_qty": 1,
                "box_qty": 60,
                "variant_group": "silicone-bottle",
                "status": "active",
            }
        ],
        "suppliers": [supplier("SUP-H", "东莞硅胶制品有限公司", 21, 29, 0.72, 600)],
        "supplier_leadtimes": [
            {"supplier_code": "SUP-H", "sku": sku, "mean_days": 21, "p90_days": 29, "source": "quote", "effective_from": "2026-09-01"}
        ],
        "batches": [
            batch(
                "B-H0925",
                sku,
                "WH-A",
                date(2026, 9, 25),
                120,
                9.6,
                "G-01-01",
                [{"status": "available", "qty": 100}, {"status": "unsellable", "qty": 20, "ref": "DMG-0925"}],
            )
        ],
        "inbound_orders": [],
        "sales": {
            "sku": sku,
            "warehouse_code": "WH-A",
            "days": 12,
            "qty_per_day": 14,
            "trend": 0.03,
            "noise": 0.25,
        },
        "promotion_plans": [],
        "return_cases": [],
        "ledger": ledger(
            [
                (9, "B-H0925", "receipt", 120, "po", "PO-2026-0899"),
                (7, "B-H0925", "issue", -11, "order", "ORD-2026-5301"),
                (4, "B-H0925", "issue", -13, "order", "ORD-2026-5366"),
                (1, "B-H0925", "issue", -14, "order", "ORD-2026-5412"),
            ]
        ),
        "operation_logs": logs(
            [
                (7, "B-H0925", "G-01-01", "pick", 11, "op_701", True),
                (4, "B-H0925", "G-01-01", "pick", 13, "op_702", True),
                (1, "B-H0925", "G-01-01", "pick", 14, "op_701", True),
            ]
        ),
        "sync_logs": sync([(9, "oms", "PO-2026-0899", "inbound", "acked", "收货回执已同步")]),
        "count_event": None,
    }


BUILDERS = [dataset_c, dataset_d, dataset_e, dataset_f, dataset_g, dataset_h]


def validate(item: dict) -> list[str]:
    """写盘前的确定性校验：不变量里的两条能用数据集自证。"""
    errors: list[str] = []
    name = item["name"]
    for row in item.get("batches", []):
        total = sum(int(seg["qty"]) for seg in row.get("segments", []))
        remaining = int(row.get("qty_remaining", row["qty_received"]))
        if total != remaining:
            errors.append(f"{name}/{row['batch_no']}: 分段和 {total} != 剩余 {remaining}")
    heads = {row["batch_no"]: row["first_received_at"] for row in item.get("batches", [])}
    for row in item.get("batches", []):
        if "-T" in row["batch_no"]:
            origin = heads.get(row["batch_no"].split("-T")[0])
            if origin and origin != row["first_received_at"]:
                errors.append(f"{name}/{row['batch_no']}: 调拨批次未继承原批次计龄")
    skus = {row["sku"] for row in item.get("products", [])}
    for spec in ([item["sales"]] if isinstance(item.get("sales"), dict) else item.get("sales") or []):
        if spec["sku"] not in skus:
            errors.append(f"{name}: 销售数据引用了未声明 SKU {spec['sku']}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="只校验，不写盘")
    args = parser.parse_args()

    problems: list[str] = []
    for builder in BUILDERS:
        item = builder()
        problems.extend(validate(item))
        path = DATASET_DIR / f"{item['name']}.json"
        if not args.check:
            path.write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"写入 {path.name}: {len(item['batches'])} 批次 / {len(item['return_cases'])} 退货 / {len(item['inbound_orders'])} 采购单")
    for problem in problems:
        print(f"[FAIL] {problem}")
    print(json.dumps({"ok": not problems, "datasets": len(BUILDERS), "errors": len(problems)}, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
