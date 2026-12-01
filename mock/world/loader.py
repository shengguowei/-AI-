"""数据集装载器：把 JSON 数据集灌进业务库，并生成首版快照。

数据集不是"假数据"，而是仿真世界的初始状态：有在途、有预留、有残次、有瑕疵记录，
这样 7 类故障与 14 个场景才有可推进的空间。
"""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from core.db.models import (
    ActionLog,
    ActionRequest,
    AgentRun,
    AiEvalCaseResult,
    AiEvalRun,
    AiEvalSample,
    AiOutcome,
    AiRelease,
    AlertEvent,
    AppFile,
    Approval,
    ApprovalStep,
    Batch,
    BatchSegment,
    ChannelOrder,
    CompetitorCollectJob,
    CompetitorCollectRun,
    CompetitorCollectRunItem,
    CompetitorDaily,
    CompetitorMetric,
    CompetitorReport,
    CompetitorSnapshot,
    CompetitorTarget,
    DiscrepancyCase,
    DiscrepancyHypothesis,
    EventInbox,
    EvidenceItem,
    FbaClaim,
    FbaInventory,
    FbaShipment,
    FbaShipmentLine,
    FinChannelOrder,
    FinExpense,
    FinFixRequest,
    FinFxRate,
    FinInvoice,
    FinLedgerEntry,
    FinPartner,
    FinPaymentRequest,
    FinPeriod,
    FinReceipt,
    FinSettlement,
    IdempotencyKey,
    InboundOrder,
    InboundOrderLine,
    InboundQcCase,
    InboundQcCheck,
    InventoryLedger,
    InventorySnapshot,
    InventorySnapshotLine,
    Listing,
    MetricPoint,
    MockClock,
    MockDataset,
    MockFault,
    NfeInvoice,
    OpsLog,
    OpsTodo,
    OutputRevision,
    PolicyChunk,
    PolicyDoc,
    PriceChangeTask,
    ProductMapping,
    PromotionPlan,
    PurchasePlan,
    QcTask,
    ReturnCase,
    ReviewEvent,
    ReviewItem,
    SalesDaily,
    SequenceCounter,
    ShipmentRule,
    SourcingCandidate,
    StockCount,
    StockCountLine,
    StockScrap,
    StockTransfer,
    Store,
    StoreAuthSession,
    StoreCredential,
    StoreSyncRun,
    Supplier,
    SupplierLeadtime,
    SupplierQuote,
    TaskTicket,
    ToolCall,
    TraceSpan,
    Warehouse,
)
from core.ids import ulid
from core.tools.rag import seed_policy
from mock.world.faults import FAULT_CODES, apply_faults

DATASET_DIR = Path(__file__).resolve().parent.parent / "datasets"

