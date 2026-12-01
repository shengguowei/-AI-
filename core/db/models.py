"""31 张业务表 + 1 张补充表（batch_segment）+ 10 张财务域表 + 1 个视图，对应 05_表设计_v1.md。

财务域 10 张表（`fin_` 前缀）是 2026-11 补齐往来/结算/报告三块菜单时加的，
表清单见文件末尾「财务域」段落；它们与仓储域不共表、只共 `code`，
理由写在那段的注释里。

补充表说明（唯一偏离 DDL 的地方，必须有）：
`inventory_snapshot_line` 需要 available/reserved/unsellable/frozen 四量，而 `batch` 只有
`qty_remaining`。四量的来源是批次分段（一次入库的货可能一部分可售、一部分残次、一部分被
订单预留）。没有这张表，快照四量只能靠硬编码，F4 预留泄漏与 F7 退货未质检两个场景都无法验证。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.db.session import Base

JSONType = JSON().with_variant(JSONB, "postgresql")


def _id() -> Mapped[str]:
    return mapped_column(String(32), primary_key=True)


class Warehouse(Base):
    __tablename__ = "warehouse"
    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(16), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(32))
    timezone: Mapped[str] = mapped_column(String(32), default="UTC")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProductMapping(Base):
    __tablename__ = "product_mapping"
    __table_args__ = (UniqueConstraint("sku", "marketplace", "warehouse_code", name="uk_sku_mkt_wh"),)
    id: Mapped[str] = _id()
    sku: Mapped[str] = mapped_column(String(64))
    asin: Mapped[str | None] = mapped_column(String(32))
    msku: Mapped[str | None] = mapped_column(String(96))
    marketplace: Mapped[str] = mapped_column(String(8))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    title_cn: Mapped[str | None] = mapped_column(String(200))
    unit: Mapped[str] = mapped_column(String(8), default="EA")
    pack_qty: Mapped[int] = mapped_column(Integer, default=1)
    box_qty: Mapped[int] = mapped_column(Integer, default=50)
    variant_group: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Supplier(Base):
    __tablename__ = "supplier"
    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    country: Mapped[str | None] = mapped_column(String(8))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    leadtime_days_mean: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    leadtime_days_p90: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    on_time_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    moq: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SupplierLeadtime(Base):
    __tablename__ = "supplier_leadtime"
    id: Mapped[str] = _id()
    supplier_id: Mapped[str] = mapped_column(String(32), ForeignKey("supplier.id"))
    sku: Mapped[str | None] = mapped_column(String(64))
    mean_days: Mapped[Decimal] = mapped_column(Numeric(6, 2))
    p90_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    source: Mapped[str] = mapped_column(String(32), default="history")
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SupplierQuote(Base):
    """供应商报价单（PO-09 比价的数据来源）。

    为什么必须单独一张表，而不是在 `supplier` 上加列：
    ① 供应商档案回答"这家是谁"（交期均值、MOQ、准时率历史），报价回答"这一单多少钱"，
       两者更新频率完全不同——档案按季度改，报价有有效期；
    ② 同一家对同一 SKU 可以同时有多张有效报价（不同起订量阶梯），这是平面列表达不了的；
    ③ 报价过期必须**可追溯**：过期了也不能删，否则"当时为什么选它"就答不上来。

    **`valid_to` 是这张表最要紧的列。** 过期报价不参与比价，但不能从界面上消失：
    采购员看到"某家 11.20 却没进候选"，必须能看出是因为报价过期了，而不是界面漏了它。
    """

    __tablename__ = "supplier_quote"
    # 同一家、同一 SKU、同一阶梯、同一生效日只能有一版报价；重复录入直接报错，
    # 而不是让"用哪一版"变成玄学。
    __table_args__ = (
        UniqueConstraint("supplier_id", "sku", "min_qty", "valid_from", name="uk_quote_supplier_sku_tier"),
        Index("ix_quote_sku_valid", "sku", "valid_from", "valid_to"),
    )
    id: Mapped[str] = _id()
    quote_no: Mapped[str] = mapped_column(String(48), unique=True)
    supplier_id: Mapped[str] = mapped_column(String(32), ForeignKey("supplier.id"))
    sku: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # 阶梯起订量：min_qty 是该档位的门槛，取 min_qty <= 下单量 的最高档。
    # 0 表示无门槛（散单价）。
    min_qty: Mapped[int] = mapped_column(Integer, default=0)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    # 报价单承诺的交期。缺省时用 supplier 档案里的 mean_days 兜底，
    # 但口径必须明示：报价承诺比历史均值更有约束力，两者不能混着比。
    leadtime_days: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    valid_from: Mapped[date] = mapped_column(Date)
    # NULL = 长期有效（开口合约）；有值时 valid_to < today 即为过期报价。
    valid_to: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(32), default="quote:manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SalesDaily(Base):
    __tablename__ = "sales_daily"
    __table_args__ = (UniqueConstraint("sku", "warehouse_code", "stat_date", name="uk_sales_sku_wh_date"),)
    id: Mapped[str] = _id()
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    stat_date: Mapped[date] = mapped_column(Date)
    qty: Mapped[int] = mapped_column(Integer)
    source_system: Mapped[str] = mapped_column(String(32), default="bi:mock")
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PromotionPlan(Base):
    __tablename__ = "promotion_plan"
    id: Mapped[str] = _id()
    sku: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    uplift_ratio: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("1.00"))
    status: Mapped[str] = mapped_column(String(16), default="planned")
    source_system: Mapped[str] = mapped_column(String(32), default="scm:mock")
    # 2026-11 补「商品折扣」菜单时加的：促销活动（uplift_ratio）描述的是**销量倍数**，
    # 折扣描述的是**价格**。两者不能互推——打折不一定带来等比例的销量提升，
    # 而销量预测模型用的正是 uplift_ratio。混成一个字段，等于把营销判断当成了数学恒等式。
    discount_type: Mapped[str | None] = mapped_column(String(8))  # percent / amount
    discount_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    discount_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Batch(Base):
    __tablename__ = "batch"
    id: Mapped[str] = _id()
    batch_no: Mapped[str] = mapped_column(String(32), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    first_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    qty_received: Mapped[int] = mapped_column(Integer)
    qty_remaining: Mapped[int] = mapped_column(Integer)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    supplier_id: Mapped[str | None] = mapped_column(String(32))
    inbound_order_id: Mapped[str | None] = mapped_column(String(32))
    bin_code: Mapped[str | None] = mapped_column(String(24))
    quality_status: Mapped[str] = mapped_column(String(16), default="good")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BatchSegment(Base):
    """补充表：批次库存分段（available / reserved / frozen / unsellable）。"""

    __tablename__ = "batch_segment"
    id: Mapped[str] = _id()
    batch_id: Mapped[str] = mapped_column(String(32), ForeignKey("batch.id"))
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    sellable_status: Mapped[str] = mapped_column(String(16))  # available/reserved/frozen/unsellable
    qty: Mapped[int] = mapped_column(Integer)
    ref: Mapped[str | None] = mapped_column(String(48))  # 预留单号 / 残次单号
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InventorySnapshot(Base):
    __tablename__ = "inventory_snapshot"
    id: Mapped[str] = _id()
    snapshot_version: Mapped[str] = mapped_column(String(32), unique=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    scope_sku: Mapped[str | None] = mapped_column(String(64))
    scope_warehouse: Mapped[str | None] = mapped_column(String(16))
    generated_by: Mapped[str] = mapped_column(String(32))
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InventorySnapshotLine(Base):
    __tablename__ = "inventory_snapshot_line"
    id: Mapped[str] = _id()
    snapshot_id: Mapped[str] = mapped_column(String(32), ForeignKey("inventory_snapshot.id"))
    batch_id: Mapped[str] = mapped_column(String(32), ForeignKey("batch.id"))
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    available_qty: Mapped[int] = mapped_column(Integer, default=0)
    reserved_qty: Mapped[int] = mapped_column(Integer, default=0)
    unsellable_qty: Mapped[int] = mapped_column(Integer, default=0)
    frozen_qty: Mapped[int] = mapped_column(Integer, default=0)
    in_transit_qty: Mapped[int] = mapped_column(Integer, default=0)
    age_days: Mapped[int] = mapped_column(Integer, default=0)
    age_days_platform: Mapped[int | None] = mapped_column(Integer)
    first_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    quality_flag: Mapped[str] = mapped_column(String(16), default="ok")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InventoryLedger(Base):
    __tablename__ = "inventory_ledger"
    id: Mapped[str] = _id()
    event_id: Mapped[str] = mapped_column(String(48), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    event_type: Mapped[str] = mapped_column(String(24))
    qty_delta: Mapped[int] = mapped_column(Integer)
    qty_after: Mapped[int] = mapped_column(Integer)
    ref_type: Mapped[str | None] = mapped_column(String(24))
    ref_no: Mapped[str | None] = mapped_column(String(48))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_system: Mapped[str] = mapped_column(String(32))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# 库存单据共用的状态集合。三个单据（盘点/调拨/报损）走同一台状态机，
# 所以常量放在一起而不是各写一遍——各写一遍的下场是某天改了一处忘了另一处，
# 于是"报损单能改而调拨单不能改"这种说不通的差异。
#   counting  → 只有盘点有：正在录实盘数，可以反复改
#   submitted → 已提交审批，单据冻结（此时改数量等于绕过审批）
#   approved  → 审批通过但还没执行
#   applied   → 已落库（终态，不可回退）
#   rejected / cancelled → 终态
STOCK_DOC_STATUSES: tuple[str, ...] = (
    "counting",
    "submitted",
    "approved",
    "applied",
    "rejected",
    "cancelled",
)

STOCK_DOC_OPEN_STATUSES: tuple[str, ...] = ("counting", "submitted", "approved")


class StockCount(Base):
    """盘点单。

    为什么按**批次**盘而不是按 SKU 盘：本系统里库龄挂在批次上（`first_received_at`），
    按 SKU 汇总盘出来的差异没法归到批次，也就没法算"少的是老货还是新货"。
    批次盘更细，但差异能直接落到批次，库龄报表才不失真。
    """

    __tablename__ = "stock_count"
    id: Mapped[str] = _id()
    count_no: Mapped[str] = mapped_column(String(48), unique=True)
    warehouse_code: Mapped[str] = mapped_column(String(16))
    # 只盘某几个 SKU 时填；空表示全仓盘
    scope_sku: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="counting")
    book_qty: Mapped[int] = mapped_column(Integer, default=0)
    counted_qty: Mapped[int] = mapped_column(Integer, default=0)
    diff_qty: Mapped[int] = mapped_column(Integer, default=0)
    diff_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    reason: Mapped[str | None] = mapped_column(Text)
    approval_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_version: Mapped[str] = mapped_column(String(32), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str | None] = mapped_column(Text)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StockCountLine(Base):
    """盘点明细：一行 = 一个批次。

    `counted_qty` 为 NULL 表示"这一行还没盘"，与「盘了、数是 0」是两件事。
    混为一谈的后果是：漏盘的批次被当成全丢，一次盘点凭空写出几十条盘亏。
    """

    __tablename__ = "stock_count_line"
    id: Mapped[str] = _id()
    count_id: Mapped[str] = mapped_column(String(32), ForeignKey("stock_count.id"))
    batch_id: Mapped[str] = mapped_column(String(32), ForeignKey("batch.id"))
    batch_no: Mapped[str] = mapped_column(String(32))
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    book_qty: Mapped[int] = mapped_column(Integer, default=0)
    counted_qty: Mapped[int | None] = mapped_column(Integer)
    diff_qty: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StockTransfer(Base):
    """调拨单：同一 SKU 从一个仓转到另一个仓。

    只做「仓间转移」，不做「所有权转移」。跨主体调拨涉及货权与转移定价，
    是另一个量级的问题，这里不假装支持。
    """

    __tablename__ = "stock_transfer"
    id: Mapped[str] = _id()
    transfer_no: Mapped[str] = mapped_column(String(48), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    from_warehouse: Mapped[str] = mapped_column(String(16))
    to_warehouse: Mapped[str] = mapped_column(String(16))
    batch_id: Mapped[str] = mapped_column(String(32), ForeignKey("batch.id"))
    from_batch_no: Mapped[str] = mapped_column(String(32))
    # 执行时才生成：目标仓可能已经有同名批次，编号要看当时的情况
    to_batch_no: Mapped[str | None] = mapped_column(String(32))
    qty: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="submitted")
    reason: Mapped[str | None] = mapped_column(Text)
    approval_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_version: Mapped[str] = mapped_column(String(32), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StockScrap(Base):
    """报损单。

    `segment` 是必填而不是默认 `available`：报废残次货和报废正品是两件事，
    前者从 `unsellable` 扣、后者从 `available` 扣。默认值会让"报损"在
    残次货上报错、在正品上悄悄扣对，等到对账时才发现扣错了池子。
    """

    __tablename__ = "stock_scrap"
    id: Mapped[str] = _id()
    scrap_no: Mapped[str] = mapped_column(String(48), unique=True)
    batch_id: Mapped[str] = mapped_column(String(32), ForeignKey("batch.id"))
    batch_no: Mapped[str] = mapped_column(String(32))
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    segment: Mapped[str] = mapped_column(String(16), default="available")
    qty: Mapped[int] = mapped_column(Integer)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    reason: Mapped[str] = mapped_column(Text)
    # 破损照片 / 保险理赔单，指向 app_file.file_no
    attachment_no: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="submitted")
    approval_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_version: Mapped[str] = mapped_column(String(32), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboundOrder(Base):
    __tablename__ = "inbound_order"
    id: Mapped[str] = _id()
    po_no: Mapped[str] = mapped_column(String(48), unique=True)
    supplier_id: Mapped[str] = mapped_column(String(32), ForeignKey("supplier.id"))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="open")
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboundOrderLine(Base):
    __tablename__ = "inbound_order_line"
    id: Mapped[str] = _id()
    inbound_order_id: Mapped[str] = mapped_column(String(32), ForeignKey("inbound_order.id"))
    sku: Mapped[str] = mapped_column(String(64))
    qty_ordered: Mapped[int] = mapped_column(Integer)
    qty_shipped: Mapped[int] = mapped_column(Integer, default=0)
    qty_received: Mapped[int] = mapped_column(Integer, default=0)
    qty_open: Mapped[int] = mapped_column(Integer, Computed("qty_ordered - qty_received", persisted=True))
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    expected_arrival_date: Mapped[date | None] = mapped_column(Date)
    expected_sellable_date: Mapped[date | None] = mapped_column(Date)
    mode: Mapped[str] = mapped_column(String(16), default="sea")
    status: Mapped[str] = mapped_column(String(16), default="open")
    # 入库质检卡点状态机（见 core/qc/gates.py）。
    # 之所以挂在「入库行」而不是「批次」：发货前那四关发生时批次还不存在
    # （货还在工厂），挂批次等于要求先有结果再有过程。
    #
    # server_default 不是冗余：这两列是迁移补上去的，老库的列天然可空，
    # 而 create_all 建出的新库是 NOT NULL。没有库级默认值时，回滚到旧版本后
    # 旧代码的 INSERT 不带这两列，新库直接 IntegrityError——同一个版本，回滚在
    # 老库上能过、在新库上炸。默认值必须与 Python 侧一致，否则回滚写进来的
    # 行会和正常写入的行语义不同。见 scripts/migrate_drill.py --rollback。
    qc_state: Mapped[str] = mapped_column(String(24), default="pre_ship_qc", server_default="pre_ship_qc")
    # 第几轮质检。拒收转运返工后货件要重建，之前那一轮的检查结论不能继续算数
    # （标签/包装可能已经换了），所以整轮作废、从第 1 关重新来。
    # 用轮次而不是删旧记录：删了就查不出"上一轮到底哪一关没过"。
    qc_cycle: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboundQcCheck(Base):
    """一个卡点的一次检查记录。

    保留 `attempt_no` 而不是覆盖写：返工后重检必须能和第一次的结论并存，
    否则事后无法回答"这张标是谁判不合格、返工后是谁放行的"。
    同一行同一卡点同一轮唯一，防止双击重复提交产生两条互相矛盾的结论。
    """

    __tablename__ = "inbound_qc_check"
    __table_args__ = (
        UniqueConstraint("line_id", "gate_code", "cycle_no", "attempt_no", name="uk_qc_check_line_gate_cycle_attempt"),
        Index("ix_qc_check_line", "line_id"),
    )
    id: Mapped[str] = _id()
    line_id: Mapped[str] = mapped_column(String(32), ForeignKey("inbound_order_line.id"))
    inbound_order_id: Mapped[str] = mapped_column(String(32))
    sku: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(16))  # pre_ship / receiving
    gate_code: Mapped[str] = mapped_column(String(32))
    seq_no: Mapped[int] = mapped_column(Integer, default=0)
    cycle_no: Mapped[int] = mapped_column(Integer, default=1)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    result: Mapped[str] = mapped_column(String(8), default="pending")  # pass / fail / na
    evidence: Mapped[Any] = mapped_column(JSONType, default=dict)
    note: Mapped[str | None] = mapped_column(Text)
    checked_by: Mapped[str] = mapped_column(String(48))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboundQcCase(Base):
    """卡点异常单：不合格之后必须有一条可追踪的处置线。

    三条回流路径不是三种标签，而是三种不同的下一步：
    - rework：自家能修（重贴标/换箱/补包装），修完回到同一卡点重检；
    - investigation：自家修不了，要找平台/承运商（STN、EPOD、货件调查）；
    - rejection：货进不去（拒收/严重破损），只能转运海外仓返工后重建货件。
    """

    __tablename__ = "inbound_qc_case"
    __table_args__ = (Index("ix_qc_case_status", "status", "opened_at"),)
    id: Mapped[str] = _id()
    case_no: Mapped[str] = mapped_column(String(48), unique=True)
    line_id: Mapped[str] = mapped_column(String(32), ForeignKey("inbound_order_line.id"))
    sku: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(16))
    gate_code: Mapped[str] = mapped_column(String(32))
    route: Mapped[str] = mapped_column(String(16))  # rework / investigation / rejection
    reason_code: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(Text)
    # 返工/调查完成后回到哪个卡点重检。默认就是出错的那个卡点。
    reopen_gate: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="open")  # open / resolved
    resolution: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[Any] = mapped_column(JSONType, default=dict)
    opened_by: Mapped[str] = mapped_column(String(48))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(48))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DiscrepancyCase(Base):
    __tablename__ = "discrepancy_case"
    __table_args__ = (Index("ix_disc_detected", "detected_at"),)
    id: Mapped[str] = _id()
    case_no: Mapped[str] = mapped_column(String(48), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(16))
    book_qty: Mapped[int] = mapped_column(Integer)
    actual_qty: Mapped[int] = mapped_column(Integer)
    diff_qty: Mapped[int] = mapped_column(Integer)
    diff_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    duration_days: Mapped[int] = mapped_column(Integer, default=0)
    trust_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    status: Mapped[str] = mapped_column(String(16), default="open")
    resolution: Mapped[str | None] = mapped_column(String(32))
    run_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DiscrepancyHypothesis(Base):
    __tablename__ = "discrepancy_hypothesis"
    __table_args__ = (UniqueConstraint("case_id", "rank_no", name="uk_hyp_case_rank"),)
    id: Mapped[str] = _id()
    case_id: Mapped[str] = mapped_column(String(32), ForeignKey("discrepancy_case.id"))
    code: Mapped[str] = mapped_column(String(32))
    statement: Mapped[str] = mapped_column(Text)
    score: Mapped[Decimal] = mapped_column(Numeric(5, 4))
    rank_no: Mapped[int] = mapped_column(Integer)
    support_refs: Mapped[Any] = mapped_column(JSONType, default=list)
    falsify_if: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReturnCase(Base):
    __tablename__ = "return_case"
    __table_args__ = (Index("ix_return_created", "created_at"),)
    id: Mapped[str] = _id()
    rma_no: Mapped[str] = mapped_column(String(48), unique=True)
    order_no: Mapped[str | None] = mapped_column(String(48))
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refund_status: Mapped[str] = mapped_column(String(16), default="none")
    physical_status: Mapped[str] = mapped_column(String(16), default="not_returned")
    qc_status: Mapped[str] = mapped_column(String(16), default="pending")
    qty: Mapped[int] = mapped_column(Integer)
    reason_code: Mapped[str | None] = mapped_column(String(32))
    reason_text_masked: Mapped[str | None] = mapped_column(Text)
    image_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    image_score_source: Mapped[str | None] = mapped_column(String(32), default="mock")
    proposed_grading: Mapped[str | None] = mapped_column(String(16))
    proposed_qty: Mapped[int | None] = mapped_column(Integer)
    final_grading: Mapped[str | None] = mapped_column(String(16))
    final_qty: Mapped[int | None] = mapped_column(Integer)
    net_recovery: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    run_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class QcTask(Base):
    __tablename__ = "qc_task"
    id: Mapped[str] = _id()
    return_case_id: Mapped[str] = mapped_column(String(32), ForeignKey("return_case.id"))
    status: Mapped[str] = mapped_column(String(16), default="open")
    assignee: Mapped[str | None] = mapped_column(String(64))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# 审批单「还在等人处理」的状态集合。
#
# `partially_approved`（部分通过）必须算进来：三级单批到第二级时，它既不是
# pending 也不是终态。所有按 `status == "pending"` 统计待办的地方都会漏掉它，
# 于是单据还在、审批链还在等人，却从每个人的待办列表里消失了——最典型的"卡单"。
#
# 放在模型这一层，是因为它描述的是 schema 里的状态语义，不是某个业务流程的局部约定；
# 统计、告警、工作台、审计各用各的查询，但必须认同同一份状态集合。
OPEN_APPROVAL_STATUSES: tuple[str, ...] = ("pending", "partially_approved")


class Approval(Base):
    __tablename__ = "approval"
    __table_args__ = (
        CheckConstraint(
            "status <> 'rejected' OR length(coalesce(reject_reason,'')) >= 5", name="ck_reject_reason"
        ),
    )
    id: Mapped[str] = _id()
    approval_no: Mapped[str] = mapped_column(String(48), unique=True)
    biz_type: Mapped[str] = mapped_column(String(32))
    biz_id: Mapped[str] = mapped_column(String(32))
    # 32 而不是 16：`partially_approved`（部分通过）是 18 字符，三级审批走到第二级时
    # 必然出现。SQLite 不校验长度，PG 会直接拒——这条只有真跑 PG 才会发现。
    status: Mapped[str] = mapped_column(String(32), default="pending")
    requested_by: Mapped[str] = mapped_column(String(64))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reject_reason: Mapped[str | None] = mapped_column(Text)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    currency: Mapped[str | None] = mapped_column(String(3))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    snapshot_version: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ApprovalRule(Base):
    """审批规则：某类单据「从多少金额起」需要哪一级、由谁来批。

    `min_amount` 是**阈值**而不是区间上界：1 级永远生效（阈值 0），2 级从 5,000 起生效，
    3 级从 20,000 起生效。所以 6,000 的单会依次落 2 级、25,000 的单落 3 级——
    金额越大签字越多，这条链是"累加"而不是"分流"。

    为什么不做成「区间 → 角色链」的 JSON 配置：区间配置在边界上必然出现
    「5,000 落在哪一段」的歧义（闭区间还是开区间），而阈值只有一个比较方向，
    不会出现"刚好 5,000 谁都管不着"的空档。
    """

    __tablename__ = "approval_rule"
    __table_args__ = (UniqueConstraint("biz_type", "level", name="uk_rule_biz_level"),)
    id: Mapped[str] = _id()
    biz_type: Mapped[str] = mapped_column(String(32))
    level: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(32))
    min_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ApprovalStep(Base):
    """审批单的一级。一张单有几级，取决于提交时的金额与规则表。

    单独建表而不是把步骤塞进 `approval.payload`：每一级都要独立记录
    「谁、什么时候、批还是驳、说了什么」，这些是审计要素，必须能按级查、
    能加唯一键（同一张单同一级只能有一条）。塞进 JSON 之后，这些约束都做不了。
    """

    __tablename__ = "approval_step"
    __table_args__ = (
        UniqueConstraint("approval_id", "level", name="uk_step_approval_level"),
        Index("ix_step_approval_status", "approval_id", "status"),
    )
    id: Mapped[str] = _id()
    approval_id: Mapped[str] = mapped_column(String(32))
    level: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(32))
    # pending / approved / rejected / skipped（驳回后其余级置 skipped，不是删除：
    # 删掉就看不出"这张单本来要三级"，事后无法复盘审批链是否配得过长）
    status: Mapped[str] = mapped_column(String(16), default="pending")
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ActionRequest(Base):
    __tablename__ = "action_request"
    # 列表默认按 status 过滤、按 created_at 倒序；没有复合索引时数据量一大就全表扫
    __table_args__ = (Index("ix_action_status_created", "status", "created_at"),)
    id: Mapped[str] = _id()
    action_no: Mapped[str] = mapped_column(String(48), unique=True)
    action_type: Mapped[str] = mapped_column(String(32))
    agent: Mapped[str | None] = mapped_column(String(32))
    run_id: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[Any] = mapped_column(JSONType, default=dict)
    # 同 approval.status：`partially_approved`(18) 会写进这里
    status: Mapped[str] = mapped_column(String(32), default="draft")
    risk_level: Mapped[str] = mapped_column(String(8), default="medium")
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=True)
    approval_id: Mapped[str | None] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(96), unique=True)
    snapshot_version: Mapped[str] = mapped_column(String(32))
    receipt: Mapped[Any | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IdempotencyKey(Base):
    __tablename__ = "idempotency_key"
    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    scope: Mapped[str] = mapped_column(String(32))
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[Any | None] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(String(16), default="in_progress")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AgentRun(Base):
    __tablename__ = "agent_run"
    # 指标窗口按墙钟 created_at 过滤，没有索引时窗口查询会退化成全表扫
    __table_args__ = (Index("ix_run_created", "created_at"),)
    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(String(32), unique=True)
    agent: Mapped[str] = mapped_column(String(32))
    agent_version: Mapped[str] = mapped_column(String(16))
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    status: Mapped[str] = mapped_column(String(16), default="queued")
    input: Mapped[Any] = mapped_column(JSONType, default=dict)
    output: Mapped[Any | None] = mapped_column(JSONType)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(48))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0)
    # —— 结果可还原四件套：这次结果由「哪个提示词的哪一版 + 哪个模型」写出来 ——
    # 没有这四列，"上周的结论和今天不一样"只能归因于模型抽风，查不下去。
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    prompt_digest: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    model_provider: Mapped[str | None] = mapped_column(String(32))
    # 模型尝试链：[{attempt, model, provider, status, error, duration_ms}]。
    # 回退不能只记"成功"——换了模型等于换了输出风格与评分尺度，必须可见。
    llm_attempts: Mapped[Any | None] = mapped_column(JSONType)
    # —— 任务可靠性四件套（对"服务重启任务即丢"的正面回答）——
    # 幂等键：同一把 key 重复提交不该再花一次模型钱
    idempotency_key: Mapped[str | None] = mapped_column(String(96))
    # 第几次尝试。重试不是"再点一次"，而是同一件事的第 N 次，必须能串起来看
    # 三列的 server_default 见 inbound_order_line.qc_state 的说明：为了让新库
    # 也能承受代码回滚（旧代码不会写这三列）。
    attempt_no: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, server_default=text("3"))
    # 超时预算（毫秒）。同步执行中断不了，但超没超必须留痕，否则 SLA 违约是隐形的
    timeout_ms: Mapped[int | None] = mapped_column(Integer)
    # 取消是"请求"，不是"立即生效"：同步跑的任务只能在本轮结束后停手
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 重试链：指向被重试的那次 run，用来回答"这次是第几次、上次为什么失败"
    retry_of: Mapped[str | None] = mapped_column(String(32))
    # —— 模型路由留痕（阶段 6）——
    # 策略来源（profile/override/default）与可读理由。没有这两列，
    # "这次为什么是它写的、为什么没换便宜的"只能靠猜。
    routing_policy: Mapped[str | None] = mapped_column(String(16))
    routing_reason: Mapped[str | None] = mapped_column(String(240))
    # 本次生效的单次成本上限。上限随任务画像变化，不落库就无法复盘"当时按什么标准卡的"
    cost_cap_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 墙钟时间：指标窗口必须按真实时间统计。业务时钟可被 Mock 拨到过去，
    # 用它过滤监控数据会导致「时间旅行后监控全空」这种假故障。
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolCall(Base):
    __tablename__ = "tool_call"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uk_tool_run_seq"),
        Index("ix_tool_run", "run_id", "seq"),
    )
    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(String(32))
    seq: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String(64))
    tool_type: Mapped[str] = mapped_column(String(16))
    args: Mapped[Any] = mapped_column(JSONType, default=dict)
    ok: Mapped[bool] = mapped_column(Boolean)
    error_code: Mapped[str | None] = mapped_column(String(48))
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    result_digest: Mapped[str | None] = mapped_column(String(64))
    source_system: Mapped[str | None] = mapped_column(String(32))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CircuitState(Base):
    """外部依赖熔断状态。

    为什么要把状态落库而不是放内存：熔断的意义是"这个依赖正在坏"，
    多进程部署时每个进程各记一份就会出现"这个实例已经断供、那个实例还在猛打"，
    重启一次还能把半开的探测计数清零。落库之后它才是系统级事实。

    粒度按工具名而不是数据源：调用发生之前拿不到 source_system，
    而熔断必须在调用之前生效——否则"快速失败"就只是少跑一次 handler，
    该等的三秒超时一秒都没少。
    """

    __tablename__ = "circuit_state"
    id: Mapped[str] = _id()
    # tool:<name>
    key: Mapped[str] = mapped_column(String(64), unique=True)
    state: Mapped[str] = mapped_column(String(16), default="closed")  # closed / open / half_open
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    threshold: Mapped[int] = mapped_column(Integer, default=5)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=60)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 半开放行过的探测次数：探测失败要立刻回到 open，不能让第二个请求也跟着打进去
    probe_inflight: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str | None] = mapped_column(String(200))
    tripped_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiOutcome(Base):
    """业务效果回流：这条建议，人是怎么用的，用了之后有没有用。

    离线评测只能证明"建议算得对"，证明不了"建议有用"。这张表补的正是后者：
    决策（照做 / 改了再做 / 拒绝）、决策当下的指标基线、复盘时的实际指标、判定。

    两个不能省的字段：
    - `changes`：改了哪几个字段、改前改后。「照做」和「打六折照做」是两种反馈，
      混在一起会让"建议系统性偏高"这个最有价值的信号彻底丢失；
    - `baseline`：必须在决策当下抓。事后补的基线等于挑好看的数字，是自己给自己打分。
    """

    __tablename__ = "ai_outcome"
    __table_args__ = (Index("ix_outcome_agent_created", "agent", "created_at"),)
    id: Mapped[str] = _id()
    outcome_no: Mapped[str] = mapped_column(String(32), unique=True)
    run_id: Mapped[str | None] = mapped_column(String(32))
    agent: Mapped[str] = mapped_column(String(32))
    entity_type: Mapped[str] = mapped_column(String(24))  # sku / case / warehouse
    entity_key: Mapped[str] = mapped_column(String(64))
    # adopted / modified / rejected / expired
    decision: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(Text)
    # [{"field": "qty", "before": 800, "after": 600}]：改了什么比"改了"重要得多
    changes: Mapped[Any | None] = mapped_column(JSONType)
    # 决策当下抓的指标，事后不许补
    baseline: Mapped[Any | None] = mapped_column(JSONType)
    actual: Mapped[Any | None] = mapped_column(JSONType)
    # pending / effective / ineffective / unknown
    verdict: Mapped[str] = mapped_column(String(16), default="pending")
    verdict_note: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    measured_by: Mapped[str | None] = mapped_column(String(64))
    measured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AiEvalRun(Base):
    """一次离线评测运行。

    为什么落库而不是只在 CI 里跑：模型、提示词、数据快照三者任一变化都可能改变
    结论质量，没有历史基线就无法回答"这次比上次好还是差"。评测报告必须可回溯，
    否则"质量下降禁止上线"这条门禁就是一句口号。
    """

    __tablename__ = "ai_eval_run"
    __table_args__ = (Index("ix_eval_run_created", "created_at"),)
    id: Mapped[str] = _id()
    run_no: Mapped[str] = mapped_column(String(32), unique=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # manual / schedule / ci
    actor: Mapped[str | None] = mapped_column(String(64))
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    llm_model: Mapped[str | None] = mapped_column(String(64))
    llm_mode: Mapped[str | None] = mapped_column(String(16))  # live / null
    case_total: Mapped[int] = mapped_column(Integer, default=0)
    case_passed: Mapped[int] = mapped_column(Integer, default=0)
    case_failed: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0)
    degraded_count: Mapped[int] = mapped_column(Integer, default=0)
    # 本次评测涉及的提示词版本与模型，换版本后能一眼看出"是不是换了提示词才挂的"
    provenance: Mapped[Any | None] = mapped_column(JSONType)
    verdict: Mapped[str] = mapped_column(String(16), default="pass")  # pass / warn / block
    summary: Mapped[Any | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AiEvalCaseResult(Base):
    """单条评测用例的结果。失败项明细进 `failures`，只存 ok/fail 等于没排查线索。"""

    __tablename__ = "ai_eval_case_result"
    __table_args__ = (Index("ix_eval_case_run", "run_no"),)
    id: Mapped[str] = _id()
    run_no: Mapped[str] = mapped_column(String(32))
    case_no: Mapped[str] = mapped_column(String(48))
    agent: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))  # run：触发一次运行；static：复用同 Agent 的运行输出做静态检查
    title: Mapped[str | None] = mapped_column(String(200))
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    failures: Mapped[Any | None] = mapped_column(JSONType)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EvidenceItem(Base):
    __tablename__ = "evidence_item"
    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(String(32))
    claim: Mapped[str] = mapped_column(Text)
    value_num: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    value_text: Mapped[str | None] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(String(16))
    source_table: Mapped[str] = mapped_column(String(64))
    source_pk: Mapped[str] = mapped_column(String(96))
    snapshot_version: Mapped[str] = mapped_column(String(32))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    locator: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ActionLog(Base):
    __tablename__ = "action_log"
    id: Mapped[str] = _id()
    log_no: Mapped[str] = mapped_column(String(48), unique=True)
    run_id: Mapped[str | None] = mapped_column(String(32))
    agent: Mapped[str | None] = mapped_column(String(32))
    action_id: Mapped[str | None] = mapped_column(String(32))
    approval_id: Mapped[str | None] = mapped_column(String(32))
    suggestion: Mapped[Any | None] = mapped_column(JSONType)
    evidence: Mapped[Any | None] = mapped_column(JSONType)
    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    tool_trace: Mapped[Any | None] = mapped_column(JSONType)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0)
    # 32 而不是 16：`purchase_submitted`(18) / `service_ticket_transitioned`(26) 都超过 16。
    # SQLite 不校验长度所以一直没暴露，PG 在第一次提交采购单时就报 StringDataRightTruncation——
    # 枚举列的长度要按最长取值算，不能按"看起来够用"算。
    decision: Mapped[str] = mapped_column(String(32))
    decision_by: Mapped[str | None] = mapped_column(String(64))
    decision_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    receipt: Mapped[Any | None] = mapped_column(JSONType)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 防篡改链。两列一起构成「写入即封存」：
    # `prev_hash` 指向上一条日志的 `entry_hash`，`entry_hash` 是
    # `sha256(prev_hash + 本条内容规范化 JSON)`。改任何一个字段都会让本行的
    # entry_hash 对不上；删掉一行则下一行的 prev_hash 接不上。
    # 它防的不是"有权限的人改库"（那是 DBA 干的事），而是**事后无法证明没被改过**——
    # 而这个系统一直在说自己"审计级"。
    prev_hash: Mapped[str | None] = mapped_column(String(64))
    entry_hash: Mapped[str | None] = mapped_column(String(64))


class EventInbox(Base):
    __tablename__ = "event_inbox"
    id: Mapped[str] = _id()
    event_id: Mapped[str] = mapped_column(String(48), unique=True)
    type: Mapped[str] = mapped_column(String(32))
    sku: Mapped[str | None] = mapped_column(String(64))
    warehouse_code: Mapped[str | None] = mapped_column(String(16))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    qty: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[Any] = mapped_column(JSONType, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_system: Mapped[str] = mapped_column(String(32))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="received")


class PolicyDoc(Base):
    __tablename__ = "policy_doc"
    __table_args__ = (UniqueConstraint("doc_code", "version", name="uk_policy_code_version"),)
    id: Mapped[str] = _id()
    doc_code: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(128))
    version: Mapped[str] = mapped_column(String(16))
    effective_from: Mapped[date] = mapped_column(Date)
    uri: Mapped[str | None] = mapped_column(String(256))
    checksum: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PolicyChunk(Base):
    __tablename__ = "policy_chunk"
    id: Mapped[str] = _id()
    doc_id: Mapped[str] = mapped_column(String(32), ForeignKey("policy_doc.id"))
    seq: Mapped[int] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text)
    tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TaskTicket(Base):
    __tablename__ = "task_ticket"
    # 列表默认「按类型 + 优先级」筛、按创建时间倒序。优先级原先只存在 payload JSON 里，
    # 只能取回内存再过滤——`limit=10` 会先截断再过滤，返回条数少于 10 却不报错，
    # 这种"看着正常其实漏数据"的问题最难被发现。提列后过滤交给数据库。
    __table_args__ = (Index("ix_ticket_type_priority", "type", "priority"),)
    id: Mapped[str] = _id()
    ticket_no: Mapped[str] = mapped_column(String(48), unique=True)
    type: Mapped[str] = mapped_column(String(24))
    sku: Mapped[str | None] = mapped_column(String(64))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    return_case_id: Mapped[str | None] = mapped_column(String(32))
    discrepancy_id: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[Any] = mapped_column(JSONType, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="open")
    # 与 payload.priority 双写：payload 是历史口径（老数据、Agent 读取），
    # 列是查询口径。允许 NULL 是为了让「老库 ALTER 加列」和「新库 create_all」
    # 得到同样的可空性，否则 fresh 库是 NOT NULL、迁移库是 NULL，同一份代码两种行为。
    priority: Mapped[str | None] = mapped_column(String(8), default="normal")
    assignee: Mapped[str | None] = mapped_column(String(64))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MockDataset(Base):
    __tablename__ = "mock_dataset"
    __table_args__ = (UniqueConstraint("name", "version", name="uk_dataset_name_version"),)
    id: Mapped[str] = _id()
    name: Mapped[str] = mapped_column(String(48))
    version: Mapped[str] = mapped_column(String(16))
    seed: Mapped[int] = mapped_column(Integer, default=42)
    path: Mapped[str] = mapped_column(String(256))
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MockFault(Base):
    __tablename__ = "mock_fault"
    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(32), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    params: Mapped[Any] = mapped_column(JSONType, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MockClock(Base):
    __tablename__ = "mock_clock"
    __table_args__ = (CheckConstraint("id = 'singleton'", name="ck_clock_singleton"),)
    id: Mapped[str] = mapped_column(String(16), primary_key=True, default="singleton")
    now_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    frozen: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# 索引（对应 05 文档第 6 章）
# ---------------------------------------------------------------------------
Index("idx_pm_asin", ProductMapping.asin)
Index("idx_leadtime_supplier_sku", SupplierLeadtime.supplier_id, SupplierLeadtime.sku)
Index("idx_promo_sku_date", PromotionPlan.sku, PromotionPlan.start_date)
Index("idx_batch_sku_wh", Batch.sku, Batch.warehouse_code, Batch.first_received_at)
Index("idx_snap_as_of", InventorySnapshot.as_of)
Index("idx_snap_line_snapshot", InventorySnapshotLine.snapshot_id)
Index("idx_snap_line_batch", InventorySnapshotLine.batch_id)
Index("idx_snap_line_sku", InventorySnapshotLine.sku, InventorySnapshotLine.warehouse_code, InventorySnapshotLine.age_days)
Index("idx_ledger_sku_time", InventoryLedger.sku, InventoryLedger.warehouse_code, InventoryLedger.occurred_at)
Index("idx_ledger_batch", InventoryLedger.batch_id, InventoryLedger.occurred_at)
Index("idx_inbound_sku_wh", InboundOrderLine.sku, InboundOrderLine.expected_sellable_date)
Index("idx_disc_sku_status", DiscrepancyCase.sku, DiscrepancyCase.status)
Index("idx_return_sku", ReturnCase.sku, ReturnCase.received_at)
Index("idx_return_qc", ReturnCase.qc_status, ReturnCase.physical_status)
Index("idx_appr_status", Approval.status, Approval.requested_at)
Index("idx_action_status", ActionRequest.status, ActionRequest.created_at)
Index("idx_run_agent_time", AgentRun.agent, AgentRun.started_at)
Index("idx_ev_run", EvidenceItem.run_id)
Index("idx_ev_source", EvidenceItem.source_table, EvidenceItem.source_pk)
Index("idx_log_run", ActionLog.run_id)
Index("idx_event_type_time", EventInbox.type, EventInbox.occurred_at)


# ---------------------------------------------------------------------------
# 不可变约束：快照与审计表只允许 INSERT（DDL 里的触发器换成 ORM 事件）
# ---------------------------------------------------------------------------
_APPEND_ONLY = {InventorySnapshot, InventorySnapshotLine, EvidenceItem, ActionLog, ToolCall}


def _forbid_update(_mapper, _connection, target) -> None:  # type: ignore[no-untyped-def]
    raise RuntimeError(f"table {target.__tablename__} is append-only")


def _forbid_delete(_mapper, _connection, target) -> None:  # type: ignore[no-untyped-def]
    raise RuntimeError(f"table {target.__tablename__} is append-only")


for _model in _APPEND_ONLY:
    event.listen(_model, "before_update", _forbid_update)
    event.listen(_model, "before_delete", _forbid_delete)


VIEW_INVENTORY_POSITION_BODY = """
SELECT s.snapshot_version,
       l.sku,
       l.warehouse_code,
       SUM(l.available_qty)  AS available_qty,
       SUM(l.reserved_qty)   AS reserved_qty,
       SUM(l.unsellable_qty) AS unsellable_qty,
       SUM(l.frozen_qty)     AS frozen_qty,
       SUM(l.in_transit_qty) AS in_transit_qty,
       SUM(l.amount)         AS amount,
       MIN(l.age_days)       AS min_age_days,
       MAX(l.age_days)       AS max_age_days
