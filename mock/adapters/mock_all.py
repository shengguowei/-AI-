"""Mock 适配器：结构与真实实现同构，只有 source_system 带 :mock 后缀。

外部系统的旁路数据（扫码日志、同步回执、运单）不落业务库，从数据集 JSON 按虚拟时钟窗口取，
这样它们既不会污染库存不变量，也能被故障注入改变。
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from core.adapters.base import AdapterHealth, DataSource, register_adapter
from core.db.models import Batch, InboundOrder, InboundOrderLine, MockDataset, Supplier, SupplierLeadtime
from core.domain import snapshot as snapshot_service
from mock.world.loader import DATASET_DIR


class MockAdapter:
    name = "mock"
    mode = "mock"

    def health(self) -> AdapterHealth:
        return AdapterHealth(name=self.name, mode="mock", ok=True, detail="仿真数据源")

    def _source(self, ctx, data: Any, system: str, quality: str = "ok") -> DataSource:
        return DataSource(
            data=data,
            snapshot_version=snapshot_service.current_version(ctx.session),
            source_system=f"{system}:mock",
            as_of=ctx.clock.now(),
            quality_flag=quality,  # type: ignore[arg-type]
        )

    def _dataset(self, ctx) -> dict:
        row = ctx.session.execute(
            select(MockDataset).order_by(MockDataset.created_at.desc(), MockDataset.id.desc()).limit(1)
        ).scalar_one_or_none()
        path = Path(row.path) if row else DATASET_DIR / "sku_a_v1.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))


class MockWms(MockAdapter):
    name = "wms"

    def get_stock(self, ctx, sku: str, warehouse_code: str) -> DataSource:
        summary = snapshot_service.position_summary(ctx.session, sku, warehouse_code)
        return self._source(ctx, summary, "wms", "ok" if summary["batch_count"] else "missing")

    def get_batches(self, ctx, sku: str, warehouse_code: str) -> DataSource:
        rows = ctx.session.execute(
            select(Batch).where(Batch.sku == sku, Batch.warehouse_code == warehouse_code).order_by(Batch.first_received_at, Batch.id)
        ).scalars().all()
        data = [
            {
                "batch_id": row.id,
                "batch_no": row.batch_no,
                "qty_remaining": row.qty_remaining,
                "bin_code": row.bin_code,
                "first_received_at": row.first_received_at.isoformat(),
                "quality_status": row.quality_status,
            }
            for row in rows
        ]
        return self._source(ctx, data, "wms", "ok" if data else "missing")

    def get_bins(self, ctx) -> DataSource:
        rows = ctx.session.execute(select(Batch.bin_code).distinct()).scalars().all()
        return self._source(ctx, [code for code in rows if code], "wms")

    def get_count_result(self, ctx, task_id: str) -> DataSource:
        from core.db.models import EventInbox

        row = ctx.session.execute(
            select(EventInbox)
            .where(EventInbox.type == "count.completed")
            .order_by(EventInbox.occurred_at.desc(), EventInbox.id.desc())
        ).scalars().first()
        if row is None:
            return self._source(ctx, None, "wms", "missing")
        return self._source(
            ctx,
            {
                "task_id": task_id,
                "event_id": row.event_id,
                "batch_id": row.batch_id,
                "actual_qty": row.qty,
                "book_qty": (row.payload or {}).get("book_qty"),
            },
            "wms",
        )

    def get_operation_logs(self, ctx, sku: str, batch_id: str | None = None, window_days: int = 7) -> DataSource:
        dataset = self._dataset(ctx)
        logs = [item for item in dataset.get("operation_logs", []) if int(item.get("days_ago", 0)) <= window_days]
        batch_no = None
        if batch_id:
            batch = ctx.session.get(Batch, batch_id)
            batch_no = batch.batch_no if batch else None
        if batch_no:
            logs = [item for item in logs if item.get("batch_no") == batch_no]
        for item in logs:
            item["occurred_at"] = (ctx.clock.now() - timedelta(days=int(item.get("days_ago", 0)))).isoformat()
        return self._source(ctx, logs, "wms", "ok" if logs else "partial")


class MockOms(MockAdapter):
    name = "oms"

    def get_reservations(self, ctx, sku: str) -> DataSource:
        from core.db.models import BatchSegment

        rows = ctx.session.execute(
            select(BatchSegment).where(BatchSegment.sku == sku, BatchSegment.sellable_status == "reserved")
        ).scalars().all()
        data = [{"batch_id": row.batch_id, "qty": row.qty, "ref": row.ref} for row in rows]
        return self._source(ctx, data, "oms", "ok" if data else "partial")

    def get_order_lines(self, ctx, sku: str, window_days: int = 7) -> DataSource:
        from core.db.models import InventoryLedger

        since = ctx.clock.now() - timedelta(days=window_days)
        rows = ctx.session.execute(
            select(InventoryLedger).where(
                InventoryLedger.sku == sku,
                InventoryLedger.event_type == "issue",
                InventoryLedger.occurred_at >= since,
            )
        ).scalars().all()
        return self._source(
            ctx,
            [{"ref_no": row.ref_no, "qty": abs(row.qty_delta), "occurred_at": row.occurred_at.isoformat()} for row in rows],
            "oms",
        )

    def get_fulfillment_status(self, ctx, order_no: str) -> DataSource:
        return self._source(ctx, {"order_no": order_no, "status": "shipped"}, "oms")

    def get_sync_logs(self, ctx, sku: str, window_days: int = 7) -> DataSource:
        dataset = self._dataset(ctx)
        logs = [item for item in dataset.get("sync_logs", []) if int(item.get("days_ago", 0)) <= window_days]
        for item in logs:
            item["occurred_at"] = (ctx.clock.now() - timedelta(days=int(item.get("days_ago", 0)))).isoformat()
        return self._source(ctx, logs, "oms", "ok" if logs else "partial")


class MockErp(MockAdapter):
    name = "erp"

    def get_product(self, ctx, sku: str) -> DataSource:
        from core.db.models import ProductMapping

        row = ctx.session.execute(select(ProductMapping).where(ProductMapping.sku == sku).limit(1)).scalar_one_or_none()
        if row is None:
            return self._source(ctx, None, "erp", "missing")
        return self._source(
            ctx,
            {
                "sku": row.sku,
                "asin": row.asin,
                "marketplace": row.marketplace,
                "warehouse_code": row.warehouse_code,
                "box_qty": row.box_qty,
                "status": row.status,
            },
            "erp",
        )

    def get_cost(self, ctx, sku: str) -> DataSource:
        row = ctx.session.execute(
            select(Batch).where(Batch.sku == sku).order_by(Batch.first_received_at.desc(), Batch.id.desc())
        ).scalars().first()
        return self._source(ctx, {"sku": sku, "unit_cost": float(row.unit_cost) if row else 0}, "erp", "ok" if row else "missing")

    def get_purchase_orders(self, ctx, sku: str) -> DataSource:
        rows = ctx.session.execute(
            select(InboundOrderLine, InboundOrder)
            .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
            .where(InboundOrderLine.sku == sku)
        ).all()
        return self._source(
            ctx,
            [
                {
                    "po_no": order.po_no,
                    "qty_open": line.qty_open,
                    "expected_sellable_date": line.expected_sellable_date.isoformat() if line.expected_sellable_date else None,
                }
                for line, order in rows
            ],
            "erp",
        )

    def get_approval_threshold(self, ctx, role: str) -> DataSource:
        thresholds = {"operator": 0, "approver": 5000, "admin": 100000}
        return self._source(ctx, {"role": role, "amount_threshold": thresholds.get(role, 0)}, "erp")


class MockTms(MockAdapter):
    name = "tms"

    def get_shipments(self, ctx, po_no: str) -> DataSource:
        row = ctx.session.execute(select(InboundOrder).where(InboundOrder.po_no == po_no)).scalar_one_or_none()
        if row is None:
            return self._source(ctx, None, "tms", "missing")
        return self._source(ctx, {"po_no": po_no, "status": row.status}, "tms")

    def get_eta(self, ctx, shipment_no: str) -> DataSource:
        row = ctx.session.execute(
            select(InboundOrderLine).order_by(InboundOrderLine.expected_sellable_date.desc(), InboundOrderLine.id.desc())
        ).scalars().first()
        return self._source(
            ctx,
            {"shipment_no": shipment_no, "eta": row.expected_sellable_date.isoformat() if row and row.expected_sellable_date else None},
            "tms",
        )

    def get_exceptions(self, ctx, window_days: int = 7) -> DataSource:
        return self._source(ctx, [], "tms", "ok")


class MockScm(MockAdapter):
    name = "scm"

    def get_leadtime(self, ctx, supplier_code: str, sku: str | None = None) -> DataSource:
        supplier = ctx.session.execute(select(Supplier).where(Supplier.code == supplier_code)).scalar_one_or_none()
        if supplier is None:
            return self._source(ctx, None, "scm", "missing")
        leadtime = ctx.session.execute(
            select(SupplierLeadtime).where(SupplierLeadtime.supplier_id == supplier.id)
        ).scalars().first()
        return self._source(
            ctx,
            {
                "mean_days": float(leadtime.mean_days) if leadtime else None,
                "p90_days": float(leadtime.p90_days or 0) if leadtime else None,
                "on_time_rate": float(supplier.on_time_rate or 0),
                "moq": supplier.moq,
            },
            "scm",
        )

    def get_capacity(self, ctx, supplier_code: str) -> DataSource:
        return self._source(ctx, {"supplier_code": supplier_code, "monthly_capacity": 20000}, "scm")


class MockBi(MockAdapter):
    name = "bi"

    def get_metric(self, ctx, name: str, dims: dict | None = None, window_days: int = 7) -> DataSource:
        from core.tools import query as query_tools

        dims = dims or {}
        if name == "sales_velocity" and dims.get("sku"):
            data, _ = query_tools.get_sales_velocity(ctx, dims["sku"], dims.get("warehouse_code"), [window_days])
            return self._source(ctx, data, "bi")
        return self._source(ctx, {"metric": name, "value": None}, "bi", "partial")


def register_mock_adapters() -> None:
    """注册六个虚拟接口。

    统一经 `core.integrations.wrap` 包一层：延迟、故障注入、调用计数都在那一层，
    业务实现里不出现任何 `time.sleep` / `random` ——否则将来换成真实实现时，
    这些"仿真噪声"会被原样复制进生产代码，而它们本来只属于测试与演示。
    """
    from core.config import get_settings
    from core.integrations import wrap

    latency = get_settings().mock_latency_ms
    for name, adapter in (
        ("wms", MockWms()),
        ("oms", MockOms()),
        ("erp", MockErp()),
        ("tms", MockTms()),
        ("scm", MockScm()),
        ("bi", MockBi()),
    ):
        register_adapter(name, wrap(name, adapter, latency_ms=latency))