WIPE_ORDER = [
    # 竞品采集作业：明细 → 运行 → 作业，外键方向决定的顺序。
    # 必须一起清，否则重置后旧作业还挂着"上次成功 30 天前"，而快照已经被清空——
    # 页面上看起来像"采集一直在正常跑"，实际一条数据都没有。
    CompetitorCollectRunItem,
    CompetitorCollectRun,
    CompetitorCollectJob,
    # 竞品域：四张表只互相引用（comp_snapshot/metric/report → comp_target），
    # 不被任何业务单据按外键引用，所以可以整组先清。
    # 不放进重置清单的后果很具体：换了数据集之后旧的竞品观测还在，
    # 而新的自家 SKU 已经不存在，报告会拿"别人的历史价格"去比一个空 SKU。
    # 日聚合排在最前：它按 `primary_snapshot_id` 外键引用快照，晚于快照清会被外键拦住。
    CompetitorDaily,
    CompetitorSnapshot,
    CompetitorMetric,
    CompetitorReport,
    CompetitorTarget,
    # 店铺域：三张子表都带 `store.id` 外键（SQLite 已开 PRAGMA foreign_keys），
    # 必须清在 Store 之前。放在最前面是因为它们不引用任何业务单据——
    # 店铺注册表本身被七张表按字符串引用，没有外键，所以先清不会连带别人。
    StoreCredential,
    StoreSyncRun,
    StoreAuthSession,
    Store,
    # 可观测与修订数据先清：它们都引用 run_id，留着就会变成指向已删除运行的孤儿数据，
    # 重置后打开 P8 会看到一堆「点进去啥也没有」的运行记录。
    TraceSpan,
    OutputRevision,
    AlertEvent,
    MetricPoint,
    EvidenceItem,
    # 评测与效果回流记录都引用 run 与快照版本，重置数据集后旧报告指向不存在的
    # 快照与运行，留着会让"上次跑得怎么样 / 建议有没有用"变成不可解释的历史。
    AiEvalCaseResult,
    AiEvalRun,
    AiOutcome,
    ToolCall,
    ActionLog,
    ActionRequest,
    # 审核轨迹引用 review_item（外键），必须先清；事项本身引用 approval 的 id
    # 但是字符串而非外键，所以排在 Approval 前后都行——放在它前面是为了
    # 读顺序时能看出"审核域整体在审批域之前清"。
    ReviewEvent,
    ReviewItem,
    Approval,
    # 审批级次必须跟着审批单一起清：留着会变成指向已删除审批单的孤儿行，
    # 而 `current_step()` 是按 approval_id 查的，孤儿行不影响判断，只脏数据。
    # 但要注意**顺序**：先级次后主单（外键在 MySQL 下是真实的）。
    ApprovalStep,
    # FBA 域：索赔与行明细都引用 fba_shipment（外键），必须在其之前清；
    # 库存快照按 SKU × FC 独立，没有外键，放这里一起清干净。
    FbaClaim,
    FbaShipmentLine,
    FbaShipment,
    FbaInventory,
    IdempotencyKey,
    AgentRun,
    DiscrepancyHypothesis,
    DiscrepancyCase,
    QcTask,
    ReturnCase,
    TaskTicket,
    InventorySnapshotLine,
    InventorySnapshot,
    InventoryLedger,
    EventInbox,
    # 卡点记录与异常单引用 inbound_order_line：必须先清，否则成为指向已删行的孤儿
    InboundQcCase,
    InboundQcCheck,
    InboundOrderLine,
    InboundOrder,
    # 货源域：选品与上架都按 sku 关联，和批次无外键，但清在批次之前更符合"从下游往上游清"
    # 采购计划引用 supplier（外键）并指向采购单号（字符串），清在 Supplier 之前
    PurchasePlan,
    # 商品与运营域：订单 / 规则 / 调价 / 发票 / 日志 / 待办都按字符串引用 sku 与单号，
    # 没有外键约束；清在 Listing 之前，符合"从下游往上游清"的顺序，也让重置后的库
    # 不残留指向已删 listing 的运营日志（那种孤儿行在页面上表现得像"数据还在"）。
    ChannelOrder,
    ShipmentRule,
    PriceChangeTask,
    NfeInvoice,
    OpsLog,
    OpsTodo,
    Listing,
    SourcingCandidate,
    # 库存写单据：明细同时引用 batch（外键）与 stock_count（外键），三张主单都引用 batch。
    # 必须清在 Batch 之前，否则 MySQL 下删不掉批次；SQLite 下虽不报错，但会留下指向
    # 已删批次的单据——重置后打开盘点列表，点进去发现批次号查无此货。
    StockCountLine,
    StockCount,
    StockTransfer,
    StockScrap,
    BatchSegment,
    Batch,
    # 报价单先清：它引用 supplier_id，留着会变成指向已删除供应商的孤儿行
    SupplierQuote,
    SupplierLeadtime,
    Supplier,
    PromotionPlan,
    SalesDaily,
    ProductMapping,
    Warehouse,
    PolicyChunk,
    PolicyDoc,
    # 财务域：先清单据再清往来单位（后者被前者外键引用），
    # 否则 MySQL 下会因外键约束删不掉，SQLite 下则会留下孤儿行。
    FinLedgerEntry,
    FinInvoice,
    FinExpense,
    FinSettlement,
    FinReceipt,
    FinPaymentRequest,
    FinChannelOrder,
    FinPeriod,
    FinFxRate,
    FinPartner,
    # 修正申请单要清在单据之后：它按 `entity_key` 指向请款/结算等单据，
    # 留着不清会让下一次演示一提交就撞上「这张单已有一笔待审批的修正」。
    FinFixRequest,
    # 附件台账：行在库里、文件在磁盘。不清行的话，重置后 `file_no` 从 0001 重新
    # 开始签发，会直接撞上旧行的唯一键；磁盘文件本身不删（它们无害，且删不可逆）。
    AppFile,
    # AI 治理闭环三张表。样本必须清：它是评测的输入集，留着会让"重置后跑评测"
    # 跑出和上次不一样的总数，演示时解释不清。发布台账同理。
    AiEvalSample,
    AiRelease,
    # 计数器最后清零：重置后单号从 0001 重新开始，演示时看着干净
    SequenceCounter,
]


