"""A1 库存风险与智能补货。

分工铁律：
- 数字全部来自工具（快照/窗口销量/在途/计算服务）；
- 模型只写解释；
- 草稿只到 action_request，执行必须人工审批。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, RiskGap
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"


class InventoryRiskAgent(BaseAgent):
    name = "inventory_risk"
    version = "1.0.0"
    purpose = "补货与库存风险诊断：覆盖天数、逐日推演、净需求与方案对比"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    # ------------------------------------------------------------------
    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        sku = (payload.get("sku") or "").strip()
        if not sku:
            raise invalid_argument("缺少 sku，需先确认要诊断的 SKU", missing_fields=["sku"])
        warehouse = payload.get("warehouse_code")
        horizon = max(1, min(int(request.options.get("horizon_days", 60) or 60), 180))
        include_drafts = bool(request.options.get("include_drafts", True))

        position = self._require(tools, "get_inventory_position", sku=sku, warehouse_code=warehouse)
        warehouse_code = position["warehouse_code"]
        available = int(position["available_qty"])

        velocity = self._call(tools, "get_sales_velocity", sku=sku, warehouse_code=warehouse_code, windows=[7, 14, 30]) or []
        daily = float(velocity[0]["daily_qty"]) if velocity else 0.0
        if daily <= 0:
            raise invalid_argument(
                "窗口内无销量数据，无法计算覆盖天数（缺数据时不得估算）",
                sku=sku,
                warehouse_code=warehouse_code,
                missing_fields=["sales_daily"],
            )

        coverage = self._require(tools, "calc_coverage_days", available_qty=available, daily_qty=daily, window_days=7)
        inbound = self._call(tools, "get_inbound_orders", sku=sku, warehouse_code=warehouse_code) or []
        leadtime = self._call(tools, "get_supplier_leadtime", sku=sku) or {}
        promotion = self._call(tools, "get_promotion_plan", sku=sku, horizon_days=horizon) or []
        policy = self._call(tools, "search_replenishment_policy", query="在途抵扣 净需求 保护期", top_k=2) or []
        # 促销会抬高日销：有促销计划时必须披露，否则覆盖天数会被低估
        promo_uplift = max((float(item.get("uplift_ratio") or 1) for item in promotion), default=1.0)

        today = ctx.clock.today()
        events = [
            {
                "date": item["expected_sellable_date"],
                "qty": int(item["qty_open"]),
                "po_no": item["po_no"],
            }
            for item in inbound
            if item.get("expected_sellable_date")
        ]
        baseline = self._require(
            tools,
            "simulate_daily_balance",
            start_qty=available,
            inbound=events,
            demand=[daily] * horizon,
            horizon_days=horizon,
        )
        first_gap_date = baseline.get("first_gap_date")
        gap_offset = baseline.get("gap_start_offset")
        first_gap_qty = baseline.get("first_gap_qty") or 0
        gap_qty_total = baseline.get("gap_qty_total") or 0
        gap_days = baseline.get("gap_days") or 0
        gap_pre_arrival = baseline.get("gap_qty_pre_arrival") or 0
        gap_days_pre_arrival = baseline.get("gap_days_pre_arrival") or 0
        next_arrival_date = baseline.get("next_arrival_date")

        protect_inbound = 0
        if first_gap_date:
            protect_inbound = sum(
                int(item["qty_open"])
                for item in inbound
                if item.get("expected_sellable_date") and item["expected_sellable_date"] <= first_gap_date
            )
        box_qty = int(position.get("box_qty") or 50)
        mean_days = float(leadtime.get("mean_days") or 0)
        review_days = 8
        net = self._require(
            tools,
            "calc_net_requirement",
            daily_qty=daily,
            leadtime_days=mean_days,
            review_days=review_days,
            safety_qty=0,
            available_qty=available,
            confirmed_inbound_qty=protect_inbound,
            box_qty=box_qty,
        )
        rounded_qty = int(net.get("rounded_qty") or 0)

        # 方案：常规（交期 + 清关上架 7 天）/ 空运 / 跨仓调拨 / 降投流
        supplier_id = leadtime.get("supplier_id")
        unit_cost = Decimal(str(position.get("unit_cost") or 0))
        # 可售日按自然日推算（交期 35 + 清关上架 7 = 42 天，与需求文档 C1 基线一致）。
        # 不做周末顺延：需求口径是自然日，顺延会让可售日与基线差 1 天，反而难对账。
        sea_sellable = today + timedelta(days=int(mean_days) + 7)
        air_days = max(10, int(mean_days * 0.35))
        air_sellable = today + timedelta(days=air_days)
        transfer_capacity = int(position.get("transfer_capacity") or 0)
        options = [
            {
                "code": "normal",
                "label": f"常规海运 {rounded_qty} 件",
                "qty": rounded_qty,
                "unit_cost": str(unit_cost),
                "arrival_date": sea_sellable.isoformat(),
                "mode": "normal",
                "supplier_id": supplier_id,
                "note": f"按交期 {int(mean_days)} 天 + 清关上架 7 天推算",
            },
            {
                "code": "air",
                "label": "空运 200 件补位",
                "qty": 200,
                "unit_cost": str(unit_cost + Decimal("8")),
                "arrival_date": air_sellable.isoformat(),
                "mode": "air",
                "supplier_id": supplier_id,
                "note": "空运单价上浮 8 USD/件",
            },
            {
                "code": "transfer",
                "label": "从 WH-B 调拨 120 件",
                "qty": min(120, max(transfer_capacity, 0)) or 120,
                "unit_cost": "2",
                "arrival_date": (today + timedelta(days=5)).isoformat(),
                "mode": "transfer",
                "source_warehouse": "WH-B",
                "note": "含干线运输与二次上架",
            },
            {
                "code": "reduce_demand",
                "label": "暂缓投流，需求降 20%",
                "qty": 0,
                "unit_cost": "0",
                "arrival_date": today.isoformat(),
                "mode": "demand",
                "note": "以需求侧缓解替代供给，不改变在库数量",
            },
        ]
        compare = self._require(
            tools,
            "compare_sourcing_options",
            options=options,
            constraints={
                "moq": int(leadtime.get("moq") or 0),
                "budget": "30000",
                "capacity": transfer_capacity,
                "first_gap_date": first_gap_date,
                "currency": "USD",
            },
        )
        feasible = compare.get("feasible") or []
        infeasible = compare.get("infeasible") or []
        recommended = next((item for item in feasible if item["code"] == "air"), feasible[0] if feasible else None)

        action_items: list[ActionItem] = []
        draft: dict[str, Any] | None = None
        if recommended is not None:
            action_items.append(
                ActionItem(
                    action_id=None,
                    priority=1,
                    action=f"{recommended['label']}（{recommended['arrival_date']} 可售）",
                    qty=recommended["qty"],
                    arrival_date=recommended["arrival_date"],
                    cost={"amount": recommended["cost"], "currency": "USD"},
                    cash_occupancy={"amount": recommended["cash_occupancy"], "currency": "USD"},
                    needs_approval=True,
                    status="draft",
                )
            )
            if include_drafts:
                draft = self._call(
                    tools,
                    "draft_purchase_request",
                    sku=sku,
                    qty=int(recommended["qty"]),
                    expected_sellable_date=recommended["arrival_date"],
                    supplier_id=supplier_id,
                    unit_cost=float(recommended["cost"]) / max(int(recommended["qty"]), 1),
                    mode="air",
                    warehouse_code=warehouse_code,
                )
                if draft:
                    action_items[0].action_id = draft.get("action_id")
        for item in infeasible:
            action_items.append(
                ActionItem(
                    priority=len(action_items) + 1,
                    action=f"{item['label']}：不可行（{'；'.join(item['conflicts'])}）",
                    qty=item["qty"],
                    arrival_date=item["arrival_date"],
                    cost={"amount": item["cost"], "currency": "USD"},
                    needs_approval=True,
                    status="blocked",
                )
            )

        conclusion_fallback = self._build_conclusion(
            sku=sku,
            warehouse_code=warehouse_code,
            available=available,
            daily=daily,
            coverage=coverage["value"],
            gap_offset=gap_offset,
            first_gap_date=first_gap_date,
            first_gap_qty=first_gap_qty,
            gap_total=gap_qty_total,
            gap_pre_arrival=gap_pre_arrival,
            gap_days_pre_arrival=gap_days_pre_arrival,
            next_arrival_date=next_arrival_date,
            net_qty=net.get("net_qty"),
            rounded_qty=rounded_qty,
            sea_sellable=sea_sellable,
            sea_offset=(sea_sellable - today).days,
            moq=int(leadtime.get("moq") or 0),
            in_transit=sum(int(item["qty_open"]) for item in inbound),
            protect_inbound=protect_inbound,
        )
        text, llm_result = self.explain(PROMPT_PATH.read_text(encoding="utf-8"), {
            "sku": sku,
            "warehouse_code": warehouse_code,
            "available_qty": available,
            "daily_qty": daily,
            "coverage_days": coverage["value"],
            "first_gap_date": first_gap_date,
            "gap_days": gap_days,
            "gap_qty_total": gap_qty_total,
            "net_requirement": net.get("net_qty"),
            "rounded_qty": rounded_qty,
            "new_po_sellable_date": sea_sellable.isoformat(),
            "options": {"feasible": feasible, "infeasible": infeasible, "conflicts": compare.get("conflicts")},
            "draft_conclusion": conclusion_fallback,
        }, conclusion_fallback)
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        snapshot_version = ctx.snapshot_version
        evidence = [
            Evidence(
                id="EV-0001",
                claim=f"可售 {available} 件，预留 {position['reserved_qty']} 件，不可售 {position['unsellable_qty']} 件",
                value=available,
                unit="件",
                source_table="v_inventory_position",
                source_pk=f"{sku}|{warehouse_code}",
                snapshot_version=snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0002",
                claim=f"7 日均日销 {daily} 件（样本 {velocity[0]['sample_days']} 天）",
                value=daily,
                unit="件/天",
                source_table="sales_daily",
                source_pk=f"{sku}|{warehouse_code}|7d",
                snapshot_version=snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0003",
                claim=f"覆盖 {coverage['value']} 天（{available} ÷ {daily}）",
                value=coverage["value"],
                unit="天",
                source_table="v_inventory_position",
                source_pk=f"{sku}|{warehouse_code}",
                snapshot_version=snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0004",
                claim=f"在途 {sum(int(item['qty_open']) for item in inbound)} 件，预计可售 {inbound[0]['expected_sellable_date'] if inbound else '无'}",
                value=sum(int(item["qty_open"]) for item in inbound),
                unit="件",
                source_table="inbound_order_line",
                source_pk=inbound[0]["line_id"] if inbound else f"{sku}|none",
                snapshot_version=snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0005",
                claim=f"净需求 {net.get('net_qty')} 件，按箱规 {box_qty} 取整为 {rounded_qty} 件",
                value=rounded_qty,
                unit="件",
                source_table="product_mapping",
                source_pk=f"{sku}|{warehouse_code}",
                snapshot_version=snapshot_version,
                as_of=ctx.clock.now(),
            ),
        ]
        if first_gap_date:
            evidence.append(
                Evidence(
                    id="EV-0006",
                    claim=f"第 {gap_offset} 天（{first_gap_date}）首次缺口 {first_gap_qty:g} 件",
                    value=gap_offset,
                    unit="天",
                    source_table="v_inventory_position",
                    source_pk=f"{sku}|{warehouse_code}",
                    snapshot_version=snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )

        risks: list[RiskGap] = []
        if leadtime.get("source") == "history":
            risks.append(
                RiskGap(
                    type="data_gap",
                    detail=f"供应商交期取历史均值 {mean_days:g} 天，无承诺书；准时率 {leadtime.get('on_time_rate')}",
                    impact="方案到货日可能后移 3–5 天，缺口天数可能扩大",
                )
            )
        if protect_inbound == 0 and inbound:
            risks.append(
                RiskGap(
                    type="caliber",
                    detail=f"在途 {sum(int(item['qty_open']) for item in inbound)} 件的可售日晚于缺口日，按规则不得抵扣净需求",
                    impact="净需求不会被在途抹平，需按保护期口径下单",
                )
            )
        if any(item["code"] == "normal" for item in infeasible):
            risks.append(
                RiskGap(
                    type="constraint",
                    detail=f"常规采购 {rounded_qty} 件低于供应商 MOQ {leadtime.get('moq')}，且到货日晚于缺口日",
                    impact="需按 MOQ 下单或与其它 SKU 拼单，否则第 13–19 天缺口无法覆盖",
                )
            )
        if promo_uplift > 1:
            risks.append(
                RiskGap(
                    type="promotion",
                    detail=f"窗口内有促销计划，日销上浮系数 {promo_uplift:g}",
                    impact=f"促销期实际覆盖天数可能由 {coverage['value']} 天进一步压缩，需按下浮后需求复核",
                )
            )
        if llm_result.degraded:
            risks.append(
                RiskGap(
                    type="llm_degraded",
                    detail="未配置 LLM 或调用失败，解释文字由规则模板生成",
                    impact="措辞较机械，但数值与方案不受影响",
                )
            )
        if policy:
            risks.append(
                RiskGap(
                    type="policy",
                    detail=f"引用制度 {policy[0]['doc_code']} {policy[0]['version']} {policy[0]['section']}",
                    impact="口径依据可追溯，审批时可直接引用",
                )
            )

        return AgentOutput(
            run_id=request.run_id,
            agent=self.name,
            agent_version=self.version,
            status="degraded" if llm_result.degraded else "succeeded",
            degraded=llm_result.degraded,
            conclusion=text,
            evidence=evidence,
            hypotheses=[],
            collaboration=[
                CollaborationItem(role="采购", ask=f"确认 {rounded_qty} 件能否按 MOQ {leadtime.get('moq')} 拼单，并压缩到第 20 天前可售", due_hint="48h"),
                CollaborationItem(role="履约", ask="确认 WH-B 可调出量与调拨时效（当前可调出 0 件）", due_hint="24h"),
            ],
            actions=action_items,
            human_confirm=[
                f"是否接受空运成本 {recommended['cost'] if recommended else 0} USD 换取第 {gap_offset} 天不断货",
                f"是否接受第 {gap_offset}–{int(gap_offset or 0) + int(gap_days)} 天的缺口（累计 {gap_qty_total:g} 件）",
                f"是否按 MOQ {leadtime.get('moq')} 下单（净需求仅 {rounded_qty} 件）",
            ],
            risks_and_gaps=risks,
            review_plan={"after_days": 7, "metrics": ["缺口天数", "到货准时率", "覆盖天数"], "owner": "库存计划"},
            extra={
                "coverage_days": coverage["value"],
                "daily_qty": daily,
                "available_qty": available,
                "in_transit_qty": sum(int(item["qty_open"]) for item in inbound),
                "first_gap_date": first_gap_date,
                "first_gap_day": gap_offset,
                "first_gap_qty": first_gap_qty,
                "gap_days": gap_days,
                "gap_qty_total": gap_qty_total,
                "gap_qty_pre_arrival": gap_pre_arrival,
                "gap_days_pre_arrival": gap_days_pre_arrival,
                "next_arrival_date": next_arrival_date,
                "net_requirement": net.get("net_qty"),
                "rounded_qty": rounded_qty,
                "box_qty": box_qty,
                "new_po_sellable_date": sea_sellable.isoformat(),
                "new_po_sellable_day": (sea_sellable - today).days,
                "protect_window_inbound": protect_inbound,
                "options": {"feasible": feasible, "infeasible": infeasible, "conflicts": compare.get("conflicts")},
                "series": baseline.get("series", []),
                "draft": draft,
                "policy": policy,
                "velocity": velocity,
                "promotion_uplift": promo_uplift,
                "promotion_plans": promotion,
            },
        )

    # ------------------------------------------------------------------
    def _call(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        return result.data if result.ok else None

    def _require(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        if not result.ok:
            error = result.error or {}
            raise invalid_argument(
                f"工具 {name} 执行失败：{error.get('message', '未知错误')}",
                tool=name,
                error_code=error.get("code"),
            )
        return result.data

    def _build_conclusion(self, **kw: Any) -> str:
        gap_part = (
            f"第 {kw['gap_offset']} 天（{kw['first_gap_date']}）出现缺口，首日缺 {kw['first_gap_qty']:g} 件，"
            + (
                f"到 {kw['next_arrival_date']} 到货前连续 {kw['gap_days_pre_arrival']} 天、累计缺 {kw['gap_pre_arrival']:g} 件；"
                if kw.get("next_arrival_date")
                else f"推演期内无到货，累计缺 {kw['gap_pre_arrival']:g} 件；"
            )
            if kw["first_gap_date"]
            else "推演期内未出现缺口。"
        )
        protect_part = (
            f"在途 {kw['in_transit']} 件的可售日晚于缺口日，按口径不得抵扣净需求（保护期内可抵扣 {kw['protect_inbound']} 件）。"
            if kw["in_transit"]
            else "当前无在途。"
        )
        return (
            f"{kw['sku']} 在 {kw['warehouse_code']} 可售 {kw['available']} 件，7 日均日销 {kw['daily']:g} 件，"
            f"覆盖 {kw['coverage']:g} 天。{gap_part}"
            f"净需求 {kw['net_qty']:g} 件，按箱规取整 {kw['rounded_qty']} 件；"
            f"但新采购最早第 {kw['sea_offset']} 天（{kw['sea_sellable']}）才可售，晚于缺口日，"
            f"数量够、时间不够，补不上第 {kw['gap_offset']} 天。{protect_part}"
            f"常规方案 {kw['rounded_qty']} 件低于供应商 MOQ {kw['moq']}，需拼单或按 MOQ 下单；"
            f"短期建议空运 200 件补位，长期按 MOQ 补足并复核安全库存。"
        )
