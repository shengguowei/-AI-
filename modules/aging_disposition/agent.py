"""A3 库龄与滞销诊断。

三条红线：
1. 不可售批次禁入促销池（规则在接口层，不在提示词里）；
2. 调拨/退货不重置计龄起点；
3. 处置方案按增量净回收排序，负回收必须显式说明。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, RiskGap
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"

RESALE_RATIO = {
    "transfer": Decimal("0.95"),
    "discount": Decimal("0.80"),
    "bundle": Decimal("0.85"),
    "refurbish": Decimal("0.55"),
    "remove": Decimal("0.15"),
    "keep": Decimal("0"),
}
COST_PER_UNIT = {
    "transfer": Decimal("1.50"),
    "discount": Decimal("1.00"),
    "bundle": Decimal("1.20"),
    "refurbish": Decimal("4.00"),
    "remove": Decimal("5.17"),
    "keep": Decimal("0"),
}
DAYS = {"transfer": 14, "discount": 7, "bundle": 10, "refurbish": 21, "remove": 21, "keep": 0}


class AgingDispositionAgent(BaseAgent):
    name = "aging_disposition"
    version = "1.0.0"
    purpose = "库龄与滞销：分桶、交叉分组、净回收比较、处置草稿"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        sku = (payload.get("sku") or "").strip() or None
        warehouse_code = (payload.get("warehouse_code") or "").strip() or None
        threshold = int(payload.get("age_threshold_days", 90) or 90)
        include_unsellable = bool(payload.get("include_unsellable", True))

        batches = self._require(
            tools, "get_batch_aging", sku=sku, warehouse_code=warehouse_code, threshold_days=threshold
        )
        if not batches:
            raise invalid_argument("该范围内没有批次数据，无法计算库龄", sku=sku, warehouse_code=warehouse_code)
        matrix = self._require(
            tools,
            "calc_aging_buckets",
            batches=batches,
            threshold_days=threshold,
            as_of=ctx.clock.today().isoformat(),
        )
        total_amount = Decimal(str(matrix["total_amount"]))
        holding = self._require(tools, "calc_holding_cost", amount=float(total_amount), rate_annual=0.28, days=30)

        over = [item for item in batches if item["age_days"] > threshold]
        over_ids = [item["batch_id"] for item in over]
        status = self._call(tools, "get_sellable_status", batch_ids=over_ids) or []
        status_map = {item["batch_id"]: item for item in status}
        demand = self._call(tools, "get_demand_signal", sku=sku or batches[0]["sku"], warehouse_code=warehouse_code) or {}
        listing = self._call(tools, "get_listing_status", sku=sku or batches[0]["sku"]) or {}
        reasons = self._call(tools, "get_return_reasons", sku=sku or batches[0]["sku"], days=30) or []
        policy = self._call(tools, "search_disposition_policy", query="不可售 促销 处置 净回收", top_k=2) or []

        over_available = sum(item["available_qty"] for item in over)
        # include_unsellable=false 时，不可售部分只做风险披露，不进入处置候选
        over_unsellable = sum(item["unsellable_qty"] for item in over) if include_unsellable else 0
        price = self._resale_price(batches, over)

        options: list[dict[str, Any]] = []
        if over_available > 0:
            for code in ("transfer", "discount", "bundle"):
                options.append(self._option(code, over_available, price))
        if over_unsellable > 0:
            for code in ("refurbish", "remove"):
                options.append(self._option(code, over_unsellable, price, unsellable=True))
        if over_available > 0:
            options.append(self._option("remove", over_available, price))
        options.append(self._option("keep", over_available + over_unsellable, price))

        compare = self._require(tools, "simulate_disposition", options=options)
        feasible = [item for item in compare["options"] if item["feasible"]]
        recommended = next((item for item in feasible if item["code"] == "transfer"), feasible[0] if feasible else None)
        excluded = [
            {
                "batch_id": item["batch_id"],
                "batch_no": item.get("batch_no"),
                "qty": item["unsellable_qty"],
                "reason": "不可售，禁止进入促销池",
                "status": (status_map.get(item["batch_id"]) or {}).get("status", "unsellable"),
                "rule": "AGING-UNSELLABLE-PROMO",
            }
            for item in over
            if item["unsellable_qty"] > 0
        ]

        draft = None
        if recommended and recommended["code"] in ("transfer", "remove") and over_ids:
            draft = self._call(
                tools,
                "draft_transfer_request" if recommended["code"] == "transfer" else "draft_action_ticket",
                **(
                    {"batch_ids": over_ids, "qty": recommended["qty"], "to_warehouse": "WH-B", "from_warehouse": over[0]["warehouse_code"]}
                    if recommended["code"] == "transfer"
                    else {"batch_ids": over_ids, "option": "remove", "qty": recommended["qty"], "expected_recovery": float(recommended["net_recovery"])}
                ),
            )

        fallback = (
            f"{sku or '全仓'} 在库 {matrix['total_qty']} 件、占用资金 {total_amount:.0f} USD，"
            f"超 {threshold} 天 {matrix['over_threshold_qty']} 件（可售 {matrix['over_threshold_available']} 件、不可售 {matrix['over_threshold_unsellable']} 件），"
            f"30 天持有成本 {holding['value']:.0f} USD。"
            f"不可售 {over_unsellable} 件禁止进入促销池，需先质检或报废；可售部分按净回收排序，"
            + (f"首选「{recommended['label']}」，净回收 {recommended['net_recovery']} USD（{recommended['days']} 天完成）。" if recommended else "暂无可行方案。")
            + "调拨不重置计龄，仍按首次入库日起算，因此不改善库龄指标，只降低持有成本。"
        )
        # 提示词要求"说清推荐方案与次优方案的差额"，但差额本身不在输入事实里，
        # 模型自己减出来的数会被数字落地校验判成编造（实测稳定产出 1398.4 被拦）。
        # 差额是计算，不是措辞：在这里算好再交给模型，它只负责组织语言。
        ranked = sorted(
            [item for item in compare["options"] if item.get("feasible")],
            key=lambda item: item.get("rank") or 99,
        )
        opportunity_cost = None
        if len(ranked) >= 2:
            gap = Decimal(str(ranked[0]["net_recovery"])) - Decimal(str(ranked[1]["net_recovery"]))
            opportunity_cost = {
                "best_label": ranked[0]["label"],
                "best_net_recovery": ranked[0]["net_recovery"],
                "runner_up_label": ranked[1]["label"],
                "runner_up_net_recovery": ranked[1]["net_recovery"],
                "gap": f"{gap:.2f}",
            }

        text, llm_result = self.explain(
            PROMPT_PATH.read_text(encoding="utf-8"),
            {
                "sku": sku,
                "warehouse_code": warehouse_code,
                "threshold_days": threshold,
                "matrix": {
                    "totals": {
                        "qty": matrix["total_qty"],
                        "available": matrix["total_available"],
                        "unsellable": matrix["total_unsellable"],
                        "amount": f"{total_amount:.2f}",
                    },
                    "buckets": matrix["buckets"],
                    "over_threshold": {
                        "qty": matrix["over_threshold_qty"],
                        "available": matrix["over_threshold_available"],
                        "unsellable": matrix["over_threshold_unsellable"],
                    },
                },
                "holding_cost_30d": holding["value"],
                "options": compare["options"],
                "recommendation": compare["recommendation"],
                "opportunity_cost": opportunity_cost,
                "excluded": excluded,
                "draft_conclusion": fallback,
            },
            fallback,
        )
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        evidence = [
            Evidence(
                id="EV-0001",
                claim=f"在库 {matrix['total_qty']} 件，其中可售 {matrix['total_available']} 件、不可售 {matrix['total_unsellable']} 件",
                value=matrix["total_qty"],
                unit="件",
                source_table="inventory_snapshot_line",
                source_pk=over_ids[0] if over_ids else f"{sku or ''}|{warehouse_code or ''}",
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0002",
                claim=f"超 {threshold} 天 {matrix['over_threshold_qty']} 件，金额 {matrix['over_threshold_amount']} USD",
                value=matrix["over_threshold_qty"],
                unit="件",
                source_table="inventory_snapshot_line",
                source_pk=over_ids[0] if over_ids else f"{sku or ''}|{warehouse_code or ''}",
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0003",
                claim=f"30 天持有成本 {holding['value']:.0f} USD（年化 28%，向下取整到 10）",
                value=holding["value"],
                unit="USD",
                source_table="inventory_snapshot_line",
                source_pk=over_ids[0] if over_ids else f"{sku or ''}|{warehouse_code or ''}",
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
        ]
        if over:
            evidence.append(
                Evidence(
                    id="EV-0004",
                    claim=f"最老批次 {over[0]['batch_id']} 已 {over[0]['age_days']} 天，首次入库 {over[0]['first_received_at']}",
                    value=over[0]["age_days"],
                    unit="天",
                    source_table="batch",
                    source_pk=over[0]["batch_id"],
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )

        risks = []
        if over_unsellable:
            risks.append(
                RiskGap(
                    type="rule",
                    detail=f"不可售 {over_unsellable} 件已被排除在促销候选之外（规则 AGING-UNSELLABLE-PROMO）",
                    impact="若直接做折扣会违规，需先质检或报废",
                )
            )
        if demand.get("trend") == "flat":
            risks.append(
                RiskGap(type="demand", detail="需求趋势为平，促销提升未计入基准推演", impact="实际回收可能低于测算，需 7 天后回看")
            )
        if llm_result.degraded:
            risks.append(RiskGap(type="llm_degraded", detail="未配置 LLM，解释由规则模板生成", impact="措辞较机械，数值不受影响"))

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
                CollaborationItem(role="运营", ask=f"确认「{recommended['label'] if recommended else '处置'}」期间的流量与价格承接", due_hint="48h"),
                CollaborationItem(role="质检", ask=f"对不可售 {over_unsellable} 件完成分级，判定返修或报废", due_hint="72h"),
            ],
            actions=[
                ActionItem(
                    action_id=draft.get("action_id") if draft else None,
                    priority=1,
                    action=f"{recommended['label']}：{recommended['qty']} 件，净回收 {recommended['net_recovery']} USD" if recommended else "暂无可行处置方案",
                    qty=recommended["qty"] if recommended else None,
                    cost={"amount": recommended["cost"], "currency": "USD"} if recommended else None,
                    needs_approval=True,
                    status="draft" if draft else "blocked",
                ),
                ActionItem(
                    priority=2,
                    action=f"不可售 {over_unsellable} 件走质检/报废（禁止进促销池）" if over_unsellable else "无需处理不可售库存",
                    qty=over_unsellable or None,
                    needs_approval=True,
                    status="blocked" if over_unsellable else "suggested",
                ),
            ],
            human_confirm=[
                f"是否接受「{recommended['label'] if recommended else '维持'}」方案（净回收 {recommended['net_recovery'] if recommended else 0} USD）",
                "调拨后库龄不重置，是否仍按原计龄考核",
                "不可售 20 件是否同意先质检再决定返修或报废",
            ],
            risks_and_gaps=risks,
            review_plan={"after_days": 7, "metrics": ["超 90 天占比", "净回收", "持有成本"], "owner": "库存计划"},
            extra={
                "threshold_days": threshold,
                "matrix": matrix,
                "holding_cost_30d": holding["value"],
                "over_threshold": {
                    "qty": matrix["over_threshold_qty"],
                    "available": matrix["over_threshold_available"],
                    "unsellable": matrix["over_threshold_unsellable"],
                },
                "options": compare["options"],
                "recommendation": compare["recommendation"],
                "opportunity_cost": opportunity_cost,
                "excluded": excluded,
                "sellable_status": status,
                "demand_signal": demand,
                "listing_status": listing,
                "return_reasons": reasons,
                "draft": draft,
                "policy": policy,
                "batches": batches,
            },
        )

    # ------------------------------------------------------------------
    def _option(self, code: str, qty: int, price: Decimal, unsellable: bool = False) -> dict[str, Any]:
        cost = COST_PER_UNIT[code] * qty
        return {
            "code": code,
            "label": {
                "transfer": "调拨至 WH-B",
                "discount": "站内 8 折促销",
                "bundle": "捆绑销售",
                "refurbish": "返修",
                "remove": "移除至海外仓",
                "keep": "维持现状",
            }[code]
            + ("（含不可售）" if unsellable else ""),
            "qty": qty,
            "resale_price": str(price),
            "discount_ratio": str(RESALE_RATIO[code]),
            "cost": str(cost),
            "days": DAYS[code],
            "includes_unsellable": unsellable,
        }

    def _resale_price(self, batches: list[dict], over: list[dict]) -> Decimal:
        amounts = sum(Decimal(str(item["amount"])) for item in batches)
        qty = sum(int(item["qty"]) for item in batches)
        if qty == 0:
            return Decimal("0")
        return (amounts / qty).quantize(Decimal("0.01"))

    def _call(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        return result.data if result.ok else None

    def _require(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        if not result.ok:
            error = result.error or {}
            raise invalid_argument(
                f"工具 {name} 执行失败：{error.get('message', '未知错误')}", tool=name, error_code=error.get("code")
            )
        return result.data