def read_dataset(name: str) -> dict[str, Any]:
    path = DATASET_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"数据集不存在：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def available_datasets() -> list[str]:
    """`mock/datasets/` 下可作为"数据集"装载的 JSON 名。

    `policies.json` 必须排掉：它是制度库的输入，由 `load_policies()` 单独装，
    没有 `name` / `clock_start` 字段。如果只看 `sku_*.json`，`--dataset all`
    就永远装不进竞品基线，新装环境首屏没有竞品可看；而把 glob 直接放成
    `*.json` 又会把 policies 当成数据集，重置当场报错。
    """
    return sorted(path.stem for path in DATASET_DIR.glob("*.json") if path.stem != "policies")


def wipe(session: Session) -> None:
    for model in WIPE_ORDER:
        session.execute(delete(model))
    session.flush()


def _parse_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _as_list(value: Any) -> list[dict[str, Any]]:
    """数据集里同一个字段既可写成对象也可写成数组，统一成数组处理。"""
    if not value:
        return []
    return [value] if isinstance(value, dict) else list(value)


def _sales_series(spec: dict[str, Any], start: datetime, seed: Any) -> list[tuple[date, int]]:
    """把一条销售规格展开成逐日序列。

    四个形态字段都可省略；全省略时结果与旧数据集完全一致（恒定 `qty_per_day`），
    因此既有数据集与场景断言不受影响。给出时：
      trend        近端相对远端的日均增幅（0.01 = 今天比 30 天前高约 30%）
      noise        逐日相对抖动（0.15 = ±15%），用固定种子，可复现
      weekend_dip  周末下滑比例（0.25 = 周六日销量打七五折）
      promo        促销期倍数，形如 [{"start": "...", "end": "...", "uplift": 2.4}]
    """
    days = int(spec.get("days", 30))
    base = float(spec.get("qty_per_day", 0))
    trend = float(spec.get("trend", 0))
    noise = float(spec.get("noise", 0))
    weekend_dip = float(spec.get("weekend_dip", 0))
    promos = [
        (date.fromisoformat(item["start"]), date.fromisoformat(item["end"]), float(item.get("uplift", 1)))
        for item in _as_list(spec.get("promo"))
    ]
    rng = random.Random(f"{seed}:{spec['sku']}:{spec['warehouse_code']}")
    series: list[tuple[date, int]] = []
    for offset in range(days):
        stat_date = start.date() - timedelta(days=offset)
        factor = 1 - trend * offset
        if weekend_dip and stat_date.weekday() >= 5:
            factor *= 1 - weekend_dip
        for begin, end, uplift in promos:
            if begin <= stat_date <= end:
                factor *= uplift
        if noise:
            factor *= 1 + rng.uniform(-noise, noise)
        series.append((stat_date, max(int(round(base * factor)), 0)))
    return series


