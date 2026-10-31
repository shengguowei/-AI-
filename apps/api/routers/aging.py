"""库龄（A3）：矩阵、交叉分组、批次明细、处置净回收比较。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.gate.rules import assert_unsellable_not_in_promotion
from core.tools import calc as calc_tools
from core.tools import query as query_tools
from core.tools.spec import ToolContext

router = APIRouter(
    prefix="/aging", tags=["aging"], dependencies=[Depends(require_any("aging:read"))]
)

RATE_ANNUAL = 0.28


class DispositionRequest(BaseModel):
    batch_ids: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=lambda: ["keep", "transfer", "discount", "bundle", "remove", "refurbish"])
    warehouse_code: str | None = None


@router.get("/matrix")
def matrix(ctx: Ctx, warehouse_code: str | None = None, threshold: int = 90, sku: str | None = None) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    batches = query_tools.get_batch_aging(tool_ctx, sku=sku, warehouse_code=warehouse_code, threshold_days=threshold)[0]
    result = calc_tools.tool_aging_buckets(
        tool_ctx, batches=batches, threshold_days=threshold, as_of=ctx.clock.today().isoformat()
    )[0]
    holding = calc_tools.tool_holding_cost(tool_ctx, amount=float(result["total_amount"]), rate_annual=RATE_ANNUAL, days=30)[0]
    return respond(
        ctx,
        {
            "as_of": ctx.clock.today().isoformat(),
            "threshold_days": threshold,
            "totals": {
                "on_hand_qty": result["total_qty"],
                "available_qty": result["total_available"],
                "reserved_qty": sum(int(item["reserved_qty"]) for item in batches),
                "unsellable_qty": result["total_unsellable"],
                "amount": {"amount": result["total_amount"], "currency": "USD"},
                "holding_cost_30d": {"amount": f"{holding['value']:.4f}", "currency": "USD"},
            },
            "buckets": [
                {
                    "key": bucket["key"],
                    "qty": bucket["qty"],
                    "available_qty": bucket["available_qty"],
                    "unsellable_qty": bucket["unsellable_qty"],
                    "amount": bucket["amount"],
                }
                for bucket in result["buckets"]
            ],
            "notes": [
                "库龄按批次首次入库日计算，非序列号级",
                "平台库龄与全链路库龄分列，见 /aging/batches",
                "不可售数量单独列出，不参与促销候选",
            ],
            "batch_ids": [item["batch_id"] for item in batches],
        },
    )


@router.get("/groups")
def groups(
    ctx: Ctx,
    warehouse_code: str | None = None,
    threshold: int = 90,
    sku: str | None = None,
) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    batches = query_tools.get_batch_aging(tool_ctx, sku=sku, warehouse_code=warehouse_code, threshold_days=threshold)[0]
    demand = query_tools.get_demand_signal(tool_ctx, sku or batches[0]["sku"], warehouse_code)[0] if batches else {}
    demand_level = "low" if float(demand.get("daily_qty") or 0) < 30 else ("high" if float(demand.get("daily_qty") or 0) > 100 else "mid")
    grouped: dict[str, dict[str, Any]] = {}
    for item in batches:
        age_bucket = "90+" if item["age_days"] > threshold else ("61-90" if item["age_days"] > 60 else ("31-60" if item["age_days"] > 30 else "0-30"))
        sellable = "mixed" if item["unsellable_qty"] and item["available_qty"] else ("unsellable" if item["unsellable_qty"] else "available")
        key = f"{age_bucket}|{sellable}|{demand_level}"
        entry = grouped.setdefault(
            key,
            {
                "group_key": key,
                "age_bucket": age_bucket,
                "sellable_status": sellable,
                "demand_level": demand_level,
                "batch_ids": [],
                "qty": 0,
                "unsellable_qty": 0,
                "amount": Decimal("0"),
                "action_allowed": ["keep", "transfer", "remove"] if sellable == "unsellable" else ["keep", "transfer", "discount", "bundle", "remove"],
            },
        )
        entry["batch_ids"].append(item["batch_id"])
        entry["qty"] += int(item["qty"])
        entry["unsellable_qty"] += int(item["unsellable_qty"])
        entry["amount"] += Decimal(str(item["amount"]))
    return respond(
        ctx,
        [
            {**value, "amount": f"{value['amount']:.4f}", "count": len(value["batch_ids"])}
            for value in sorted(grouped.values(), key=lambda item: item["group_key"])
        ],
    )


@router.get("/batches")
def batches(ctx: Ctx, warehouse_code: str | None = None, threshold: int = 90, sku: str | None = None) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    rows, source = query_tools.get_batch_aging(tool_ctx, sku=sku, warehouse_code=warehouse_code, threshold_days=threshold)
    return respond(
        ctx,
        [
            {
                **row,
                "age_days_chain": row["age_days"],
                "quality_flag": source.quality_flag,
            }
            for row in rows
        ],
    )


@router.post("/disposition/simulate")
def disposition_simulate(ctx: Ctx, payload: DispositionRequest) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    batches = query_tools.get_batch_aging(tool_ctx, warehouse_code=payload.warehouse_code)[0]
    wanted = set(payload.batch_ids)
    selected = [
        item for item in batches if not wanted or item["batch_id"] in wanted or item.get("batch_no") in wanted
    ]
    if not selected:
        selected = [item for item in batches if item["over_threshold"]]
    batch_ids = [item["batch_id"] for item in selected]

    promotion = {"discount", "bundle"} & set(payload.options)
    if promotion:
        assert_unsellable_not_in_promotion(ctx.session, batch_ids)

    available = sum(int(item["available_qty"]) for item in selected)
    unsellable = sum(int(item["unsellable_qty"]) for item in selected)
    price = (sum(Decimal(str(item["amount"])) for item in selected) / max(sum(int(item["qty"]) for item in selected), 1)).quantize(Decimal("0.01"))
    ratios = {"transfer": Decimal("0.95"), "discount": Decimal("0.80"), "bundle": Decimal("0.85"), "refurbish": Decimal("0.55"), "remove": Decimal("0.15"), "keep": Decimal("0")}
    costs = {"transfer": Decimal("1.50"), "discount": Decimal("1.00"), "bundle": Decimal("1.20"), "refurbish": Decimal("4.00"), "remove": Decimal("5.17"), "keep": Decimal("0")}
    days = {"transfer": 14, "discount": 7, "bundle": 10, "refurbish": 21, "remove": 21, "keep": 0}
    labels = {"transfer": "调拨至 WH-B", "discount": "站内 8 折促销", "bundle": "捆绑销售", "refurbish": "返修", "remove": "移除至海外仓", "keep": "维持现状"}

    options = []
    for code in payload.options:
        qty = unsellable if code in ("refurbish",) else available
        if qty <= 0:
            continue
        revenue = (price * ratios[code] * qty).quantize(Decimal("0.01"))
        cost = (costs[code] * qty).quantize(Decimal("0.01"))
        net = revenue - cost
        options.append(
            {
                "code": code,
                "label": labels[code],
                "qty": qty,
                "net_recovery": f"{net:.4f}",
                "cost": f"{cost:.4f}",
                "days": days[code],
                "rank": 0,
                "feasible": net >= 0,
                "note": "不可售 20 件另走质检/报废" if code in ("transfer", "discount") and unsellable else None,
            }
        )
    options.sort(key=lambda item: (-Decimal(item["net_recovery"]), item["code"]))
    for index, item in enumerate(options, start=1):
        item["rank"] = index
    excluded = [
        {
            "batch_id": item["batch_id"],
            "qty": item["unsellable_qty"],
            "reason": "不可售，禁止进入促销池",
            "rule": "AGING-UNSELLABLE-PROMO",
        }
        for item in selected
        if item["unsellable_qty"] > 0
    ]
    return respond(
        ctx,
        {
            "options": options,
            "excluded": excluded,
            "recommendation": next((item["code"] for item in options if item["feasible"]), None),
            "basis": {
                "batch_ids": batch_ids,
                "available_qty": available,
                "unsellable_qty": unsellable,
                "resale_price": f"{price:.2f}",
                "note": "净回收 = 数量 × 单价 × 折价系数 − 处置成本",
            },
        },
    )