FROM inventory_snapshot_line l
JOIN inventory_snapshot s ON s.id = l.snapshot_id
WHERE s.snapshot_version = (SELECT snapshot_version FROM inventory_snapshot ORDER BY as_of DESC, created_at DESC LIMIT 1)
GROUP BY s.snapshot_version, l.sku, l.warehouse_code
"""

# 视图 DDL 不能共用一份字符串：SQLite 认 `CREATE VIEW IF NOT EXISTS`，
# PostgreSQL 不认（它只有 `CREATE OR REPLACE VIEW`）。写死任何一种，
# 换库时都会在启动第一步就报语法错——这正是"切 PG 只改 DATABASE_URL"
# 这句话最容易翻车的地方。
VIEW_INVENTORY_POSITION = "CREATE VIEW IF NOT EXISTS v_inventory_position AS" + VIEW_INVENTORY_POSITION_BODY


# ======================================================================
# 可观测性与人工干预（生产化补充表）
# ======================================================================
class TraceSpan(Base):
    """一次调用的最小可观测单元：请求 / 运行 / 工具 / 计算 / 闸门。

    与 tool_call 的区别：tool_call 是「审计事实」，只记业务工具；trace_span 是
    「调用链」，把 API 请求、Agent 运行、工具调用、闸门判定串成一棵树，用于
    P95 定位与慢点下钻。两者通过 run_id / span 属性关联。
    """

    __tablename__ = "trace_span"
    __table_args__ = (
        Index("ix_span_trace", "trace_id", "started_at"),
        Index("ix_span_run", "run_id", "seq"),
        Index("ix_span_name", "name", "started_at"),
        # 指标窗口只按 started_at 过滤，复合索引的前导列用不上
        Index("ix_span_started", "started_at"),
    )
    id: Mapped[str] = _id()
    trace_id: Mapped[str] = mapped_column(String(32))
    span_id: Mapped[str] = mapped_column(String(32))
    parent_span_id: Mapped[str | None] = mapped_column(String(32))
    run_id: Mapped[str | None] = mapped_column(String(32))
    seq: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(96))
    kind: Mapped[str] = mapped_column(String(16), default="internal")
    status: Mapped[str] = mapped_column(String(16), default="ok")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(48))
    attributes: Mapped[Any] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MetricPoint(Base):
    """按分钟聚合的指标点，供趋势图与告警判定。

    不依赖外部 TSDB：写入时用 upsert 累加，读取时按 step 二次聚合。
    """

    __tablename__ = "metric_point"
    __table_args__ = (
        UniqueConstraint("bucket_at", "name", "labels_key", name="uk_metric_bucket"),
        Index("ix_metric_name_time", "name", "bucket_at"),
    )
    id: Mapped[str] = _id()
    bucket_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    name: Mapped[str] = mapped_column(String(64))
    labels_key: Mapped[str] = mapped_column(String(64), default="")
    labels: Mapped[Any] = mapped_column(JSONType, default=dict)
    count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    sum_value: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    max_value: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AlertEvent(Base):
    """告警事件。open → ack → closed，不允许跳过 ack 直接关闭。"""

    __tablename__ = "alert_event"
    __table_args__ = (
        Index("ix_alert_status_time", "status", "created_at"),
        Index("ix_alert_code", "code", "created_at"),
    )
    id: Mapped[str] = _id()
    alert_no: Mapped[str] = mapped_column(String(48), unique=True)
    code: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(16), default="warning")
    title: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str] = mapped_column(Text, default="")
    ref_type: Mapped[str | None] = mapped_column(String(32))
    ref_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="open")
    acked_by: Mapped[str | None] = mapped_column(String(64))
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ack_note: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dedup_key: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 已经推送到外部通道的时间。NULL = 还没推出去。
    # 用"记录已推送"而不是"推送时删除"，是为了保留"这条告警到底有没有通知到人"的凭据：
    # 出了事要能回答"当时发了吗、几点发的"，而不是只有一个空空的告警列表。
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutputRevision(Base):
    """人工对 Agent 输出的修订（增/删/改），带乐观锁与完整前后快照。

    生产上「人工增改」不是事后改数据库，而是一次受控修订：
    带版本号防覆盖、必填理由、修订后重新过七段式校验、原始输出不可变。
    """

    __tablename__ = "output_revision"
    __table_args__ = (
        UniqueConstraint("run_id", "revision_no", name="uk_revision_no"),
        Index("ix_revision_run", "run_id", "created_at"),
    )
    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(String(32))
    revision_no: Mapped[int] = mapped_column(Integer)
    editor_id: Mapped[str] = mapped_column(String(64))
    editor_role: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    ops: Mapped[Any] = mapped_column(JSONType, default=list)
    before_output: Mapped[Any] = mapped_column(JSONType)
    after_output: Mapped[Any] = mapped_column(JSONType)
    diff_summary: Mapped[Any] = mapped_column(JSONType, default=list)
    validation: Mapped[Any] = mapped_column(JSONType, default=dict)
    affected_actions: Mapped[Any] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(16), default="applied")
    # created_at 记的是**业务时钟**（审计要看到"这单是在业务时间哪一刻被改的"）；
    # recorded_at 记的是**墙钟**，指标窗口只能用后者——否则时间旅行后
    # P8 的"人工修订"永远显示 0。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SchemaMigration(Base):
    """轻量迁移台账：记录已执行的 schema 版本，避免反复 create_all 掩盖漂移。"""

    __tablename__ = "schema_migration"
    id: Mapped[str] = _id()
    # 64 而不是 32：版本号是「日期-主题」的自解释串，`2026.11.28-store-credential-source`
    # 已经 34 字符。SQLite 不校验 VARCHAR 长度，写超了照样成功，所以本地与 SQLite 作业
    # 全绿——换到 PostgreSQL 就在「写台账」这一步 StringDataRightTruncation 直接失败，
    # 而且失败点在迁移器自己身上，看起来像"迁移有 bug"，实际只是列太窄。
    version: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str] = mapped_column(String(200), default="")
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SequenceCounter(Base):
    """业务单号计数器：一张表管所有「ACT-0001 / LOG-000123 / TK-0007」这类序号。

    为什么需要它（两个真实故障）：
    1. **删过数据就重号**：`count(*)+1` 在删掉中间行后会算出已存在的号，撞唯一键直接 500；
    2. **并发撞号**：两个请求同时读到同一个 count，谁先提交谁赢，另一个 500。
    计数器用单条 UPDATE 让数据库完成「读-改-写」，天然串行化，且删数据不影响下一个号。
    """

    __tablename__ = "sequence_counter"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=0)


# ===========================================================================
# 组织与身份（6 张表）
#
# 这组表的职责边界：
#   dept_def / role_def / permission_def / role_permission  —— 「配置」，可管理、可审计
#   app_user                                               —— 「主体」，有凭据、有状态
#   login_audit                                            —— 「证据」，只追加不可改
#
# 为什么不复用已有的 `ROLE_CAPABILITIES`（core/gate/rules.py）：
# 那张表约束的是「能否执行某类动作」（run_agent / decide / execute），是业务闸门；
# 这里的权限点约束的是「能看到什么资源」（replenishment:read），是访问控制。
# 两者作用不同却经常被混为一谈，混在一起的后果是：给客服开一个菜单，就顺手给了
# 他审批权。分层之后，新增部门只需要动权限表，不用碰业务规则。
# ===========================================================================


class DeptDef(Base):
    """部门。code 用大写短码，因为它会出现在用户名、令牌声明与审计日志里。"""

    __tablename__ = "dept_def"
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(32))
    short_name: Mapped[str] = mapped_column(String(16))
    description: Mapped[str] = mapped_column(Text, default="")
    color: Mapped[str] = mapped_column(String(16), default="default")
    sort: Mapped[int] = mapped_column(Integer, default=0)


class RoleDef(Base):
    __tablename__ = "role_def"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(32))
    dept_code: Mapped[str] = mapped_column(String(16), ForeignKey("dept_def.code"))
    description: Mapped[str] = mapped_column(Text, default="")
    # 系统内置角色不允许删除，也不允许改 code——它们是令牌里 `rol` 声明的取值来源，
    # 改一个字母就会让所有历史令牌在下次校验时变成未知角色。
    is_system: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)


class PermissionDef(Base):
    __tablename__ = "permission_def"
    code: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(32))
    group_name: Mapped[str] = mapped_column(String(16), default="通用")
    description: Mapped[str] = mapped_column(Text, default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)


class RolePermission(Base):
    """角色 → 权限。复合主键天然去重，不需要额外唯一索引。"""

    __tablename__ = "role_permission"
    role_code: Mapped[str] = mapped_column(String(32), ForeignKey("role_def.code"), primary_key=True)
    permission_code: Mapped[str] = mapped_column(String(48), ForeignKey("permission_def.code"), primary_key=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AppUser(Base):
    """账号。

    几个字段是踩过坑才加的：
    - `token_version`：改密/停用/登出时 +1，让已签发的 JWT 立即失效。没有它，
      员工离职后旧令牌还能用到过期，这是无状态令牌最常被忽略的洞。
    - `failed_attempts` + `locked_until`：连续失败锁定，把在线爆破从"无限次"压到
      "5 次/15 分钟"。计数放在库里而不是内存，否则多进程部署下每人各算各的。
    - `must_change_password`：管理员重置出来的初始口令必须首登即改，
      否则"统一初始密码"会变成长期共用密码。
    """

    __tablename__ = "app_user"
    id: Mapped[str] = _id()
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(128))
    phone: Mapped[str | None] = mapped_column(String(32))
    # 只存哈希，永远不存明文。字段名带 `_hash` 是为了让 code review 一眼看出这里不能打印。
    password_hash: Mapped[str] = mapped_column(String(200))
    dept_code: Mapped[str] = mapped_column(String(16), ForeignKey("dept_def.code"))
    role_code: Mapped[str] = mapped_column(String(32), ForeignKey("role_def.code"))
    # active / disabled。锁定是临时态，由 locked_until 表达，不占状态位——
    # 否则解锁时无法区分"原本就停用"和"因爆破被锁"。
    status: Mapped[str] = mapped_column(String(16), default="active")
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_ip: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str | None] = mapped_column(String(64))


class LoginAudit(Base):
    """登录审计：**成功与失败都记**。

    只记成功等于把最有价值的那一半丢了——谁在试别人的密码，只有失败记录能回答。
    这张表只追加，不提供任何更新/删除接口。
    """

    __tablename__ = "login_audit"
    __table_args__ = (Index("ix_login_audit_at", "at"), Index("ix_login_audit_username", "username"))
    # 48 而不是 32：id 由 `la-<14位时间>-<用户名前12>-<5位序号>` 拼成，最长 36 字符。
    # SQLite 不校验 VARCHAR 长度，PG 会直接报 StringDataRightTruncation——
    # 这类"只在生产库炸"的字段长度问题，只有真的跑过 PG 才会暴露。
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    username: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str | None] = mapped_column(String(32))
    dept_code: Mapped[str | None] = mapped_column(String(16))
    success: Mapped[bool] = mapped_column(Boolean)
    # 失败原因取值：bad_password / no_such_user / disabled / locked / must_change_password
    reason: Mapped[str] = mapped_column(String(32), default="")
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(256))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ===========================================================================
# 财务域（往来 / 结算 / 报告）
#
# 这一域的表和仓储域的关系是"两条账"：仓储那边记的是**货**（批次、快照、
# 分段），财务这边记的是**钱**（请款、收款、结算、发票）。两张账必须能对上，
# 但对不上也是常态——`fin_settlement.matched_payment` 与 `net_amount` 的差额
# 就是"平台说该给我多少"和"银行实际到账多少"的差，这个差值是财务存在的理由，
# 不是数据缺陷。
#
# 一个刻意的取舍：**只存原始单据，不存派生合计**。利润、业绩、应收这些报表
# 全部由单据实时汇总。理由是演示环境的时钟会被人为拨动（仿真控制台），
# 一旦把合计物化，拨完时钟就会看到"单据变了合计没变"，比算得慢难解释得多。
# ===========================================================================


class FinPartner(Base):
    """往来单位：供应商、物流商、服务商、平台、其他。

    不复用 `supplier` 表：供应商档案里的 MOQ、交期、准时率是**采购口径**，
    而财务要的是结算周期、开票信息、纳税识别号。同一家公司在这两边的字段
    没有一处重叠，硬塞进一张表的结果是两边都有一半列永远为空。
    两边用 `code` 对齐（SUP-01 在两张表里是同一个 code），不建外键——
    财务的往来单位里还有平台和服务商，它们根本不在 supplier 表里。
    """

    __tablename__ = "fin_partner"
    __table_args__ = (Index("ix_fin_partner_type", "partner_type"),)
    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    # supplier / logistics / service / platform / other
    partner_type: Mapped[str] = mapped_column(String(16), default="supplier")
    country: Mapped[str | None] = mapped_column(String(8))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # 月结天数：0 = 现结，30/45/60 是跨境常见账期。请款单的到期日由它推出来，
    # 不是手填的——手填的到期日永远会被填成"今天"。
    settlement_days: Mapped[int] = mapped_column(Integer, default=30)
    tax_no: Mapped[str | None] = mapped_column(String(64))
    contact: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active")
    note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinPaymentRequest(Base):
    """请款单。状态机：draft → pending → approved → paid（或 rejected / withdrawn）。

    `invoice_status` 与 `status` 必须分开：一张单可以"已付款但发票没到"，
    也可以"发票到了但还没付"。合并成一个状态位就再也回答不了
    "有多少钱付出去了但票没回来"——而这恰恰是财务最常被追问的一句话。
    """

    __tablename__ = "fin_payment_request"
    __table_args__ = (
        Index("ix_fin_pay_status_due", "status", "due_date"),
        Index("ix_fin_pay_category", "category"),
    )
    id: Mapped[str] = _id()
    req_no: Mapped[str] = mapped_column(String(32), unique=True)
    title: Mapped[str] = mapped_column(String(128))
    # purchase 采购 / logistics 物流 / advertising 广告 / expense 费用 / refund 退款 / other
    category: Mapped[str] = mapped_column(String(16), default="purchase")
    partner_id: Mapped[str] = mapped_column(String(32), ForeignKey("fin_partner.id"))
    dept_code: Mapped[str] = mapped_column(String(16), default="FIN")
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # draft / pending / approved / paid / rejected / withdrawn
    status: Mapped[str] = mapped_column(String(16), default="draft")
    applicant: Mapped[str] = mapped_column(String(64))
    apply_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date] = mapped_column(Date)
    # bank / card / alipay / offset（冲抵应收）
    pay_method: Mapped[str] = mapped_column(String(16), default="bank")
    # none / pending / received —— 与 status 正交，见类注释
    invoice_status: Mapped[str] = mapped_column(String(16), default="none")
    # 关联业务单号：采购单 / 结算单 / 工单。没有它，财务单据就是孤岛，
    # 对账时只能靠金额猜是哪一单。
    linked_no: Mapped[str | None] = mapped_column(String(48))
    reason: Mapped[str | None] = mapped_column(Text)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voucher_no: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinReceipt(Base):
    """收款单：钱进来的那一侧。来源包括平台回款、保险理赔、补贴、客户补款。

    `status=pending` 是"平台已通知但钱没到账"——银行流水里查不到，
    但它必须出现在应收里。把未到账的钱从应收里去掉，是财务系统最常见的失真。
    """

    __tablename__ = "fin_receipt"
    __table_args__ = (Index("ix_fin_receipt_status_date", "status", "received_date"),)
    id: Mapped[str] = _id()
    receipt_no: Mapped[str] = mapped_column(String(32), unique=True)
    title: Mapped[str] = mapped_column(String(128))
    # platform 平台回款 / insurance 理赔 / subsidy 补贴 / customer 客户 / other
    source: Mapped[str] = mapped_column(String(16), default="platform")
    partner_id: Mapped[str] = mapped_column(String(32), ForeignKey("fin_partner.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # pending 待到账 / confirmed 已到账 / unmatched 已到账但没对上单据
    status: Mapped[str] = mapped_column(String(16), default="pending")
    received_date: Mapped[date] = mapped_column(Date)
    bank_account: Mapped[str | None] = mapped_column(String(64))
    linked_no: Mapped[str | None] = mapped_column(String(48))
    remark: Mapped[str | None] = mapped_column(String(200))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinLedgerEntry(Base):
    """往来流水。方向只有 in/out，`balance_after` 是**按往来单位滚动**的余额。

    余额存在行上而不是每次现算，是因为这是唯一需要"顺序"的表：同一家单位
    7 号的余额 = 6 号余额 + 7 号发生额，现算要保证排序稳定，而排序键
    （occurred_at）在演示时钟被拨动后可能产生同秒多条。存下来就锁死了顺序。
    """

    __tablename__ = "fin_ledger_entry"
    __table_args__ = (Index("ix_fin_ledger_partner_at", "partner_id", "occurred_at"),)
    id: Mapped[str] = _id()
    entry_no: Mapped[str] = mapped_column(String(32), unique=True)
    partner_id: Mapped[str] = mapped_column(String(32), ForeignKey("fin_partner.id"))
    # in 收款（我方收）/ out 付款（我方付）
    direction: Mapped[str] = mapped_column(String(8))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # payment / receipt / settlement / expense / adjust
    biz_type: Mapped[str] = mapped_column(String(16), default="payment")
    ref_no: Mapped[str | None] = mapped_column(String(48))
    balance_after: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    remark: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinSettlement(Base):
    """结算单：平台一个账期的应结与实结。

    `net_amount`（应结）与 `matched_payment`（银行实收）的差额是这张表的
    全部意义。差额为 0 才是"账平"，非 0 必须能解释（手续费尾差、跨月到账、
    平台扣款未通知）。所以 `diff_reason` 不是备注，是必填的判定依据。
    """

    __tablename__ = "fin_settlement"
    __table_args__ = (
        UniqueConstraint("channel", "store_name", "period_start", "period_end", name="uk_fin_settle_period"),
        Index("ix_fin_settle_status", "status"),
    )
    id: Mapped[str] = _id()
    settle_no: Mapped[str] = mapped_column(String(32), unique=True)
    # Amazon / Walmart / TikTok / Shopify —— 多渠道，不是一个平台
    channel: Mapped[str] = mapped_column(String(32))
    store_name: Mapped[str] = mapped_column(String(64))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    gross_sales: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    platform_fee: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    ad_fee: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    refund_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    other_fee: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    net_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    matched_payment: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # pending 待确认 / confirmed 已确认 / closed 已关账
    status: Mapped[str] = mapped_column(String(16), default="pending")
    diff_reason: Mapped[str | None] = mapped_column(String(200))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinExpense(Base):
    """费用单。`period` 是**归属期**，不是发生日——广告费 10 月发生、11 月才有账单，
    归属期必须是 10 月，否则月度利润会被这个月的账单节奏带偏。"""

    __tablename__ = "fin_expense"
    __table_args__ = (Index("ix_fin_expense_period", "period", "category"),)
    id: Mapped[str] = _id()
    expense_no: Mapped[str] = mapped_column(String(32), unique=True)
    # advertising / logistics / storage / salary / tool / tax / other
    category: Mapped[str] = mapped_column(String(16), default="advertising")
    dept_code: Mapped[str] = mapped_column(String(16), default="FIN")
    partner_id: Mapped[str] = mapped_column(String(32), ForeignKey("fin_partner.id"))
    title: Mapped[str] = mapped_column(String(128))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    period: Mapped[str] = mapped_column(String(7))
    # pending / approved / booked
    status: Mapped[str] = mapped_column(String(16), default="pending")
    applicant: Mapped[str] = mapped_column(String(64))
    remark: Mapped[str | None] = mapped_column(String(200))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinInvoice(Base):
    """发票台账。`kind` 区分广告票、费用票、采购票、销项票。

    `status=missing` 是这张表最需要被看见的状态：已付款未收票，进项税就抵不了。
    允许 missing 长期存在，但必须能被单独筛出来并计算金额合计。
    """

    __tablename__ = "fin_invoice"
    __table_args__ = (Index("ix_fin_invoice_kind_date", "kind", "invoice_date"),)
    id: Mapped[str] = _id()
    invoice_no: Mapped[str] = mapped_column(String(48), unique=True)
    # ad 广告 / expense 费用 / purchase 采购 / sales 销项
    kind: Mapped[str] = mapped_column(String(16), default="ad")
    partner_id: Mapped[str] = mapped_column(String(32), ForeignKey("fin_partner.id"))
    title: Mapped[str] = mapped_column(String(128))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=0)
    tax_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    invoice_date: Mapped[date] = mapped_column(Date)
    # received 已收票 / verified 已认证 / missing 已付未收票
    status: Mapped[str] = mapped_column(String(16), default="received")
    linked_no: Mapped[str | None] = mapped_column(String(48))
    remark: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinFxRate(Base):
    """汇率表。一行 = 一个币种对在某一天的一个汇率。

    为什么按日存而不是存"当前汇率"一列：折算过的金额必须能被复核。
    如果只存最新汇率，上个月报表里的数字下个月就复现不出来，而报表是要
    拿给审计的。`source` 也要存：央行中间价、平台结算汇率、银行现汇买入价
    是三个不同的数，混用会产生"同一个金额两种折算结果"。
    """

    __tablename__ = "fin_fx_rate"
    __table_args__ = (
        UniqueConstraint("base_ccy", "quote_ccy", "rate_date", "source", name="uk_fin_fx"),
        Index("ix_fin_fx_date", "rate_date"),
    )
    id: Mapped[str] = _id()
    base_ccy: Mapped[str] = mapped_column(String(3))
    quote_ccy: Mapped[str] = mapped_column(String(3))
    rate: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    rate_date: Mapped[date] = mapped_column(Date)
    # pboc 央行中间价 / platform 平台结算汇率 / bank 银行现汇
    source: Mapped[str] = mapped_column(String(16), default="pboc")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinPeriod(Base):
    """会计期间。open → checking（试算中）→ closed（已关账）。

    关账时把当时的收入/成本/利润写进 `checkpoint`，之后报表读历史期间
    就用它，而不是重新汇总。原因：单据会被补录、会被红冲，如果历史报表
    跟着变，"上个月利润 30 万"这句话永远说不清是哪一版。
    """

    __tablename__ = "fin_period"
    id: Mapped[str] = _id()
    period: Mapped[str] = mapped_column(String(7), unique=True)
    # open / checking / closed
    status: Mapped[str] = mapped_column(String(16), default="open")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(64))
    checkpoint: Mapped[dict | None] = mapped_column(JSONType)
    note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinChannelOrder(Base):
    """多渠道订单日汇总。一行 = 渠道 × 店铺 × 日。

    粒度选择的原因：需要"按渠道看利润"和"按天看趋势"，但不需要看单个订单——
    订单级明细动辄十万行，演示里既拖得慢又没人读。日汇总能同时支撑趋势与
    渠道对比，代价是查不到"某一单"，这在财务域可接受（那属于运营域）。
    """

    __tablename__ = "fin_channel_order"
    __table_args__ = (
        UniqueConstraint("channel", "store_name", "stat_date", name="uk_fin_channel_day"),
        Index("ix_fin_channel_date", "stat_date"),
    )
    id: Mapped[str] = _id()
    channel: Mapped[str] = mapped_column(String(32))
    store_name: Mapped[str] = mapped_column(String(64))
    stat_date: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    orders: Mapped[int] = mapped_column(Integer, default=0)
    qty: Mapped[int] = mapped_column(Integer, default=0)
    gross_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    refund_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    ad_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # 成本用"当时批次均价×件数"，由种子写入；报表不重算，因为历史批次已不存在
    cost_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # 数据来源：seed 种子 / sandbox 仿真同步 / api 真实平台 / manual 人工 / import 导入。
    # 加这一列的原因是店铺同步会写这张表：没有来源标记，一次沙箱同步产出的数字
    # 与手工核对过的数字在页面上完全一样，事后无法分辨哪些是编的。
    source: Mapped[str] = mapped_column(String(16), default="seed", server_default="seed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FinFixRequest(Base):
    """一次「人工修正财务数据」的申请单。**审批通过才算数**。

    为什么要有这张表，而不是把改动塞进审批单的字段里：修正的内容是一组
    「字段 → 改前 / 改后」，审批人必须看到完整对照才能判断"该不该这么改"；
    `approval` 只回答"谁在什么时候批了什么类型的事"，装不下这张对照表。
    塞进 `biz_id` 更不行——那是外键语义，塞了 JSON 之后业务对象就查不到了。

    为什么只有修正、没有补录：补录是从无到有，不改变任何已有数字；
    修正改的是**已经进过报表的数**，所以必须有人签字。这条边界写进
    `04_数据修正与补录.md`，不靠读代码猜。

    `changes` 存的是提交时刻的改前/改后快照。执行时必须重新比对改前值：
    审批期间单据可能被别人动过，那时"把 A 改成 B"已经不成立了，只能拒掉重提。
    """

    __tablename__ = "fin_fix_request"
    __table_args__ = (Index("ix_fin_fix_status", "status"),)

    id: Mapped[str] = _id()
    request_no: Mapped[str] = mapped_column(String(32), unique=True)
    # 与 finance_fix.ENTITIES 的 key 同名：payment_request / receipt / expense / invoice / settlement
    entity: Mapped[str] = mapped_column(String(32))
    entity_key: Mapped[str] = mapped_column(String(64))
    # pending 待审批 / applied 已生效 / rejected 已驳回 / canceled 已撤回
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reason: Mapped[str] = mapped_column(Text)
    # [{"field": "amount", "label": "金额", "before": "100.00", "after": "120.00"}, ...]
    changes: Mapped[list | None] = mapped_column(JSONType)
    warning: Mapped[str | None] = mapped_column(String(200))
    approval_id: Mapped[str | None] = mapped_column(String(32))
    approval_no: Mapped[str | None] = mapped_column(String(48))
    requested_by: Mapped[str] = mapped_column(String(64))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_by: Mapped[str | None] = mapped_column(String(64))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 驳回原因 / 执行失败原因：一笔申请最后为什么没生效，必须能一句话说清
    result_note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ===========================================================================
# 货源域（选品 / 上架）
#
# 这两张表补的是原有模型里"链条两端"的空缺：
#
#   选品 ── 上架 ── 采购 ── 头程 ── 海外仓 ── 销售 ── 回款
#    ↑                                              ↑
#   原来没有                                       原来没有
#
# 中间那段（采购/入库/批次/销量/结算）一直都有，所以"钱和货能不能串起来"
# 只差这两张表 + 一条把批次挂回采购单的关联。没有它们，财务只能回答
# "这批货压在仓里多少钱"，回答不了"这是从哪个供应商、哪张单定的，卖到哪去了"。
#
# 刻意不做的两件事：
# ① 不做选品打分算法。选品是人的判断（类目容量、竞品、专利风险），
#    模型只记录"谁在什么时候基于什么理由拍了这个板"——决策可追比算法先进重要。
# ② 不把 listing 并进 `product_mapping`。后者是"SKU 在哪个市场对应什么编码"的
#    静态映射，前者是"这个 SKU 在这个店卖多少钱、什么时候上、现在停没停"的
#    生命周期。一个 SKU 可以有多条 listing（多店多站），合并会立刻撞唯一约束。
# ===========================================================================


class SourcingCandidate(Base):
    """选品候选：一次"要不要做这个品"的决策记录。

    `status` 的四态对应四件不同的事：
    - `research` 还在看（没有供应商报价，只有市场判断）；
    - `sampling` 已在打样（有供应商、有报价，但没定 MOQ）；
    - `approved` 已立项 → 必须已经有 `sku`，否则后面采购下不了单；
    - `dropped` 已放弃 → 必须写 `decision_reason`，否则半年后没人知道为什么没做。
    """

    __tablename__ = "sourcing_candidate"
    __table_args__ = (Index("ix_sourcing_status", "status"),)

    id: Mapped[str] = _id()
    candidate_no: Mapped[str] = mapped_column(String(32), unique=True)
    title_cn: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(32))
    target_market: Mapped[str] = mapped_column(String(8), default="US")
    target_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    est_cost: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    moq: Mapped[int | None] = mapped_column(Integer)
    supplier_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("supplier.id"))
    competition: Mapped[str] = mapped_column(String(8), default="mid")
    est_monthly_qty: Mapped[int | None] = mapped_column(Integer)
    sample_status: Mapped[str] = mapped_column(String(16), default="pending")
    status: Mapped[str] = mapped_column(String(16), default="research")
    decision_reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 立项后生成的 SKU。放弃的候选没有 SKU，所以可空。
    sku: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PurchasePlan(Base):
    """采购计划：下采购单**之前**的那张纸。

    领星这类 ERP 的侧栏里「采购计划」和「采购单」是两个菜单，原因在业务上：
    计划回答"打算什么时候、买多少、给谁"——它还会变；采购单回答"已经下单了"——
    它进审批、进在途、进应付。把两者合成一张表的结果是"没定的货"和"定了的货"
    分不开，净需求、在途、应付三边的口径全部打架。

    状态机：`planned → converted / cancelled`，converted 与 cancelled 是终点。
    计划不参与净需求的"在途"扣减——在途以采购单为准；计划只是预告，
    把它算进在途会造成"计划转单后同一批货算两遍"。

    `converted_po_no` 是字符串不是外键：转单时采购单和计划同事务落库，
    但历史计划可能指向已被演示重置删掉的采购单，外键会让重置流程卡死。
    """

    __tablename__ = "purchase_plan"
    __table_args__ = (
        Index("ix_plan_status_created", "status", "created_at"),
        Index("ix_plan_sku", "sku", "warehouse_code"),
    )

    id: Mapped[str] = _id()
    plan_no: Mapped[str] = mapped_column(String(32), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    qty: Mapped[int] = mapped_column(Integer)
    # 计划到仓日。与采购行的 expected_arrival_date 同口径：到**仓**，不是到厂。
    planned_arrival_date: Mapped[date | None] = mapped_column(Date)
    mode: Mapped[str] = mapped_column(String(16), default="sea")
    # planned 计划中 / converted 已转采购单 / cancelled 已取消
    status: Mapped[str] = mapped_column(String(16), default="planned")
    # 意向供应商（可空：计划阶段可能还没谈定，转单时再按报价解析）
    supplier_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("supplier.id"))
    # manual 手工新建 / suggestion 来自采购建议
    source: Mapped[str] = mapped_column(String(16), default="manual")
    note: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(String(64))
    converted_po_no: Mapped[str | None] = mapped_column(String(48))
    converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 取消必填原因，与选品「放弃」同一纪律：不写原因的取消等于没取消。
    cancel_reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Listing(Base):
    """上架：一个 SKU 在一个店铺的售卖记录（含价格与生命周期）。

    `price` 是**当前售价**，不是历史成交均价。溯源页用它估算 SKU 级收入，
    并在口径说明里写明"按当前售价估算"——渠道级收入仍以
    `fin_channel_order` 的实际发生额为准，两者不混用。
    """

    __tablename__ = "listing"
    __table_args__ = (
        UniqueConstraint("sku", "store_name", name="uk_listing_sku_store"),
        Index("ix_listing_status", "status"),
    )

    id: Mapped[str] = _id()
    listing_no: Mapped[str] = mapped_column(String(32), unique=True)
    sku: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    store_name: Mapped[str] = mapped_column(String(64))
    msku: Mapped[str | None] = mapped_column(String(96))
    asin: Mapped[str | None] = mapped_column(String(32))
    title_en: Mapped[str | None] = mapped_column(String(200))
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # draft 草稿（还没上）/ live 在售 / paused 暂停（缺货或违规）/ delisted 已下架
    status: Mapped[str] = mapped_column(String(16), default="draft")
    online_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_price_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # 以下四列是 2026-11 补「商品管理」菜单时加的，理由各自独立：
    # ① a_plus_status：A+ 图文是亚马逊的品牌内容模块，有独立的审核周期（通常 24-72h），
    #    与 listing 本身是否在售不是一回事——在售但 A+ 被驳回是最常见的状态组合，
    #    只用一个 status 表达不了。
    # ② description_status：五点描述与 A+ 由不同人维护，改动频率也不同，分开记才知道该催谁。
    # ③ sync_status / synced_at：平台侧库存与本地库存靠"同步"这个动作拉平，
    #    没有同步时间戳就无法回答"这个数是什么时候的"，而这正是补货建议失真的第一原因。
    a_plus_status: Mapped[str] = mapped_column(String(16), default="none", server_default="none")  # none/draft/live/rejected
    description_status: Mapped[str] = mapped_column(String(16), default="none", server_default="none")  # none/draft/live
    sync_status: Mapped[str] = mapped_column(String(16), default="idle", server_default="idle")  # idle/syncing/stale/failed
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# FBA 域（2026-11 新增）
#
# 这一域解决的是一个很具体的现实问题：**货发到海外亚马逊运营中心（FC），但团队
# 只能在国内的这套平台里管**。不能假设"打开卖家后台看一眼就行"——一线运营和物流
# 在境内，后台在境外、账号受限、界面全英文、时区还差 12 小时；日常真正发生的动作是
# "有人去后台查了一下，回来把数字录进我们的系统"。
#
# 由此推出三条不可省略的设计：
#
# ① **亚马逊侧数据是"抄回来的"，不是"流进来的"。** 所以每张表都带 `source`
#    （manual 人工 / import 表格导入 / api 接口）与 `synced_at`（采集时间）。
#    没有采集时间的数字在这里等于谣言：拿一个月前的接收数去判断要不要索赔，
#    结论必然是错的，而且错得看不出来。
#
# ② **接收差异必须在本地算，不能等平台提醒。** 亚马逊的入库差异索赔有窗口期
#    （默认按 270 天算），过期即永久损失，而平台不会主动告诉你"你还有 12 天"。
#    国内平台若不自己建工单倒计时，这笔钱就是静默丢掉的。
#
# ③ **货件状态机要卡住"没填就不能往下走"。** 没有提单号就点"已发出"、没有回传
#    接收数就点"已接收"，会让在途件数、差异、索赔三张报表同时失真——而失真的
#    报表比空报表更危险，因为它看起来是对的。
# ---------------------------------------------------------------------------


class FbaShipment(Base):
    """FBA 货件：发往一个亚马逊运营中心的一票货。

    与 `inbound_order_line`（发往**自有仓**的采购行）刻意分表，原因不是"域不同"，
    而是**收货方不同带来的口径差异**：

    - 自有仓的到货是"我方收货员点确认"，收货数量由我们说了算；
    - FBA 的到货是"亚马逊扫描入库后回传"，收货数量由对方说了算，而且经常少。
      少了之后的处理不是"调整库存"，是**开索赔单**——这是两套完全不同的后续动作。

    把两者塞进一张表，结果一定是"少收货"这一个数字同时被当成"仓库差异"和
    "平台赔偿"的输入，两边都算错。

    状态机（单向，不可跳级）：

        draft ──→ packed ──→ booked ──→ in_transit ──→ customs ──→ received ──→ closed
          │         │           │            │             │
          └─────────┴───────────┴────────────┴─────────────┴──→ cancelled（仅未发出可取消）

    `customs` 是可跳过的：快递/空运直飞不单独报清关状态，允许 in_transit → received。
    `received` 之后不允许再改数量——亚马逊可能二次回传，但"改历史接收数"会让
    已经发起的索赔失去依据；二次回传走 `sync_note` 记录，差异以首次回传为准。
    """

    __tablename__ = "fba_shipment"
    __table_args__ = (
        UniqueConstraint("shipment_no", name="uk_fba_shipment_no"),
        # 台账默认按"状态 + 预计到仓"排序，缺索引时几百票货就开始慢
        Index("ix_fba_ship_status_eta", "status", "eta"),
        Index("ix_fba_ship_store_fc", "store_name", "fulfillment_center"),
        Index("ix_fba_ship_platform_id", "platform_shipment_id"),
    )

    id: Mapped[str] = _id()
    # 本地单号（FB-202611-0001）。**本地先有号，平台后给号**——这是国内团队的实际顺序：
    # 先在自己的系统里把货件立起来、装箱、订舱，等亚马逊后台建好计划才拿到 FBA15xxxx。
    shipment_no: Mapped[str] = mapped_column(String(32))
    # 亚马逊货件号（FBA15XXXXXX）。草稿阶段为 NULL，`/sync` 时回填。
    platform_shipment_id: Mapped[str | None] = mapped_column(String(32))
    store_name: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    # 亚马逊运营中心代码（ONT8 / FTW1 / IND9 …）。这是 FBA 与自有仓最直观的区别：
    # 目的仓不是我们选的仓库，是亚马逊分配的 FC，改它要走"改仓"而不是"改地址"。
    fulfillment_center: Mapped[str] = mapped_column(String(16))
    destination_country: Mapped[str] = mapped_column(String(8), default="US")
    status: Mapped[str] = mapped_column(String(16), default="draft")
    mode: Mapped[str] = mapped_column(String(16), default="sea")
    forwarder: Mapped[str | None] = mapped_column(String(64))
    # 提单号 / 空运单号 / 快递单号。没有它就不能点"已发出"——这是唯一能证明货真的走了的字段。
    tracking_no: Mapped[str | None] = mapped_column(String(64))
    container_no: Mapped[str | None] = mapped_column(String(32))
    etd: Mapped[date | None] = mapped_column(Date)
    eta: Mapped[date | None] = mapped_column(Date)
    # 实际开船/起飞日与实际到仓日。计划与实际的差值是入仓时效考核的唯一依据，
    # 只留 eta 一个字段就无法回答"这票到底晚了几天"。
    atd: Mapped[date | None] = mapped_column(Date)
    ata: Mapped[date | None] = mapped_column(Date)
    box_count: Mapped[int] = mapped_column(Integer, default=0)
    # 冗余汇总，由行明细在状态流转时重算。列表页要按件数排序/汇总，
    # 每次 SUM 子查询在货件上千后明显拖慢；冗余列有行明细兜底，算错能查出来。
    qty_shipped: Mapped[int] = mapped_column(Integer, default=0)
    qty_received: Mapped[int] = mapped_column(Integer, default=0)
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    volume_cbm: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    # 费用三段分开记：头程（给货代）、关税（给海关）、入库配置费（给亚马逊）。
    # 合成一个"运费"就没法回答财务最爱问的那句"这笔钱是谁收走的"。
    first_leg_cost_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    duty_cost_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    inbound_config_fee_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # 经手人三段：建单、发运、接收。与采购的"下单/审批/收货"同思路——
    # 出问题时要能找到"是谁把这票货发出去的"，而不是只看到一条 system。
    created_by: Mapped[str] = mapped_column(String(64))
    shipped_by: Mapped[str | None] = mapped_column(String(64))
    received_by: Mapped[str | None] = mapped_column(String(64))
    closed_by: Mapped[str | None] = mapped_column(String(64))
    # 数据来源：manual 手工录入 / import 导表 / api 接口同步
    source: Mapped[str] = mapped_column(String(16), default="manual")
    # 最近一次"从平台看回来"的时间。这是本域最重要的一个字段：
    # 它决定这条记录能不能被用来做判断（见 `/fba/sync-status`）。
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_note: Mapped[str | None] = mapped_column(String(240))
    note: Mapped[str | None] = mapped_column(String(240))
    cancel_reason: Mapped[str | None] = mapped_column(String(240))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FbaShipmentLine(Base):
    """货件里的 SKU 行：计划多少、实发多少、亚马逊接收多少。

    三个数量必须分开存，而不是只存"实发"和"接收"：
    计划数回答"我本来想发多少"（改计划要重新报备），实发数回答"我到底装了多少"
    （报关与提单要一致），接收数回答"亚马逊认了多少"（索赔的唯一依据）。
    三者中任意两个合并，都会让差异归因变成猜。
    """

    __tablename__ = "fba_shipment_line"
    __table_args__ = (
        # 同一货件里同一 SKU 汇总成一行。允许重复行会让"件数"在列表页被算两遍。
        UniqueConstraint("shipment_id", "sku", name="uk_fba_line_ship_sku"),
    )

    id: Mapped[str] = _id()
    shipment_id: Mapped[str] = mapped_column(String(32), ForeignKey("fba_shipment.id"))
    sku: Mapped[str] = mapped_column(String(64))
    asin: Mapped[str | None] = mapped_column(String(32))
    msku: Mapped[str | None] = mapped_column(String(96))
    product_title: Mapped[str | None] = mapped_column(String(200))
    qty_planned: Mapped[int] = mapped_column(Integer, default=0)
    qty_shipped: Mapped[int] = mapped_column(Integer, default=0)
    qty_received: Mapped[int] = mapped_column(Integer, default=0)
    box_count: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FbaClaim(Base):
    """接收差异索赔工单（短少 / 破损）。

    为什么必须有这张表，而不是在货件行上标个"差异=12"就完事：
    差异只是一个数字，索赔是一个**有截止日期、有证据、有结果**的流程。三个状态缺一不可：

    - `open`：已发现差异，还没提交。**倒计时从货件接收日开始走**，这是最容易被忽略的阶段；
    - `submitted`：已提交，等亚马逊裁定（现实里要等 1–3 个月）；
    - `accepted / rejected`：有了结果，赔付金额落 `amount_usd`；
    - `expired`：窗口过了还没提交，等于**钱已经丢了**。这个状态不是"未完成"，
      而是要进月度损失报表的事实——所以它必须是一个独立终态，不能和 `open` 混在一起。

    `window_days` 存在行上而不是读全局配置：政策会变，历史工单必须保留"当时按多少天算的"。
    """

    __tablename__ = "fba_claim"
    __table_args__ = (
        UniqueConstraint("claim_no", name="uk_fba_claim_no"),
        Index("ix_fba_claim_status_window", "status", "window_end"),
    )

    id: Mapped[str] = _id()
    claim_no: Mapped[str] = mapped_column(String(32))
    shipment_id: Mapped[str] = mapped_column(String(32), ForeignKey("fba_shipment.id"))
    # 冗余货件号：索赔台账要在不看货件表的情况下能读，且货件被重置后工单仍可追溯。
    shipment_no: Mapped[str] = mapped_column(String(32))
    platform_shipment_id: Mapped[str | None] = mapped_column(String(32))
    sku: Mapped[str] = mapped_column(String(64))
    # shortage 短少 / damaged 破损
    claim_type: Mapped[str] = mapped_column(String(16), default="shortage")
    qty_short: Mapped[int] = mapped_column(Integer, default=0)
    qty_damaged: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="open")
    window_days: Mapped[int] = mapped_column(Integer, default=270)
    window_end: Mapped[date] = mapped_column(Date)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # 证据清单（装箱单号、签收单、开箱照片文件名）。空证据提交上去基本必被驳回，
    # 所以提交前会校验它非空——这条规则写在路由里，不写在注释里。
    evidence: Mapped[list[str] | None] = mapped_column(JSONType)
    note: Mapped[str | None] = mapped_column(String(240))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FbaInventory(Base):
    """FBA 库存快照（按 SKU × FC × 采集日）。

    与自有仓的 `inventory_snapshot` 分表，因为 FBA 的库存结构多两层：

    - **在途/在接收**（inbound）：货已发出、亚马逊还没上架。这部分既不算可售，
      也不能当"没有"——它正是断货判断里最容易漏掉的一块；
    - **库龄分段**：长期仓储费按 181/271/365 天分段计费，"可售 800 件"里有 300 件
      已经放了 300 天，结论完全相反。只存一个总数，滞销就永远发现不了。

    快照按日存，不覆盖：FBA 库存的变化原因（卖出、退货、移除）只有对比两天才能看出来。
    """

    __tablename__ = "fba_inventory"
    __table_args__ = (
        UniqueConstraint("sku", "fulfillment_center", "snapshot_date", name="uk_fba_inv_sku_fc_date"),
        Index("ix_fba_inv_date", "snapshot_date"),
    )

    id: Mapped[str] = _id()
    sku: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    fulfillment_center: Mapped[str] = mapped_column(String(16))
    snapshot_date: Mapped[date] = mapped_column(Date)
    available_qty: Mapped[int] = mapped_column(Integer, default=0)
    reserved_qty: Mapped[int] = mapped_column(Integer, default=0)
    inbound_qty: Mapped[int] = mapped_column(Integer, default=0)
    unfulfillable_qty: Mapped[int] = mapped_column(Integer, default=0)
    age_0_90: Mapped[int] = mapped_column(Integer, default=0)
    age_91_180: Mapped[int] = mapped_column(Integer, default=0)
    age_181_270: Mapped[int] = mapped_column(Integer, default=0)
    age_271_365: Mapped[int] = mapped_column(Integer, default=0)
    age_365_plus: Mapped[int] = mapped_column(Integer, default=0)
    # 当月仓储费与其中的长期仓储费。拆开记是因为前者是"贵不贵"，后者是"该不该清"。
    storage_fee_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    long_term_storage_fee_usd: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# 审核与决策域（2026-11 新增）
#
# 这块解决的是「AI 给了建议、单据也立起来了，但人到底什么时候看、看完怎么表态」
# 这一整段空白。改造之前，人的动作只有两个入口：
#   - P6 审批页：一张表 + 通过/驳回两个按钮；
#   - 各业务页自己的按钮（核销、提交索赔、转采购单）。
# 这两个入口共同的毛病是**没有"处理过程"**：谁先看到的、谁认领了、卡了多久、
# 为什么否、驳回理由能不能统计——全部没有。国内商家后台（千牛、京东商家后台、
# 拼多多商家后台）在这一层的做法高度一致：统一待办池 + 认领 + 倒计时 + 原因码 +
# 抽检。这一域就是把这几件事补上。
#
# 三个刻意的取舍：
# ① **不复制"超时自动同意"**。淘宝的退款超时自动同意是对买家的兜底，方向是对外；
#    这里的单子是"要不要花这笔钱 / 要不要改这笔库存"，超时自动同意等于无人签字放行。
#    所以超时只允许升级（小二介入）或告警，`auto_approve` 在服务层被硬拒。
# ② **改后重提必须重新走审批**。允许"改一下就通过"等于给了审核人绕过金额档位的后门。
# ③ **拒绝也要有结构**。原因码是枚举而不是自由文本，否则"驳回原因"永远统计不出来，
#    下个月还会因为同一个原因驳同一类单。
# ---------------------------------------------------------------------------

# 还在等人处理的状态。`returned` 是"退回发起方补充材料"，单子没结束，
# 只是暂时不在处理人手里——把它算成终态，补充完就没人接着看了。
OPEN_REVIEW_STATUSES: tuple[str, ...] = ("pending", "claimed", "escalated", "returned")


class ReviewItem(Base):
    """审核事项：一个业务对象在审核台上的一次"待表态"。

    **为什么不把审核状态直接加到 approval / fba_claim 上。**
    这三类对象的状态机是各自业务的核心（审批要分级、索赔有平台裁定），
    往上面再加一套"认领/超时/抽检"字段，会让两边状态互相打架：审批单 approved 了，
    审核事项还 claimed；索赔 expired 了，审核事项还 pending。所以审核域是一层
    **队列视图 + 处置记录**，业务状态仍以原表为准，`(source_type, source_id)` 唯一。

    这个唯一键还有第二个作用：**驳回后不会自动重新入池**。否则运营驳回一张差异单，
    下次刷新又出现一张一模一样的，人只会学会无视这个列表。
    """

    __tablename__ = "review_item"
    __table_args__ = (
        UniqueConstraint("source_type", "source_id", name="uk_review_source"),
        UniqueConstraint("review_no", name="uk_review_no"),
        # 列表默认「待处理 + 按到期时间升序」：快超时的必须排在最上面
        Index("ix_review_status_due", "status", "due_at"),
        Index("ix_review_assignee", "assignee", "status"),
        Index("ix_review_role", "assign_role", "status"),
    )

    id: Mapped[str] = _id()
    review_no: Mapped[str] = mapped_column(String(32))
    # approval 审批单 / fba_claim 索赔工单 / discrepancy 账实差异
    source_type: Mapped[str] = mapped_column(String(24))
    source_id: Mapped[str] = mapped_column(String(64))
    # 冗余业务单号：审核台要在不联表的情况下就能读，且源对象被重置后仍可追溯
    source_no: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(120))
    summary: Mapped[str] = mapped_column(String(400))
    # low / medium / high。风险等级决定"能不能批量、要不要升级"，
    # 不是装饰：批量按钮只对 low 开放。
    risk_level: Mapped[str] = mapped_column(String(8), default="medium")
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    currency: Mapped[str | None] = mapped_column(String(3))
    # AI/系统的原始建议（action / payload / rationale / confidence / agent）。
    # 存快照而不是读实时对象：**人审的是当时那个建议**，事后业务数据变了，
    # 复盘"为什么会同意"必须还能看到当时的依据。
    suggested: Mapped[Any | None] = mapped_column(JSONType)
    # 人实际决定的内容（改后通过时的终稿）。与 suggested 的差异就是"人改了什么"，
    # 这是判断建议质量最直接的一手数据。
    final_action: Mapped[Any | None] = mapped_column(JSONType)
    evidence: Mapped[Any | None] = mapped_column(JSONType)

    status: Mapped[str] = mapped_column(String(16), default="pending")
    # 认领人 / 应审角色。`assign_role` 一直有值（决定"该谁看"），
    # `assignee` 只在被认领后才有值（决定"谁正在看"）。
    assignee: Mapped[str | None] = mapped_column(String(64))
    assign_role: Mapped[str] = mapped_column(String(32))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 认领租约。没有它，一个人点开抽屉去倒杯水，这张单就永远挂在他名下了。
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    decision: Mapped[str | None] = mapped_column(String(16))
    reason_code: Mapped[str | None] = mapped_column(String(32))
    decision_note: Mapped[str | None] = mapped_column(String(400))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_by_role: Mapped[str | None] = mapped_column(String(32))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sla_hours: Mapped[int] = mapped_column(Integer, default=24)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 超时动作：escalate 升级 / alert 仅告警 / return 退回补充。
    # 刻意没有 auto_approve（见本段开头）。
    timeout_action: Mapped[str] = mapped_column(String(16), default="escalate")
    # 超时动作执行过一次的时间。没有它，每次刷新列表都会重复升级一遍。
    sla_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalate_level: Mapped[int] = mapped_column(Integer, default=1)
    # 抽检不合格被打回的次数。同一张单被打回两次，问题多半不在单上而在人上。
    rework_count: Mapped[int] = mapped_column(Integer, default=0)

    sample_status: Mapped[str] = mapped_column(String(16), default="none")
    sampled_by: Mapped[str | None] = mapped_column(String(64))
    sampled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sample_note: Mapped[str | None] = mapped_column(String(240))

    snapshot_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReviewEvent(Base):
    """审核轨迹：认领、驳回、升级、超时、抽检，每一步一条。

    单独成表而不是往 `payload` 里追加数组，原因和审批级次一样：
    轨迹要能按时间查、按动作统计（"这个月有多少单是靠超时升级才动的"），
    塞进 JSON 就只剩"能读"这一个用途。
    """

    __tablename__ = "review_event"
    __table_args__ = (Index("ix_review_event_item", "review_id", "created_at"),)

    id: Mapped[str] = _id()
    review_id: Mapped[str] = mapped_column(String(32), ForeignKey("review_item.id"))
    action: Mapped[str] = mapped_column(String(24))
    actor: Mapped[str] = mapped_column(String(64))
    role: Mapped[str | None] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    reason_code: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(String(400))
    payload: Mapped[Any | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReviewRule(Base):
    """审核规则：某类事项、某个风险等级，多久必须处理完、超时怎么办、归谁审。

    `risk_level = "any"` 是兜底档：没有更具体的行时用它。这样新增一个风险等级
    不会让事项直接没有 SLA（没有 SLA 的事项在列表里永远显示"还剩 --"，等于没人管）。
    """

    __tablename__ = "review_rule"
    __table_args__ = (UniqueConstraint("source_type", "risk_level", name="uk_review_rule"),)

    id: Mapped[str] = _id()
    source_type: Mapped[str] = mapped_column(String(24))
    risk_level: Mapped[str] = mapped_column(String(8), default="any")
    sla_hours: Mapped[int] = mapped_column(Integer, default=24)
    timeout_action: Mapped[str] = mapped_column(String(16), default="escalate")
    assign_role: Mapped[str] = mapped_column(String(32))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# 商品与运营域（2026-11 新增）
#
# 这一域补的是「领星式菜单」里最容易被做成空壳的一段：商品、订单、自发货、
# 发票、运营、促销、售后。做之前先确认了一件事——**这些页面背后必须是表，
# 不是前端拼出来的常量**，否则演示时任何一个数字都答不出"从哪来"。
#
# 与仓储域的分界线是「谁对数量负责」：
# - 仓储域的 inbound_order / batch / inventory_snapshot 记录**我方仓内**的实物；
# - 这里的 channel_order 记录**平台侧**的订单事实，我方只读不改（除了发货标记）。
#   平台订单的金额是客户付的，仓里的库存是我方的资产，混在一张表里，
#   "已售未发"和"已发未收"两种状态会互相污染。
#
# 六张表的分工：
#   channel_order     平台订单明细（订单列表 / 自发货订单 / 标发）
#   shipment_rule     自发货规则（订单规则；命中靠规则而不是靠人记）
#   price_change_task 调价队列（改价必须先申请，不能直接改 listing.price）
#   nfe_invoice       巴西电子发票（NFe 是法定凭证，与内部发票台账分开）
#   ops_log           运营日志（谁在什么时候动了哪个商品）
#   ops_todo          运营待办（从日志与异常里长出来的待办，不是手填清单）
# ---------------------------------------------------------------------------


class ChannelOrder(Base):
    """平台订单明细：一条 = 一个订单里的一行商品。

    为什么按行拆而不按单存：一个订单可能同时含 FBA 与自发货两种履约方式
    （亚马逊允许混合购物车），按单存就得在 JSON 里塞两套发货信息，
    而"标发"这个动作恰恰是针对**行**的——标了 FBA 那行就不该出现在待标发列表里。

    `ship_status` 与 `status` 分开是两个维度：
    - `status` 是订单生命周期（客户侧的）：已付款 / 已发货 / 已签收 / 退款 / 取消；
    - `ship_status` 是我方履约进度：待标发 / 已出单 / 已交运 / 异常。
    合并成一个字段，就会出现"客户已签收但系统显示待标发"这种自相矛盾的行——
    因为签收是平台回传的，标发是我方动作，两者不同步是常态，必须分别记。
    """

    __tablename__ = "channel_order"
    __table_args__ = (
        UniqueConstraint("order_no", "sku", name="uk_channel_order_line"),
        Index("ix_channel_order_status", "status"),
        Index("ix_channel_order_ship", "ship_status"),
        Index("ix_channel_order_date", "ordered_at"),
    )

    id: Mapped[str] = _id()
    order_no: Mapped[str] = mapped_column(String(40))
    channel: Mapped[str] = mapped_column(String(32))
    store_name: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    sku: Mapped[str] = mapped_column(String(64))
    msku: Mapped[str | None] = mapped_column(String(96))
    qty: Mapped[int] = mapped_column(Integer, default=1)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    item_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    shipping_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    refund_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    # paid / shipped / delivered / refunded / cancelled / after_sale
    status: Mapped[str] = mapped_column(String(16), default="paid")
    # FBA（平台仓发货）/ FBM（自发货）
    fulfillment: Mapped[str] = mapped_column(String(8), default="FBA")
    # pending 待标发 / labeled 已出单 / shipped 已交运 / exception 异常 / not_required（FBA 无需标发）
    ship_status: Mapped[str] = mapped_column(String(16), default="pending")
    tracking_no: Mapped[str | None] = mapped_column(String(64))
    carrier: Mapped[str | None] = mapped_column(String(32))
    buyer_country: Mapped[str] = mapped_column(String(8), default="US")
    ordered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 平台承诺的最晚发货时间。超过它未标发，亚马逊会记一笔迟发，
    # 而迟发率是账号健康指标，所以这一列必须有，不能靠 ordered_at + 常量推。
    promised_ship_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ShipmentRule(Base):
    """自发货订单规则：满足条件就自动定承运商 / 自动标发 / 挂起待人工。

    `hit_count` 是刻意落的计数而不是实时算：规则有没有用，取决于它到底命中过几次。
    一条从不命中的规则等于一段死代码，但它在界面上看起来和有用的规则一模一样。
    """

    __tablename__ = "shipment_rule"
    __table_args__ = (UniqueConstraint("rule_no", name="uk_shipment_rule_no"),)

    id: Mapped[str] = _id()
    rule_no: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(80))
    priority: Mapped[int] = mapped_column(Integer, default=100)
    condition_text: Mapped[str] = mapped_column(String(200))
    action_text: Mapped[str] = mapped_column(String(200))
    # auto_ship 自动标发 / hold 挂起 / assign_carrier 指定承运商 / split 拆单
    action_type: Mapped[str] = mapped_column(String(24), default="auto_ship")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PriceChangeTask(Base):
    """调价队列：改价必须先有申请单，不能直接改 `listing.price`。

    原因是价格是多来源的：运营要调、促销要降、清货要清，三方同时改一个 SKU 时，
    直接改字段就变成"最后保存的人赢"，而输的那一方不会收到任何通知。
    申请单把"为什么改、改到多少、谁批的"固定下来，price 只在 applied 时被写一次。
    """

    __tablename__ = "price_change_task"
    __table_args__ = (
        UniqueConstraint("task_no", name="uk_price_task_no"),
        Index("ix_price_task_status", "status"),
    )

    id: Mapped[str] = _id()
    task_no: Mapped[str] = mapped_column(String(32))
    sku: Mapped[str] = mapped_column(String(64))
    store_name: Mapped[str] = mapped_column(String(64))
    market: Mapped[str] = mapped_column(String(8), default="US")
    current_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    target_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # price_war 跟价 / clearance 清货 / promo 促销 / cost_up 成本上涨 / manual 人工
    reason_code: Mapped[str] = mapped_column(String(24), default="manual")
    reason_text: Mapped[str] = mapped_column(String(200), default="")
    # pending / approved / applied / rejected / expired
    status: Mapped[str] = mapped_column(String(16), default="pending")
    requested_by: Mapped[str | None] = mapped_column(String(32))
    decided_by: Mapped[str | None] = mapped_column(String(32))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NfeInvoice(Base):
    """巴西电子发票（Nota Fiscal Eletrônica）。

    与 `fin_invoice`（内部发票台账）刻意分表：NFe 是**法定凭证**，有签发号、
    CFOP 税则编码、买方税号，作废要留理由并受时限约束；内部台账是"我们记了这笔票"，
    两者对不上时，缺的是税不是账。塞进同一张表，对账时无法区分"没开票"与"开了没登记"。
    """

    __tablename__ = "nfe_invoice"
    __table_args__ = (
        UniqueConstraint("nfe_no", name="uk_nfe_no"),
        Index("ix_nfe_status", "status"),
    )

    id: Mapped[str] = _id()
    nfe_no: Mapped[str] = mapped_column(String(48))
    access_key: Mapped[str | None] = mapped_column(String(64))
    order_no: Mapped[str | None] = mapped_column(String(40))
    store_name: Mapped[str] = mapped_column(String(64))
    buyer_doc: Mapped[str | None] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(3), default="BRL")
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    tax_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=0)
    cfop: Mapped[str | None] = mapped_column(String(8))
    # draft 待签发 / issued 已签发 / cancelled 已作废 / rejected 被驳回
    status: Mapped[str] = mapped_column(String(16), default="draft")
    reject_reason: Mapped[str | None] = mapped_column(String(200))
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OpsLog(Base):
    """运营日志：谁在什么时候动了哪个商品。

    这张表不替代 `action_log`：`action_log` 记的是**会改变数据状态的业务动作**
    （下单、审批、收货），带 before/after；运营日志记的是**判断与沟通**
    （"这个 listing 图片太旧，让设计改"），没有 before/after，但它是运营交接班的依据。
    合成一张表的结果是：action_log 被大量无状态变更的记录稀释，审计时反而找不到关键动作。
    """

    __tablename__ = "ops_log"
    __table_args__ = (Index("ix_ops_log_created", "created_at"),)

    id: Mapped[str] = _id()
    actor: Mapped[str] = mapped_column(String(32))
    # listing / price / promotion / stock / service / other
    object_type: Mapped[str] = mapped_column(String(24), default="other")
    object_ref: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    summary: Mapped[str] = mapped_column(String(300))
    detail: Mapped[Any | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OpsTodo(Base):
    """运营待办：从异常与日志里长出来的事，不是手填清单。

    `source_type` + `source_ref` 必须指回一个真实对象（订单 / 商品 / 调价单 / 缺货 SKU），
    否则待办会退化成"一个可以随便勾掉的列表"，勾完什么也没发生。
    """

    __tablename__ = "ops_todo"
    __table_args__ = (
        UniqueConstraint("todo_no", name="uk_ops_todo_no"),
        Index("ix_ops_todo_status", "status"),
    )

    id: Mapped[str] = _id()
    todo_no: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(200))
    # order / listing / price / stockout / service / promotion
    source_type: Mapped[str] = mapped_column(String(24))
    source_ref: Mapped[str | None] = mapped_column(String(64))
    # P0 / P1 / P2
    priority: Mapped[str] = mapped_column(String(4), default="P1")
    # open / doing / done / dropped
    status: Mapped[str] = mapped_column(String(16), default="open")
    assign_role: Mapped[str | None] = mapped_column(String(32))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AppFile(Base):
    """附件台账：单据扫描件、装箱单、退货照片、导入源文件。

    为什么文件信息必须入库，而不是"放磁盘 + 前端记个路径"：
    附件要能回答"谁在什么时候给哪张单传了什么"，否则审计问"这张发票是谁传的"
    只能去翻文件系统时间戳，而时间戳不认人。

    `sha256` 的用途不是去重（同一个人重复传同一张单是正常操作，去重会让第二次上传
    变成"文件不见了"），而是备份校验与内容比对时能证明两份是同一份文件。

    删除用 `deleted_at` 软删：附件是审计链的一部分，物理删掉之后
    "这条日志说有个附件"就成了悬空引用。
    """

    __tablename__ = "app_file"
    __table_args__ = (
        UniqueConstraint("file_no", name="uk_app_file_no"),
        Index("ix_app_file_biz", "biz_type", "biz_ref"),
        Index("ix_app_file_sha", "sha256"),
    )

    id: Mapped[str] = _id()
    file_no: Mapped[str] = mapped_column(String(32))
    # 原始文件名的展示版（已清洗），不参与任何路径拼接
    filename: Mapped[str] = mapped_column(String(160))
    content_type: Mapped[str] = mapped_column(String(96), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_path: Mapped[str] = mapped_column(String(200))
    # order / invoice / ticket / return / fba / import / general
    biz_type: Mapped[str] = mapped_column(String(24), default="general")
    biz_ref: Mapped[str] = mapped_column(String(64), default="")
    uploaded_by: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[str | None] = mapped_column(String(64))
    # 病毒扫描结果：passed / infected / skipped / error。
    # 库里必须留这一列，而不是"扫过就算"——用户有权知道某个附件到底扫没扫过
    # （没配 ClamAV 时是 skipped，不能显示成"已检查"）。
    scan_status: Mapped[str] = mapped_column(String(16), default="skipped", server_default="skipped")
    scan_detail: Mapped[str | None] = mapped_column(String(200))
    # 物理清理时间。非空表示"行还在、字节已销毁"，此时下载返回 410。
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AiEvalSample(Base):
    """人工沉淀的回归样本：线上被改过的案例，变成下次评测的考点。

    为什么需要它：原来评测集是写死在 `core/agents/eval.py` 里的常量，
    只有开发能加。但真正说明"模型哪里判断得不对"的证据，恰恰产生在业务侧——
    审核人把结论改了、把动作删了、把证据补了。这些修订如果只躺在 `output_revision`
    里，下次换模型时同样的错还会再犯一次。

    `source=revision` 表示它来自某次人工修订（`source_ref` 存修订的 run_id#revision_no），
    `source=manual` 表示人工新建。评测装载时两类一起跑，样本量随业务自然增长。
    """

    __tablename__ = "ai_eval_sample"
    __table_args__ = (
        UniqueConstraint("case_no", name="uk_eval_sample_no"),
        Index("ix_eval_sample_agent", "agent", "enabled"),
    )

    id: Mapped[str] = _id()
    case_no: Mapped[str] = mapped_column(String(48))
    agent: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(200))
    # 触发这次运行需要的输入（sku / warehouse_code 等），与 CASES 里的 input 同构
    input: Mapped[Any] = mapped_column(JSONType, default=dict)
    # 断言口径；留空则用默认的结构断言。刻意不存"期望的自然语言"，那东西无法自动判定
    expect: Mapped[Any] = mapped_column(JSONType, default=dict)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # revision / manual
    source_ref: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AiRelease(Base):
    """AI 能力发布台账：谁能上线、依据是哪次评测。

    原来 `ai_eval_run.verdict` 已经能判 pass / warn / block，但**没有任何地方消费它**——
    判定写在库里，发布照旧靠人记得"上次好像没过"。这条门禁把两者接上：
    最近窗口内存在 block 的评测时，发布申请直接 409，并给出那次评测的单号。

    为什么不是"自动阻止代码部署"：本系统的提示词版本与模型都可由配置切换，
    没有独立的发布流水线可拦；能拦的是"在系统里登记一次发布"这个动作，
    让每次上线都有据可查。这比假装拦住了更诚实。
    """

    __tablename__ = "ai_release"
    __table_args__ = (
        UniqueConstraint("release_no", name="uk_ai_release_no"),
        Index("ix_ai_release_agent", "agent", "created_at"),
    )

    id: Mapped[str] = _id()
    release_no: Mapped[str] = mapped_column(String(32))
    agent: Mapped[str] = mapped_column(String(32))
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    eval_run_no: Mapped[str | None] = mapped_column(String(32))
    # pass / warn / block —— 与评测判定同一套词，避免"门禁说 A、评测说 B"
    verdict: Mapped[str] = mapped_column(String(16), default="pass")
    # approved / blocked / withdrawn
    status: Mapped[str] = mapped_column(String(16), default="approved")
    reason: Mapped[str | None] = mapped_column(Text)
    requested_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PromptSnapshot(Base):
    """提示词内容级登记：某个 (Agent, 版本号, 内容指纹) 曾在什么时候生效过。

    **为什么不能只靠 git。** 提示词改动走的是编辑器和提交，不经过任何 API，
    所以"改了什么"能靠 digest 比对发现，但"谁在什么时候改的"必须另找来源。
    而镜像里没有 `.git`（Dockerfile 只 COPY 源码），生产上 git 归属根本不可用——
    只靠 git 的审计在开发机上是完整的、上线后是空的。

    **为什么存全文而不只存指纹。** 审计必须能回答"原来写的是什么、改成了什么"。
    只存指纹只能证明"不一样"，证明不了"差在哪"；更关键的是，旧版正文没了，
    就没法把旧提示词重跑一遍去对比结论——而那正是排查"同一份数据为什么这次结论变了"
    的唯一手段。

    **为什么时间用墙上时间而不是业务时钟。** 本系统有业务时钟，可以时间旅行到
    上个月演示。审计时间如果跟着业务时钟走，一次演示就能让"提示词是上周改的"
    变成"提示词是一个月前改的"，审计价值直接归零。
    """

    __tablename__ = "prompt_snapshot"
    __table_args__ = (
        # 同一版本号可以被改多次（这正是要抓的事），所以唯一键必须带上 digest：
        # 只用 (agent, version) 会在第一次发现"内容变了"时直接插不进去。
        UniqueConstraint("agent", "version", "digest", name="uk_prompt_snapshot"),
        Index("ix_prompt_snapshot_agent", "agent", "last_seen_at"),
    )

    id: Mapped[str] = _id()
    agent: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(16))
    # 12 位：这是"内容有没有变"的标记，不是密码学用途
    digest: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer, default=0)
    path: Mapped[str] = mapped_column(String(255))
    # git / env / unknown。**必须记来源**：`unknown` 容易被读成"没人改"，
    # 有这一列才能区分"确实查不到"和"还没查"。
    origin: Mapped[str] = mapped_column(String(16), default="unknown")
    origin_actor: Mapped[str | None] = mapped_column(String(64))
    # 首次被看到（登记）与最近一次被看到（每次扫描刷新）。
    # 后者用来回答"这一版还在不在线"，而不是"曾经存在过"。
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 指纹算法版本。没有它，算法一旦升级（比如加行尾归一化），旧行会被
    # 新算法算出不同的指纹，于是"一次正常升级"会被记成几十条"提示词被偷改"。
    # 有了这一列，算法不同就当"未登记过"重新记一条，而不是编造一次内容变更。
    algo: Mapped[str] = mapped_column(String(16), default="", server_default="")


class DataScope(Base):
    """数据范围：账号可见的仓库（店铺）白名单。

    为什么不直接给 app_user 加一列 String：范围是多值、会变、要审计，
    塞进用户表就变成"改一个字段"而不是"一次授权"，也没法追溯是谁改的。

    **无记录 = 不限制**。这不是偷懒，是迁移路径：
    现存账号没有被配过范围，硬收紧会让所有人第二天看不到数据；
    只有显式写过白名单的账号才进入隔离状态。

    显式空集用哨兵 `warehouse_code="__DENY_ALL__"` 落库：无行表示"没配过"，
    哨兵行表示"配过，但什么都不给看"。两者在 API 上必须表现出不同语义。
    """

    __tablename__ = "data_scope"
    __table_args__ = (
        UniqueConstraint("subject_type", "subject_id", "warehouse_code", name="uk_data_scope"),
        Index("ix_data_scope_subject", "subject_type", "subject_id"),
    )

    id: Mapped[str] = _id()
    # user / role。用户级优先于角色级：调岗时改角色一次生效，
    # 临时授权某个人看另一个仓时只加一行，不必新建角色。
    subject_type: Mapped[str] = mapped_column(String(16))
    subject_id: Mapped[str] = mapped_column(String(64))
    warehouse_code: Mapped[str] = mapped_column(String(16))
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DataScopeStore(Base):
    """店铺级数据范围：账号可见的店铺白名单。与 `DataScope` 分表而不是复用它。

    为什么不给 `data_scope` 加一列 `store_code`：
    ① 那张表的 `warehouse_code` 是 NOT NULL，改成可空要重建表，而本项目的迁移体系
       只做「加列」；
    ② 复用一张表还要多一个"这一行是仓库还是店铺"的判别列，一旦某行两个都填或都不填，
       范围就变成一句谁都说不清的话。分表之后每个维度各自 NOT NULL，语义没有歧义。

    语义与仓库范围完全一致：**无记录 = 不限制**，哨兵 `__DENY_ALL__` = 显式全拒。
    两个维度互相独立：只配了店铺范围的人，仓库维度仍然不限——合成一个开关会让
    "我只是想让他少看两家店"顺手把他所有仓库也锁掉。
    """

    __tablename__ = "data_scope_store"
    __table_args__ = (
        UniqueConstraint("subject_type", "subject_id", "store_code", name="uk_data_scope_store"),
        Index("ix_data_scope_store_subject", "subject_type", "subject_id"),
    )

    id: Mapped[str] = _id()
    subject_type: Mapped[str] = mapped_column(String(16))
    subject_id: Mapped[str] = mapped_column(String(64))
    # 对外用店铺编号（ST-0001）而不是内部 id：编号是给人看的、进 URL 的，
    # 内部 id 会诱使前端拿它拼链接，之后换主键生成方式就得兼容旧链接。
    store_code: Mapped[str] = mapped_column(String(16))
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# 店铺域（2026-11 新增）
#
# 店铺在这个系统里原本**没有实体**：`listing`、`fin_channel_order`、`fin_settlement`、
# `channel_order`、`fba_shipment`、`price_change_task`、`nfe_invoice` 七张表各存一个
# `store_name` 字符串，靠"大家写一样"来关联。跑演示够用，但要做多店铺经营就必须回答
# 三个它答不了的问题：这家店在哪个平台、授权还在不在、上次同步是什么时候。
#
# 为什么补实体时**不给那七张表加 `store_id`**：它们的唯一键、报表口径、导出格式
# 全都建立在 `store_name` 上，换主关联键等于把订单、结算、发票三条线的历史重算一遍，
# 收益（少一个字符串连接）远小于回归风险。所以 `store.name` 与历史 `store_name`
# **共用同一个取值空间**，靠唯一键保证不写错名字。
#
# 代价必须说清楚：改名要级联七张表。因此 `name` 只在授权前可改，
# 授权后改名走专门的一次性操作并落审计（见 `core/stores/service.py`）。
#
# 凭据单独一张表而不是在 `store` 上加两列，是为了让"列表页查 20 家店"这个最常见的
# 查询在物理上就拿不到令牌——比"每个接口都记得脱敏"可靠得多。
# ---------------------------------------------------------------------------


class Store(Base):
    """店铺注册表。一行 = 一个平台账号在一个站点上的一家店。

    为什么 `platform` / `auth_status` 不加 `CHECK` 枚举约束：本项目迁移体系只做
    「加列」，枚举一旦写进 DDL，将来新增平台（Temu、Shopee）就得改表结构。
    白名单落在 `core/stores/service.py` 的常量里，接口层校验，测试覆盖。

    `data_source` 与 `auth_status` 是两件事：前者回答"页面上的数从哪来"
    （`none` 无同步 / `sandbox` 仿真 / `live` 真实），后者回答"授权还有效吗"。
    合成一个字段会导致"沙箱同步的店显示成未授权"或"真实店铺被当成演示数据"。
    """

    __tablename__ = "store"
    __table_args__ = (
        UniqueConstraint("code", name="uk_store_code"),
        UniqueConstraint("name", name="uk_store_name"),
        Index("ix_store_platform", "platform"),
        Index("ix_store_auth_status", "auth_status"),
        # 只防"标了已授权却没有授权时间"这种自相矛盾的行。状态取值本身由代码层管。
        CheckConstraint(
            "auth_status <> 'authorized' OR authorized_at IS NOT NULL", name="ck_store_auth_time"
        ),
    )

    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(16))
    # 与七张历史表的 store_name 同一取值空间，同步写数时用它关联
    name: Mapped[str] = mapped_column(String(64))
    # amazon / tiktok / walmart / shopify（白名单见 core/stores/service.py PLATFORMS）
    platform: Mapped[str] = mapped_column(String(16))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    # Amazon 的 selling_partner_id / TikTok 的 shop_id；手工店铺为空
    seller_id: Mapped[str | None] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    timezone: Mapped[str] = mapped_column(String(32), default="UTC")
    # pending 待授权 / authorized 已授权 / expired 已过期 / revoked 已撤销
    # error 授权失败 / manual 人工维护（无可对接通道的存量店铺）
    auth_status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    # none / sandbox / live —— 页面右上角那条数据来源说明读的就是这一列
    data_source: Mapped[str] = mapped_column(String(16), default="none", server_default="none")
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 冗余自凭据表：列表页要"提前 7 天提示续期"，为此多查一张表不值得
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # idle / running / ok / partial / failed
    sync_status: Mapped[str] = mapped_column(String(16), default="idle", server_default="idle")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 定时同步（二期）：NULL = 跟着全局默认走（默认开）。
    #
    # 为什么用「NULL 表示跟随默认」而不是 `default=True`：
    # ① 迁移只加列，给存量行写死 True/False 都是一种判断，而这两件事都该由部署方决定；
    # ② 全局默认（`STORE_SYNC_INTERVAL_MINUTES`）改一次要对所有未单独设置的店生效，
    #    落成具体值之后，改配置就只影响新店，老店悄悄留在旧节奏上。
    auto_sync: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # 单店覆盖同步间隔（分钟）。同样 NULL = 跟随全局默认。
    sync_interval_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 截断 200 字；完整原文在 store_sync_run.error
    last_error: Mapped[str | None] = mapped_column(String(200))
    note: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StoreCredential(Base):
    """店铺授权凭据。`store_id` 唯一，一店只留一份当前凭据。

    重新授权 = 覆盖这一行并推进 `rotated_at`，不新增行：留多行会让"当前用哪个令牌"
    变成一个要靠时间排序猜的问题，而令牌用错的表现是接口 401，不是数据错。

    `key_version` 是为密钥轮换留的：换 `STORE_TOKEN_KEY` 时旧密文仍能按旧版本解密，
    否则一次密钥轮换等于把全部店铺重新授权一遍。
    """

    __tablename__ = "store_credential"
    __table_args__ = (UniqueConstraint("store_id", name="uk_store_credential"),)

    id: Mapped[str] = _id()
    store_id: Mapped[str] = mapped_column(String(32), ForeignKey("store.id"))
    # AES-GCM 密文（base64）。列名带 _enc 是给后来的人看的：这里不是明文
    access_token_enc: Mapped[str] = mapped_column(Text)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    token_type: Mapped[str] = mapped_column(String(16), default="bearer")
    # oauth 回调自动写入 / manual 人工粘贴。决定页面能不能承诺"到期自动续期"：
    # 手工令牌刷新不了，到期就是到期，这一点必须在页面上说出来。
    source: Mapped[str] = mapped_column(String(16), default="oauth", server_default="oauth")
    # 空格分隔的 scope 原文，详情页用它回答"授了哪些权"
    scopes: Mapped[str | None] = mapped_column(String(500))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    key_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StoreAuthSession(Base):
    """一次 OAuth 授权尝试。`state` 是防 CSRF 的一次性票据。

    为什么 `state` 存在服务端而不是签个名让前端带着：签名只能证明"是我发的"，
    证明不了"这个票据没用过"。授权码可以被重放，票据必须能作废，所以要有 `consumed_at`。

    `store_name` 在首次授权时是运营填的名字（回调时用来判重），重新授权时为空
    ——重新授权不允许改名，理由见 `store.name` 的注释。
    """

    __tablename__ = "store_auth_session"
    __table_args__ = (
        UniqueConstraint("state", name="uk_store_auth_state"),
        Index("ix_auth_session_expires", "expires_at"),
    )

    id: Mapped[str] = _id()
    state: Mapped[str] = mapped_column(String(64))
    platform: Mapped[str] = mapped_column(String(16))
    # 重新授权时有值；首次授权为空
    store_id: Mapped[str | None] = mapped_column(String(32))
    store_name: Mapped[str | None] = mapped_column(String(64))
    marketplace: Mapped[str | None] = mapped_column(String(8))
    # 由 STORE_OAUTH_REDIRECT_BASE 拼装，不接受请求参数传入（防开放重定向）
    redirect_uri: Mapped[str] = mapped_column(String(200))
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # pending / ok / denied / error / duplicate
    result: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    # 内部排障原文，不回给前端
    error_detail: Mapped[str | None] = mapped_column(String(300))


class StoreSyncRun(Base):
    """一次店铺数据同步的流水。

    存在意义不是"留个日志"，而是回答"现在能不能信这个数"：
    `rows_in` 与 `rows_updated` 不相等，说明平台返回的行里有被跳过的
    （字段缺失、唯一键冲突），那时页面该显示"部分同步"而不是"同步成功"。
    """

    __tablename__ = "store_sync_run"
    __table_args__ = (
        UniqueConstraint("run_no", name="uk_store_sync_no"),
        Index("ix_sync_store_time", "store_id", "started_at"),
        Index("ix_sync_status", "status"),
    )

    id: Mapped[str] = _id()
    run_no: Mapped[str] = mapped_column(String(24))
    store_id: Mapped[str] = mapped_column(String(32), ForeignKey("store.id"))
    # profile / listing / orders / finance / all
    kind: Mapped[str] = mapped_column(String(16), default="all")
    # after_auth 授权后自动 / manual 手动
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    # running / ok / partial / failed
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rows_in: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rows_updated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 每个子步骤的结论：[{kind, status, rows_in, rows_updated, skipped, error}]
    # 只留 totals 的话，"资料成功了、订单被跳过"会显示成"部分成功 30/60"，
    # 而看不出是哪一段没成——那正是运营下一步要决定"重试还是去改凭证"的依据。
    # 可空：迁移补出来的列在新建库上必须也能被旧代码整行写入（旧代码的 INSERT
    # 不带这一列）。这条是回滚演练的硬判据，见 tests/test_migrate_rollback.py。
    steps: Mapped[Any | None] = mapped_column(JSONType, default=list, nullable=True)
    error: Mapped[str | None] = mapped_column(String(500))
    request_id: Mapped[str | None] = mapped_column(String(64))


class PlatformCredential(Base):
    """平台应用凭证：Amazon LWA 的 client_id/secret、TikTok 的 app_key/secret。

    **为什么是平台级而不是店铺级**：一个开发者应用下可以授权多个卖家账号，
    各店只是 `refresh_token` 不同。做成店铺级，二十家店要维护二十份相同的 secret，
    改一次漏改十九次——而漏改的表现是"某几家店同步 401"，排查时没人会先怀疑密钥。

    **母钥不在这张表里**：`STORE_TOKEN_KEY` 是解 `secret_enc` 的钥匙。放在同一张表，
    等于把锁和钥匙放进同一个盒子，库被拖走时两样一起丢。

    `extra` 存平台相关附件（Amazon 的 AWS IAM、TikTok 的 shop_cipher）。做成 JSON
    而不是逐列建，是因为这些字段随平台版本变，每加一个就改一次表结构，不值。
    """

    __tablename__ = "platform_credential"
    __table_args__ = (
        UniqueConstraint("platform", "mode", name="uk_platform_credential"),
        # 与 store.ck_store_auth_time 同一写法：只防自相矛盾的行，不管枚举取值
        CheckConstraint(
            "verify_status <> 'ok' OR verified_at IS NOT NULL", name="ck_platform_cred_verified_at"
        ),
    )

    id: Mapped[str] = _id()
    platform: Mapped[str] = mapped_column(String(16))
    # sandbox / live，与 ADAPTER_MODE 同义。**分开存**是为了让"沙箱配好了、正式还没配"
    # 这件事可表达；合成一行的话，切到 live 时会静默拿沙箱凭证去打真实平台。
    mode: Mapped[str] = mapped_column(String(8), default="sandbox", server_default="sandbox")
    # 明文。它会出现在授权跳转 URL 里，藏不住也没必要藏；真正的秘密是 secret_enc
    client_id: Mapped[str] = mapped_column(String(200))
    secret_enc: Mapped[str] = mapped_column(Text)
    extra: Mapped[Any | None] = mapped_column(JSONType)
    # none 未验证 / ok / failed。保存即打回 none：这样"用没验证过的密钥换令牌"
    # 在流程上就不可能发生，不需要在授权接口里再写一条判断。
    verify_status: Mapped[str] = mapped_column(String(16), default="none", server_default="none")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 平台原文，已按已知 secret 脱敏并截断 300。排障靠它，页面只显示前 120 字
    verify_error: Mapped[str | None] = mapped_column(String(300))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# 知识库域（kb_ 前缀，7 张表）
#
# 设计依据：知识库模块/00_多租户隔离RAG可行方案.md §4。
#
# 租户列的取值口径：所有 kb_* 表的 `tenant_id` 存的是 `kb_tenant.code`
# （"default" / "TN-0001" 这种可读编码），不是 kb_tenant.id（ULID）。
# 理由有二：① 检索谓词、PG RLS 的 `current_setting('app.tenant_id')`、
# kb_query_log 里的审计值，人眼读的时候是编码才有意义；② 方案 §7 的四道
# 闸门都拿这个值做逐条比对，ULID 与编码混用等于给自己埋一个"比对永远
# 不等"的 500。单租户模式（RAG_MULTI_TENANT=0）下所有行都是 "default"。
#
# **全部不加外键**——方案 §4 的原话是"跨租户语义会把外键约束变成权限
# 问题"：跨租户访问要返回 404（防存在性探测），而 FK 违反是 500，两条
# 路径对不上；约束由应用层（TenantScope 强制谓词）与测试（交叉矩阵）承担。
#
# embedding 存 LargeBinary（SQLite BLOB / PG BYTEA，float32 little-endian），
# P0 在应用层做精确余弦检索，PG 的 pgvector + HNSW 属于 P2（换库时只动
# 这一列与 index.py，接口不变）。维度绑定模型：换维度必须全量重建。
# ---------------------------------------------------------------------------

KB_TENANT_DEFAULT = "default"


class KbTenant(Base):
    """知识库租户：知识库的所有者，一个独立签约的外部组织。

    与业务权限（ShopScope）完全正交：租户回答"这是谁的知识、谁能查"，
    ShopScope 回答"能看哪些仓库/店铺"。一个用户属于且仅属于一个租户，
    归属关系在 kb_tenant_user，平台管理员跨租户由路由层显式判定。
    """

    __tablename__ = "kb_tenant"
    __table_args__ = (
        CheckConstraint(
            "isolation IN ('logical','dedicated') AND status IN ('active','disabled')",
            name="ck_kb_tenant_enum",
        ),
    )

    id: Mapped[str] = _id()
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    isolation: Mapped[str] = mapped_column(String(16), default="logical", server_default="logical")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbTenantUser(Base):
    """人与租户的归属。一个用户只属于一个租户：加唯一键而不是复合主键，
    是为了将来允许"换租户"——删旧行建新行，历史 kb_query_log 还能对上人。"""

    __tablename__ = "kb_tenant_user"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", name="uk_kb_tenant_user"),)

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32), index=True)
    user_id: Mapped[str] = mapped_column(String(64))
    # owner 管成员与配置 / editor 管文档 / viewer 只读
    role: Mapped[str] = mapped_column(String(16), default="viewer", server_default="viewer")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbDocument(Base):
    """知识库文档。原文落附件存储（storage_path），库里只存元数据与哈希。

    幂等去重靠 (tenant_id, content_hash) 唯一键：同租户传同一份内容直接
    返回已有文档，不重复计费。软删（deleted_at）之后**行还在**——重传
    同一份内容时服务层会原位恢复并重跑管线，而不是撞唯一键报 409。
    """

    __tablename__ = "kb_document"
    __table_args__ = (
        UniqueConstraint("tenant_id", "content_hash", name="uk_kb_document_hash"),
        Index("ix_kb_doc_tenant_status", "tenant_id", "status"),
        Index("ix_kb_doc_tenant_created", "tenant_id", "created_at"),
        CheckConstraint(
            "status IN ('pending','parsing','chunking','embedding','ready','failed','superseded')",
            name="ck_kb_doc_status",
        ),
    )

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(256))
    # upload 文件上传 / text 直接粘贴 / url 外部地址（P0 只登记不抓取）
    source: Mapped[str] = mapped_column(String(16), default="upload", server_default="upload")
    # 文档的店铺归属标注（可选）。P0 只记录不参与过滤——知识库不校验
    # "引用的店铺是否还在查询人 ShopScope 内"是已知泄漏面（方案 §12 限制 3）。
    store_key: Mapped[str | None] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 失败原因（parse_unsupported / embed_failed / ...）。ready 之前不参与检索：
    # 宁可查不到，也不能返回半篇文档的片段。
    error_code: Mapped[str | None] = mapped_column(String(64))
    storage_path: Mapped[str | None] = mapped_column(String(256))
    byte_size: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    ext: Mapped[str | None] = mapped_column(String(16))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbChunk(Base):
    """切块与向量。一条 chunk 必有一个向量，拆表只会让每次检索多一次 join。

    (document_id, seq) 唯一保证重建时整文档删干净再写，不会出现新旧版本
    混排；(tenant_id, document_id) 索引是检索谓词的落点。
    """

    __tablename__ = "kb_chunk"
    __table_args__ = (
        UniqueConstraint("document_id", "seq", name="uk_kb_chunk_seq"),
        Index("ix_kb_chunk_tenant_doc", "tenant_id", "document_id"),
    )

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32))
    document_id: Mapped[str] = mapped_column(String(32))
    seq: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    # 标题路径（"第一章 / 退货时限 / 超期处理"）。引用可点回原文位置靠它，
    # 也是"按标题切块"相对"按长度切块"的全部收益所在。
    heading_path: Mapped[str | None] = mapped_column(String(512))
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # float32 little-endian 的向量字节。PG 上是 BYTEA；换 pgvector 时此列
    # 改类型 + 全量重建（维度变更是硬限制，写进方案 §12 限制 6）。
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    embedding_model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbIngestJob(Base):
    """入库任务。P0 在请求内联执行（无独立 worker 队列），这张表的任务
    记录的是"已经跑完的一段历史"，价值在失败可重试与状态可展示；
    "同文档只允许一个 running"由服务层在创建时检查，不做数据库约束。"""

    __tablename__ = "kb_ingest_job"
    __table_args__ = (
        Index("ix_kb_job_tenant_stage", "tenant_id", "stage"),
        CheckConstraint(
            "stage IN ('pending','parsing','chunking','embedding','ready','failed','superseded')",
            name="ck_kb_job_stage",
        ),
    )

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32))
    document_id: Mapped[str] = mapped_column(String(32))
    stage: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbQueryLog(Base):
    """检索审计。blocked 计数在生产上应恒为 0——出现非零说明 G3 拦过
    跨租户数据，这是要告警的事，不是要忽略的统计噪声。"""

    __tablename__ = "kb_query_log"
    __table_args__ = (Index("ix_kb_query_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(Text)
    hits: Mapped[Any | None] = mapped_column(JSONType)
    top_score: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    answer_model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KbAcl(Base):
    """文档级授权（预留）。本期只建表不启用——P3 要做文档级 ACL 时不必迁移
    表结构；本期授权粒度是"租户 + 权限点"，够用且可解释。"""

    __tablename__ = "kb_acl"
    __table_args__ = (
        UniqueConstraint("tenant_id", "document_id", "subject_type", "subject_id", name="uk_kb_acl"),
    )

    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(32), index=True)
    document_id: Mapped[str] = mapped_column(String(32))
    subject_type: Mapped[str] = mapped_column(String(16))  # user / role / dept
    subject_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PrivacyRequest(Base):
    """个人信息权利请求：导出与删除的受理、审批、执行全在这张表上。

    为什么不能用邮件/工单代替：30 天时限要从**受理时间**算起，而"哪天算受理"
    在邮件里是扯不清的；另外撤销、阻挡（法定保留期未到）也要有状态可查。
    这张表只追加状态流转，不删除历史行——它自己就是删除动作的一部分证据。

    `username_hash` 而不是明文：请求在主体被匿名化后仍需能关联回去，而明文用户名
    会随删除一起消失。hash 用 STORE_TOKEN_KEY 作 pepper（见 core/privacy/identity.py），
    普通 sha256 对用户名这种低熵值等于没做保护。
    """

    __tablename__ = "privacy_request"
    __table_args__ = (
        UniqueConstraint("request_no", name="uk_privacy_request_no"),
        Index("ix_privacy_request_subject", "subject_id", "created_at"),
        CheckConstraint(
            "status IN ('received','approved','completed','blocked_retention','rejected','expired')",
            name="ck_privacy_request_status",
        ),
    )

    id: Mapped[str] = _id()
    request_no: Mapped[str] = mapped_column(String(32))
    # 主体以 user_id 为准：username 会被匿名化，不能当长期键。
    subject_id: Mapped[str] = mapped_column(String(32))
    username_hash: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))  # export / erase
    status: Mapped[str] = mapped_column(String(24), default="received", server_default="received")
    legal_basis: Mapped[str] = mapped_column(String(64), default="")
    # 处理说明：保留义务与删除冲突时，法务口径写在这里，不让研发临场判断。
    reason: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[Any | None] = mapped_column(JSONType, default=dict)
    handler: Mapped[str] = mapped_column(String(64), default="")
    approver: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 命中保留义务时记录"最早可删日"，到期前一律 blocked_retention。
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ErasedIdentity(Base):
    """已注销用户名台账：防止注销后的用户名被另一个人注册冒用。

    匿名化会把 `app_user.username` 腾出来；`create_user()` 只查那张表的话，
    原用户名立刻可以重新注册，而历史流水里的同名操作看上去就成了新人的行为。
    这里只存带 pepper 的 hash，不存明文——台账本身不该成为新的个人信息副本。
    """

    __tablename__ = "erased_identity"
    __table_args__ = (
        UniqueConstraint("username_hash", name="uk_erased_identity_hash"),
        Index("ix_erased_identity_erased_at", "erased_at"),
    )

    id: Mapped[str] = _id()
    username_hash: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(32))
    request_no: Mapped[str] = mapped_column(String(32))
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ── 竞品分析域（2026-11）──────────────────────────────────────────────
# 四张表，对应 `竞品分析模块/02_任务卡.md` 的 CA-01。
#
# 分工：`listing` / `sales_daily` 描述"自家"，`comp_*` 描述"别家"。两组之间**没有**
# 共享唯一键，只能通过 `comp_target.own_sku` 建立**人工确认**的对应关系——竞品匹配
# 有变体、跟卖、同款多 ASIN 三类歧义，自动绑定错一次，后面所有结论都是错的。
#
# 为什么不给 `own_sku` 设外键到 `listing.sku`：`listing` 的唯一键是
# `(sku, store_name)`，一个 SKU 可能多店在售，外键会把"一个竞品对一排 SKU"
# 写死成一对一，而这里要表达的是"我拿哪个 SKU 去比"。


class CompetitorTarget(Base):
    """竞品主体：一个 ASIN（或自定编码）在一个站点。

    `match_status` 三态而不是布尔：`rejected` 与 `pending` 都"没绑定"，但前者是
    "人看过、判定不是对手"，后者是"还没人看"。混成一个 `matched=false` 之后，
    待办列表会永远挂着一批已被否决的竞品，运营就不再看了。
    """

    __tablename__ = "comp_target"
    __table_args__ = (
        UniqueConstraint("target_code", "marketplace", name="uk_comp_target_code"),
        Index("ix_comp_target_match", "match_status"),
        Index("ix_comp_target_own_sku", "own_sku"),
        CheckConstraint(
            "match_status IN ('pending','confirmed','rejected')",
            name="ck_comp_target_match_status",
        ),
    )

    id: Mapped[str] = _id()
    target_code: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    store_name: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(512), default="")
    # 自家对标 SKU。空表示还没确认；有值也不代表 confirmed（可能先填后否）。
    own_sku: Mapped[str | None] = mapped_column(String(64))
    match_status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    # 否决与改绑的理由。竞品名单会换人维护，半年后要能回答"当初为什么换掉它"。
    match_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CompetitorSnapshot(Base):
    """竞品观测快照：一次录入 = 一天一只竞品的一行。

    **只增不改**。它记录的是"某天市场长这样"，不是"当前真相"——后者是主数据的语义。
    所以这里没有 upsert：同日重复录入必须被拒绝，修正只能先 `superseded_at` 作废
    再重导。改一条历史快照，等于让已经发出去的报告指向一个不存在的过去。

    `superseded_at` 而不是物理删除：报告引用了 `snapshot:<id>`，删行会让旧报告
    的证据链断掉，而"这条数据后来被作废了"本身就是应该保留的信息。
    """

    __tablename__ = "comp_snapshot"
    __table_args__ = (
        # 唯一性只作用于**未作废**的行：作废一条快照后，同一天要能重新录入，
        # 而普通 UniqueConstraint 会让那条作废行永久占住 (target_id, capture_date)，
        # "先作废再重导"就变成一句空话。部分唯一索引在 SQLite 与 PG 都支持，
        # 两个方言的 WHERE 必须同时给，否则换库时约束会静默消失。
        Index(
            "uk_comp_snapshot_active",
            "target_id",
            "capture_date",
            unique=True,
            sqlite_where=text("superseded_at IS NULL"),
            postgresql_where=text("superseded_at IS NULL"),
        ),
        Index("ix_comp_snapshot_target_date", "target_id", "capture_date"),
    )

    id: Mapped[str] = _id()
    target_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_target.id"))
    capture_date: Mapped[date] = mapped_column(Date)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    review_count: Mapped[int | None] = mapped_column(Integer)
    rating: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    # 只在趋势里展示，不参与任何计算：BSR→销量的幂律模型误差 ±30–50%，
    # 一旦有人拿它算份额，报告就变成不可辩护的数字游戏。
    bsr: Mapped[int | None] = mapped_column(Integer)
    image_count: Mapped[int | None] = mapped_column(Integer)
    has_video: Mapped[bool | None] = mapped_column(Boolean)
    has_aplus: Mapped[bool | None] = mapped_column(Boolean)
    title_len: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(32), default="manual_csv")
    imported_by: Mapped[str] = mapped_column(String(64), default="")
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_reason: Mapped[str | None] = mapped_column(String(200))
    note: Mapped[str | None] = mapped_column(String(200))


class CompetitorDaily(Base):
    """日聚合：把一天的观测折成一行，供看板画趋势与做池排序。

    与 `comp_snapshot` 的关系是**派生**，与 `comp_metric` 同族：算法改了口径就整段
    重算，而不是追加。所以这里没有 append-only 的约束，也没有 `superseded_at`——
    重算的方式是 `delete + insert`（见 `core/competitors/daily.py`）。

    **没有观测的那天不写行。** 这是本表最重要的一条，比"字段怎么填"重要得多：
    若拿 `sample_count=0` 的空行去补日历，`price_p50` 就得可空，而每个读这张表的
    人都要判一次 NULL——迟早会有人 `AVG(price_p50)` 把缺口当成 0 摊进去，或者
    把缺口当成"价格为 0"。不写行之后 `price_p50` 可以是 NOT NULL，看板的横轴由
    前端按日期补空点，缺口在库里根本不存在，也就无法被误算。

    `sample_count` 保留是因为它要能回答"这天有几个采样点"：现在观测是日粒度的
    （`comp_snapshot` 一天至多一条有效行），所以它恒为 1；等日内小时级采样
    （方案里的 `comp_sample`）接进来，这个数才会大于 1，**而聚合逻辑与这张表都不用改**。

    `primary_snapshot_id` 指向当天最后一条观测，是这一行的证据：日终评论数、评分
    都是从它来的，报告与看板要能一指到底。用"最后一条"而不是"第一条"，是因为
    日终值描述的是"这天结束时长什么样"。
    """

    __tablename__ = "comp_daily"
    __table_args__ = (
        UniqueConstraint("target_id", "day", name="uk_comp_daily_target_day"),
        # 看板按"最近 N 天"横切所有竞品，这个方向的索引比按 target 查更常用。
        Index("ix_comp_daily_day", "day"),
    )

    id: Mapped[str] = _id()
    target_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_target.id"))
    day: Mapped[date] = mapped_column(Date)
    # 三个价格都 NOT NULL：有行就代表这天有报价。缺口不是"价格为空"，而是"没有这一天"。
    price_p50: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    price_min: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    price_max: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    # 与价格同步落库：跨站点的竞品画在一条横轴上时，USD 与 EUR 的两个点看起来
    # 只是"便宜了"，而实际上不可比。带上币种，前端至少要能拒绝混画。
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    sample_count: Mapped[int] = mapped_column(Integer, default=1)
    primary_snapshot_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_snapshot.id"))
    review_count_eod: Mapped[int | None] = mapped_column(Integer)
    # 与前一天（且必须是**紧邻**的前一天）的差额。跨缺口给 None 而不是"隔了三天涨的
    # 那三个数除以三"：缺口后的第一条观测无法回答"这期间每天涨多少"。
    review_delta: Mapped[int | None] = mapped_column(Integer)
    rating_eod: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    # 命中促销规则（方案 §7 的 YAML）。P1b-3 恒 False —— 规则引擎到 P2 才有，
    # 先留列是为了让"这天在促销"这件事在表里有个位置，而不是到时候再加一列。
    promo_flag: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CompetitorCollectJob(Base):
    """采集作业：多久抓一次、抓哪几只、抓多长的窗口。

    作业与目标刻意不建关联表。`target_codes` 留空表示"全部已确认的竞品"，
    这是默认形态——名单由 `comp_target.match_status` 决定，作业只描述"节奏"。
    把目标 id 复制进作业表看着更明确，代价是换掉一只竞品要改所有作业，
    而且"否决了却没从作业里删掉"这种不一致没人会发现。

    `collector` 留空表示"用配置里第一个启用的采集器"。之所以允许每作业指定，
    是因为官方 API 与第三方数据源的配额、覆盖站点不同，混在一个作业里跑不通。
    """

    __tablename__ = "comp_collect_job"
    __table_args__ = (
        UniqueConstraint("job_no", name="uk_comp_job_no"),
        Index("ix_comp_job_active", "active"),
    )

    id: Mapped[str] = _id()
    job_no: Mapped[str] = mapped_column(String(24))
    name: Mapped[str] = mapped_column(String(64), default="")
    # 空列表 = 全部 confirmed 竞品。存的是 target_code（自然键），不是 id：
    # 编码是人填的、能对上 ASIN，出问题时可以拿去和平台核对。
    target_codes: Mapped[Any | None] = mapped_column(JSONType, default=list, nullable=True)
    # 每次补多久的历史。默认 30 天覆盖一个自然的比价周期，也远低于数据源的
    # 单次历史上限（3650 天）——窗口给太大只会让第一次跑就撞超时。
    window_days: Mapped[int] = mapped_column(Integer, default=30)
    interval_hours: Mapped[int] = mapped_column(Integer, default=24)
    collector: Mapped[str] = mapped_column(String(32), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 与 run.status 同一个词表（running / ok / partial / failed + 空=从未跑过）。
    # 不另造一套"作业状态"：两套词表迟早要在页面上翻译一次，而翻译就会有歧义。
    last_status: Mapped[str] = mapped_column(String(16), default="")
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CompetitorCollectRun(Base):
    """一次采集作业的运行流水。

    存在意义与 `StoreSyncRun` 相同：回答"现在能不能信这批数"。
    所以它记的是三个不同的问题——`targets_failed`（几只没抓成）、
    `snapshots_new`（实际新增多少天）、`snapshots_existing`（抓回来但库里已有、
    被跳过的天数）。后两个数相等时说明这一轮什么都没补上，那是"白跑了一次"，
    与"抓失败"是两种不同的浪费，页面上必须分得开。
    """

    __tablename__ = "comp_collect_run"
    __table_args__ = (
        UniqueConstraint("run_no", name="uk_comp_run_no"),
        Index("ix_comp_run_job_time", "job_id", "started_at"),
        Index("ix_comp_run_status", "status"),
    )

    id: Mapped[str] = _id()
    run_no: Mapped[str] = mapped_column(String(24))
    job_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_collect_job.id"))
    # scheduled 定时 / manual 人点的。两者的失败含义不同：定时失败会一直失败到人发现，
    # 人点的失败当场就能看到原因。
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    targets_total: Mapped[int] = mapped_column(Integer, default=0)
    targets_ok: Mapped[int] = mapped_column(Integer, default=0)
    targets_partial: Mapped[int] = mapped_column(Integer, default=0)
    targets_up_to_date: Mapped[int] = mapped_column(Integer, default=0)
    # 名单里有、但这一轮没抓的（已被否决 / 尚未确认）。单独计数是为了让
    # "作业范围写错了"能被看见，而不是混进"失败"里让人以为是接口坏了。
    targets_skipped: Mapped[int] = mapped_column(Integer, default=0)
    targets_failed: Mapped[int] = mapped_column(Integer, default=0)
    # 采集器返回的观测条数（含库里已有的天）。它与 snapshots_new 的差额就是
    # "配额花了但没换来新数据"的部分，调窗口时看这个数。
    captures_in: Mapped[int] = mapped_column(Integer, default=0)
    snapshots_new: Mapped[int] = mapped_column(Integer, default=0)
    snapshots_existing: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(500))
    request_id: Mapped[str | None] = mapped_column(String(64))


class CompetitorCollectRunItem(Base):
    """一只竞品在一次运行里的结论。

    单独一张表而不是塞进 `run.steps` JSON：这些行列是"哪只没抓成、缺几天"，
    要能按 target 聚合（"这只连续三周都在失败"），JSON 里做不到。
    """

    __tablename__ = "comp_collect_run_item"
    __table_args__ = (
        # 一次运行里同一只竞品只能有一条结论。重试是"再开一轮 run"，不是往
        # 同一轮里追加——否则"这次跑了什么"就没有确定答案了。
        UniqueConstraint("run_id", "target_code", "marketplace", name="uk_comp_item_run_target"),
        Index("ix_comp_item_run", "run_id"),
        Index("ix_comp_item_target", "target_code"),
    )

    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_collect_run.id"))
    target_code: Mapped[str] = mapped_column(String(64))
    marketplace: Mapped[str] = mapped_column(String(8), default="US")
    # ok / partial / up_to_date / failed
    # up_to_date 与 ok 分开：前者一天都没缺、一个请求都没发，后者发了请求并写进了新行。
    # 合成一个"成功"会让面板上的成功率永远好看，而看不出"其实一直在原地跑"。
    status: Mapped[str] = mapped_column(String(16), default="ok")
    window_start: Mapped[date | None] = mapped_column(Date)
    window_end: Mapped[date | None] = mapped_column(Date)
    missing_days: Mapped[int] = mapped_column(Integer, default=0)
    captures_in: Mapped[int] = mapped_column(Integer, default=0)
    snapshots_new: Mapped[int] = mapped_column(Integer, default=0)
    snapshots_existing: Mapped[int] = mapped_column(Integer, default=0)
    # 一句人话，进面板。完整异常在 error（截 300 字）。
    detail: Mapped[str | None] = mapped_column(String(300))
    error: Mapped[str | None] = mapped_column(String(300))


class CompetitorMetric(Base):
    """派生指标：算法输出，**可重算**。

    与快照的 append-only 相反：算法改了口径，就应该原地重算同一周期的行。
    历史输入（快照）不能变，历史输出（指标）必须能跟着算法更新——否则修好一个
    公式，旧报告仍带着错数，而没人知道哪些是旧算法算的。
    """

    __tablename__ = "comp_metric"
    __table_args__ = (
        UniqueConstraint(
            "target_id", "metric_key", "period_start", "period_end", name="uk_comp_metric_period"
        ),
        Index("ix_comp_metric_target_period", "target_id", "period_start", "period_end"),
    )

    id: Mapped[str] = _id()
    target_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_target.id"))
    metric_key: Mapped[str] = mapped_column(String(32))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    value_json: Mapped[Any] = mapped_column(JSONType, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    # insufficient 时写原因（样本不足 / 字段缺失 / 评论数下降），前端要显示它，
    # 而不是显示 0——0 是"真实值为零"，和"算不出来"是两件事。
    reason: Mapped[str | None] = mapped_column(String(200))
    evidence_ids: Mapped[Any] = mapped_column(JSONType, default=list)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CompetitorReport(Base):
    """对标报告版本：只增不改，允许同周期多次生成。

    每次生成都是一次"当时算法 + 当时数据"的快照。覆盖旧报告会让"上周给采购看的
    结论"变成另一份内容，而对方手里的 PDF 不会跟着变。
    """

    __tablename__ = "comp_report"
    __table_args__ = (Index("ix_comp_report_target_period", "target_id", "period_start", "period_end"),)

    id: Mapped[str] = _id()
    target_id: Mapped[str] = mapped_column(String(32), ForeignKey("comp_target.id"))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    payload_json: Mapped[Any] = mapped_column(JSONType, default=dict)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    agent_run_id: Mapped[str | None] = mapped_column(String(32))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