def load(session: Session, name: str, clock) -> dict[str, Any]:
    data = read_dataset(name)
    if data.get("kind") == "competitor":
        # 竞品快照与 SKU 世界是两种形态：它没有仓库/批次/订单，只有"某天某只竞品
        # 长什么样"。硬塞进下面的 SKU 装载流程，会让每个字段都走 get(..., []) 的
        # 空分支，最后只写出一条 MockDataset 记录、什么数据都没进库。
        from mock.world import competitor_seed

        return competitor_seed.seed_competitor(session, clock, data)
    now = clock.now()
    start = _parse_dt(data.get("clock_start")) if data.get("clock_start") else now
    if data.get("clock_start") and start < now:
        start = now

    warehouses: dict[str, Warehouse] = {}
    for item in data.get("warehouses", []):
        # 多数据集共享同一物理仓：已存在就复用，否则 "load all" 会撞 warehouse.code 唯一键
        row = session.execute(select(Warehouse).where(Warehouse.code == item["code"])).scalar_one_or_none()
        if row is None:
            row = Warehouse(
                id=ulid(),
                code=item["code"],
                name=item["name"],
                region=item.get("region"),
                timezone=item.get("timezone", "UTC"),
                is_primary=bool(item.get("is_primary")),
                active=True,
                created_at=start,
            )
            session.add(row)
        warehouses[row.code] = row

    suppliers: dict[str, Supplier] = {}
    for item in data.get("suppliers", []):
        row = session.execute(select(Supplier).where(Supplier.code == item["code"])).scalar_one_or_none()
        if row is None:
            row = Supplier(
                id=ulid(),
                code=item["code"],
                name=item["name"],
                country=item.get("country"),
                currency=item.get("currency", "USD"),
                leadtime_days_mean=Decimal(str(item.get("leadtime_days_mean", 0))),
                leadtime_days_p90=Decimal(str(item.get("leadtime_days_p90", 0))),
                on_time_rate=Decimal(str(item.get("on_time_rate", 0))),
                moq=item.get("moq"),
                created_at=start,
            )
            session.add(row)
        suppliers[row.code] = row
    session.flush()

    for item in data.get("supplier_leadtimes", []):
        session.add(
            SupplierLeadtime(
                id=ulid(),
                supplier_id=suppliers[item["supplier_code"]].id,
                sku=item.get("sku"),
                mean_days=Decimal(str(item["mean_days"])),
                p90_days=Decimal(str(item.get("p90_days", 0))),
                source=item.get("source", "history"),
                effective_from=date.fromisoformat(item["effective_from"]),
                effective_to=None,
                created_at=start,
            )
        )

    for item in data.get("supplier_quotes", []):
        session.add(
            SupplierQuote(
                id=ulid(),
                quote_no=item["quote_no"],
                supplier_id=suppliers[item["supplier_code"]].id,
                sku=item["sku"],
                currency=item.get("currency", suppliers[item["supplier_code"]].currency or "USD"),
                min_qty=int(item.get("min_qty", 0)),
                unit_price=Decimal(str(item["unit_price"])),
                leadtime_days=Decimal(str(item["leadtime_days"])) if item.get("leadtime_days") is not None else None,
                valid_from=date.fromisoformat(item["valid_from"]),
                valid_to=date.fromisoformat(item["valid_to"]) if item.get("valid_to") else None,
                source=item.get("source", "quote:contract"),
                created_at=start,
            )
        )
    session.flush()

    for item in data.get("products", []):
        session.add(
            ProductMapping(
                id=ulid(),
                sku=item["sku"],
                asin=item.get("asin"),
                msku=item.get("msku"),
                marketplace=item.get("marketplace", "US"),
                warehouse_code=item["warehouse_code"],
                title_cn=item.get("title_cn"),
                unit=item.get("unit", "EA"),
                pack_qty=int(item.get("pack_qty", 1)),
                box_qty=int(item.get("box_qty", 50)),
                variant_group=item.get("variant_group"),
                status=item.get("status", "active"),
                created_at=start,
                updated_at=start,
            )
        )

    for spec in _as_list(data.get("sales")):
        for stat_date, qty in _sales_series(spec, start, data.get("seed", 42)):
            session.add(
                SalesDaily(
                    id=ulid(),
                    sku=spec["sku"],
                    warehouse_code=spec["warehouse_code"],
                    stat_date=stat_date,
                    qty=qty,
                    source_system="bi:mock",
                    snapshot_version=None,
                    created_at=start,
                )
            )

    for item in data.get("promotion_plans", []):
        session.add(
            PromotionPlan(
                id=ulid(),
                sku=item["sku"],
                marketplace=item.get("marketplace", "US"),
                start_date=date.fromisoformat(item["start"]),
                end_date=date.fromisoformat(item["end"]),
                uplift_ratio=Decimal(str(item.get("uplift_ratio", 1))),
                status=item.get("status", "planned"),
                source_system="scm:mock",
                created_at=start,
            )
        )

    batches: dict[str, Batch] = {}
    for item in data.get("batches", []):
        supplier = suppliers.get(item.get("supplier_code", ""))
        batch = Batch(
            id=ulid(),
            batch_no=item["batch_no"],
            sku=item["sku"],
            warehouse_code=item["warehouse_code"],
            first_received_at=_parse_dt(item["first_received_at"]),
            qty_received=int(item["qty_received"]),
            qty_remaining=int(item.get("qty_remaining", item["qty_received"])),
            unit_cost=Decimal(str(item.get("unit_cost", 0))),
            currency=item.get("currency", "USD"),
            supplier_id=supplier.id if supplier else None,
            bin_code=item.get("bin_code"),
            quality_status=item.get("quality_status", "good"),
            created_at=start,
            updated_at=start,
        )
        session.add(batch)
        batches[batch.batch_no] = batch
        session.flush()
        for segment in item.get("segments", []):
            session.add(
                BatchSegment(
                    id=ulid(),
                    batch_id=batch.id,
                    sku=batch.sku,
                    warehouse_code=batch.warehouse_code,
                    sellable_status=segment["status"],
                    qty=int(segment["qty"]),
                    ref=segment.get("ref"),
                    created_at=start,
                )
            )

    for item in data.get("inbound_orders", []):
        order = InboundOrder(
            id=ulid(),
            po_no=item["po_no"],
            supplier_id=suppliers[item["supplier_code"]].id,
            warehouse_code=item["warehouse_code"],
            status=item.get("status", "open"),
            currency=item.get("currency", "USD"),
            created_at=start,
            updated_at=start,
        )
        session.add(order)
        session.flush()
        for line in item.get("lines", []):
            session.add(
                InboundOrderLine(
                    id=ulid(),
                    inbound_order_id=order.id,
                    sku=line["sku"],
                    qty_ordered=int(line["qty_ordered"]),
                    qty_shipped=int(line.get("qty_shipped", 0)),
                    qty_received=int(line.get("qty_received", 0)),
                    unit_cost=Decimal(str(line.get("unit_cost", 0))),
                    expected_arrival_date=date.fromisoformat(line["expected_arrival_date"])
                    if line.get("expected_arrival_date")
                    else None,
                    expected_sellable_date=date.fromisoformat(line["expected_sellable_date"])
                    if line.get("expected_sellable_date")
                    else None,
                    mode=line.get("mode", "sea"),
                    status=line.get("status", "open"),
                    created_at=start,
                    updated_at=start,
                )
            )

    for item in data.get("ledger", []):
        batch = batches[item["batch_no"]]
        occurred = start - timedelta(days=int(item.get("days_ago", 0)))
        session.add(
            InventoryLedger(
                id=ulid(),
                event_id=f"evt_{ulid()}",
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                batch_id=batch.id,
                event_type=item["event_type"],
                qty_delta=int(item["qty_delta"]),
                qty_after=int(batch.qty_remaining) + int(item["qty_delta"]),
                ref_type=item.get("ref_type"),
                ref_no=item.get("ref_no"),
                occurred_at=occurred,
                source_system="wms:mock",
                snapshot_version=None,
                created_at=start,
            )
        )

    for item in data.get("return_cases", []):
        batch = batches.get(item.get("batch_no", ""))
        session.add(
            ReturnCase(
                id=ulid(),
                rma_no=item["rma_no"],
                order_no=item.get("order_no"),
                sku=item["sku"],
                warehouse_code=item["warehouse_code"],
                batch_id=batch.id if batch else None,
                returned_at=_parse_dt(item["returned_at"]) if item.get("returned_at") else None,
                received_at=_parse_dt(item["received_at"]) if item.get("received_at") else None,
                refund_status=item.get("refund_status", "none"),
                physical_status=item.get("physical_status", "not_returned"),
                qc_status=item.get("qc_status", "pending"),
                qty=int(item["qty"]),
                reason_code=item.get("reason_code"),
                reason_text_masked=item.get("reason_text_masked"),
                image_score=Decimal(str(item["image_score"])) if item.get("image_score") is not None else None,
                image_score_source="mock",
                currency=item.get("currency", "USD"),
                created_at=start,
                updated_at=start,
            )
        )

    count_event = data.get("count_event")
    if count_event:
        batch = batches.get(count_event.get("batch_no", ""))
        session.add(
            EventInbox(
                id=ulid(),
                event_id=count_event["event_id"],
                type=count_event["type"],
                sku=count_event.get("sku"),
                warehouse_code=count_event.get("warehouse_code"),
                batch_id=batch.id if batch else None,
                qty=int(count_event.get("qty", 0)),
                payload=count_event.get("payload", {}),
                occurred_at=_parse_dt(count_event["occurred_at"]),
                source_system=count_event.get("source_system", "wms:mock"),
                processed_at=None,
                status="received",
            )
        )

    dataset_row = session.execute(
        select(MockDataset).where(
            MockDataset.name == data["name"], MockDataset.version == data.get("version", "1.0")
        )
    ).scalar_one_or_none()
    if dataset_row is None:
        dataset_row = MockDataset(
            id=ulid(),
            name=data["name"],
            version=data.get("version", "1.0"),
            seed=int(data.get("seed", 42)),
            path=str(DATASET_DIR / f"{name}.json"),
            active=True,
            created_at=start,
        )
        session.add(dataset_row)
    else:
        dataset_row.active = True
    session.flush()
    return {
        "dataset": data["name"],
        "batches": len(batches),
        "products": len(data.get("products", [])),
        "inbound_lines": sum(len(order.get("lines", [])) for order in data.get("inbound_orders", [])),
    }


def ensure_fault_rows(session: Session) -> None:
    existing = {row.code for row in session.execute(select(MockFault)).scalars().all()}
    for code in FAULT_CODES:
        if code not in existing:
            session.add(
                MockFault(
                    id=ulid(),
                    code=code,
                    enabled=False,
                    params={},
                    updated_at=datetime.now(UTC),
                )
            )
    session.flush()


def _expand_requires(names: list[str]) -> list[str]:
    """把数据集声明的 `requires` 补到它自己前面。

    竞品快照绑的是自家 SKU：`--dataset competitor_v1` 若只装竞品，报告里的
    价差会整段变成 `insufficient`，界面只显示"算不出来"，看不出是数据没装够。
    依赖写进数据集而不是写死在代码里，是为了下一份"依附某个 SKU 世界"的基线
    不用再改 loader。
    """
    expanded: list[str] = []
    for name in dict.fromkeys(names):
        for dep in read_dataset(name).get("requires") or []:
            if dep not in expanded and dep not in names:
                expanded.append(dep)
        expanded.append(name)
    return expanded


def _plan_load(names: list[str]) -> tuple[list[str], str]:
    """算出装载顺序与时钟来源。

    竞品排到队尾；`clock_start` 只从非竞品数据集取——它的语义是"这个仿真世界的
    起点"，竞品只是同一世界的一份观测，不该由它决定全库时间。
    """
    expanded = _expand_requires(names)
    kinds = {name: read_dataset(name).get("kind") for name in expanded}
    order = [name for name in expanded if kinds[name] != "competitor"]
    order += [name for name in expanded if kinds[name] == "competitor"]
    return order, order[0]


def reset(
    session: Session,
    clock,
    datasets: list[str] | None = None,
    keep_faults: bool = True,
    reset_clock: bool = True,
) -> dict[str, Any]:
    """清库 → 装载数据集 → 应用故障 → 建首版快照。

    `reset_clock=True`（默认）会把业务时钟拨回数据集起点。
    这是「重置」应有的语义：重置完还停在时间旅行后的第 20 天，
    后面所有用例和演示都会拿着错位的时间基线跑。
    """
    from core.domain import snapshot as snapshot_service

    order, clock_source = _plan_load(datasets or available_datasets() or ["sku_a_v1"])
    fault_state = [(row.code, row.enabled, dict(row.params or {})) for row in session.execute(select(MockFault)).scalars()]
    wipe(session)
    if not keep_faults:
        session.execute(delete(MockFault))
        session.flush()
        fault_state = []

    now = clock.now()
    if reset_clock and order:
        base = read_dataset(clock_source).get("clock_start")
        if base:
            now = _parse_dt(base)
    clock.set(now)
    session.execute(delete(MockClock).where(MockClock.id != "singleton"))
    session.flush()

    loaded = []
    for name in order:
        loaded.append(load(session, name, clock))
    load_policies(session, clock)
    ensure_fault_rows(session)
    if fault_state:
        for code, enabled, params in fault_state:
            row = session.execute(select(MockFault).where(MockFault.code == code)).scalar_one_or_none()
            if row is not None:
                row.enabled = enabled
                row.params = params
        session.flush()
    apply_faults(session, clock)
    # 一次装载多个数据集时，中途版本只是"装了一半"的中间态（P8 会看到一串残缺快照）。
    # 只对最终状态落一版：单数据集仍按原命名，多数据集标 seed:all。
    if loaded:
        label = f"seed:{loaded[0]['dataset']}" if len(loaded) == 1 else f"seed:all({len(loaded)})"
        snapshot_service.create_snapshot(session, clock.now(), generated_by=label)
    session.flush()
    return {"datasets": loaded, "snapshot_version": snapshot_service.current_version(session)}


def load_policies(session: Session, clock) -> int:
    path = DATASET_DIR / "policies.json"
    if not path.exists():
        return 0
    docs = json.loads(path.read_text(encoding="utf-8"))
    seed_policy(session, docs)
    return len(docs)


def seed(session: Session, clock, datasets: list[str] | None = None) -> dict[str, Any]:
    """首次初始化：数据集 + 制度 + 故障字典 + 快照 + 演示业务单。

    不指定数据集时装 `mock/datasets/` 下全部数据集（`policies.json` 除外）——
    演示库里有多形态 SKU，默认只装 sku_a 会让首屏只剩一个样本；竞品基线
    `competitor_v1` 也在这批里，新装环境打开商品页就有竞品可看。

    最后一步补「业务单」是必须的：数据集只给库存与流水，待审批、客服工单、促销方案、
    入库质检这些**人手要处理的东西**原本全靠手动点「生成演示数据」。结果是新装的系统
    每个页面都是空列表，用户第一反应是"这系统啥都没有"，而不是"这里还没数据"。
    基线自带一批单子，页面一打开就有内容可看、有流程可走。
    """
    result = reset(session, clock, datasets=datasets or available_datasets() or ["sku_a_v1"], keep_faults=True)
    from mock.world import (
        catalog_ops_seed,
        chain_seed,
        competitor_seed,
        demo_ops,
        fba_seed,
        fin_seed,
        review_seed,
        store_seed,
    )

    result["demo_ops"] = {
        # 店铺注册表排第一：其余种子往七张表里写 `store_name` 字符串，
        # 先有注册表才能保证这两个取值空间一致，也让店铺管理页在第一次打开时不是空的。
        **store_seed.seed_stores(session, clock),
        **demo_ops.seed_pending_approvals(session, clock),
        **demo_ops.seed_discrepancy_cases(session, clock),
        **demo_ops.seed_service_tickets(session, clock),
        **demo_ops.seed_promotions(session, clock),
        **demo_ops.seed_inbound_qc(session, clock),
        # 采购计划：计划/取消/已转单三种状态各一条，订单信息页打开就有结构。
        **demo_ops.seed_purchase_plans(session, clock),
        # 财务域的请款/结算/流水不依赖任何 Agent 运行，纯基线：没有它，
        # 财务模块三块菜单打开就是空表，而这恰恰是最先被点开的地方。
        **fin_seed.seed_finance(session, clock),
        # FBA 域：货件七种状态 + 索赔 + 库存快照。排在货源之后（要读商品档案），
        # 且必须在快照之后（库存页读的是最新快照，不是批次）。
        **fba_seed.seed_fba(session, clock),
        # 审核台基线：把已终态的审批单回填成"已决策"事项。没有它，审核台上的
        # "已完成"页签和采纳率/抽检指标在演示里全是从 0 开始的空图。
        **review_seed.seed_review(session, clock),
        # 货源链路：选品 → 上架 → 批次回填采购单。
        # 必须排在最后：它要读批次成本来定售价，也要读采购单来给选品填供应商。
        **chain_seed.seed_chain(session, clock),
        # 商品与运营基线：平台订单 / 自发货规则 / 调价队列 / NFe / 运营日志与待办。
        # 必须排在 chain_seed 之后——上架动作会新增 listing，先跑会漏掉新上的那批 SKU，
        # 结果是"商品列表有 8 个 SKU，订单列表只覆盖 5 个"这种对不上的演示。
        **catalog_ops_seed.seed_catalog_ops(session, clock),
        # 竞品报告必须排在最后：`price_gap` 要读自家 listing 的当前价，listing 由
        # chain_seed 在上一行才建好。早一步生成，整段指标都是 insufficient，
        # 界面上看起来像"算法算不出来"，实际是"这个 SKU 还没上架"。
        **competitor_seed.seed_competitor_reports(session, clock),
    }
    return result


def active_datasets(session: Session) -> list[dict[str, Any]]:
    rows = session.execute(select(MockDataset).order_by(MockDataset.created_at, MockDataset.id)).scalars().all()
    return [
        {
            "name": row.name,
            "version": row.version,
            "seed": row.seed,
            "active": row.active,
            "path": row.path,
        }
        for row in rows
    ]
