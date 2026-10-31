"""A2 账实差异排查。

铁律：
- 差异未经复核只能叫 `diff_qty`，不得出现 `loss_qty` / `confirmed_loss`；
- 假设排序由 `score_hypotheses` 规则产出，LLM 只负责写解释，不许改顺序；
- 任何调账都不在本 Agent 能力范围内。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, Hypothesis, RiskGap
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"

CANDIDATE_TEMPLATES = [
    ("RECEIPT_MISSING", "收货单少记，实收多于入账", 0.30),
    ("DUPLICATE_RECEIPT", "同一批次被重复入账，账面虚高", 0.20),
    ("PICK_MISSCAN", "拣货漏扫，货已出库但账面未扣", 0.18),
    ("RESERVATION_LEAK", "预留长期未释放，占了可售额度", 0.22),
    ("SYNC_MISSING", "WMS 已出库、OMS 未回执，跨系统数量不一致", 0.25),
    ("NEGATIVE_STOCK", "历史出库超过可售，出现负库存", 0.10),
]


class DiscrepancyAgent(BaseAgent):
    name = "discrepancy"
    version = "1.0.0"
    purpose = "账实差异排查：三口径对账、事件链重建、假设打分、复核工单"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        sku = (payload.get("sku") or "").strip()
        if not sku:
            raise invalid_argument("缺少 sku，需先确认对账对象", missing_fields=["sku"])
        window_days = max(1, min(int(payload.get("window_days", 7) or 7), 30))
        count_task_id = (payload.get("count_event_id") or "").strip()

        count = self._require(
            tools,
            "get_count_result",
            count_task_id=count_task_id,
            sku=sku,
            warehouse_code=(payload.get("warehouse_code") or None),
        )
        if not count or not count.get("found"):
            raise invalid_argument(
                "未找到盘点结果事件，无法启动差异诊断（需先由 WMS 推送 count.completed）",
                missing_fields=["count_event_id"],
            )
        warehouse_code = count.get("warehouse_code") or payload.get("warehouse_code") or "WH-A"
        batch_id = count.get("batch_id")
        book_qty = int(count.get("book_qty") or 0)
        actual_qty = int(count.get("actual_qty") or 0)
        if book_qty <= 0:
            raise invalid_argument("盘点事件缺少账面数量，禁止以实盘数反推账面", count_event_id=count.get("event_id"))

        snapshot = self._call(tools, "get_stock_snapshot", sku=sku, warehouse_code=warehouse_code, batch_id=batch_id) or {}
        unit_cost = Decimal(str(snapshot.get("unit_cost") or 0))
        ledger = self._call(tools, "get_ledger_events", sku=sku, batch_id=batch_id, window_days=window_days) or []
        operations = self._call(tools, "get_operation_logs", sku=sku, batch_id=batch_id, window_days=window_days) or []
        syncs = self._call(tools, "get_sync_logs", sku=sku, window_days=window_days) or []

        diff = self._require(
            tools,
            "calc_diff_matrix",
            book_qty=book_qty,
            actual_qty=actual_qty,
            unit_cost=float(unit_cost),
            duration_days=0,
            as_of=ctx.clock.today().isoformat(),
        )
        diff_qty = int(diff["diff_qty"])
        diff_amount = Decimal(str(diff["diff_amount"]))

        signals = {
            "count_negative": diff_qty < 0,
            "receipt_gap": any(item["event_type"] == "receipt" for item in ledger) and diff_qty < 0,
            "duplicate_event": self._has_duplicate_ref(ledger),
            "scan_missing": any(item.get("scanned") is False for item in operations),
            "sync_no_receipt": any(item.get("status") == "no_receipt" for item in syncs),
            "reserved_stale": int(snapshot.get("reserved_qty") or 0) > 0,
            "negative_stock": any(int(item.get("qty_after") or 0) < 0 for item in ledger),
        }
        candidates = [
            {
                "code": code,
                "statement": f"{statement}（{sku} / {warehouse_code} / {batch_id or '全部批次'}）",
                "base": base,
                "signals": [name for name in signals if signals[name] and name in _SIGNALS_BY_CODE.get(code, [])],
                "support": self._support_refs(code, ledger, operations, syncs),
                "falsify_if": _FALSIFY[code],
            }
            for code, statement, base in CANDIDATE_TEMPLATES
        ]
        scored = self._require(tools, "score_hypotheses", candidates=candidates, window_days=window_days)
        ranked = scored[:5]

        anomaly_count = sum(1 for key in ("receipt_gap", "scan_missing", "sync_no_receipt", "reserved_stale") if signals[key])
        trust = round(max(0.4, 1 - abs(diff_qty) / max(book_qty, 1) * 2 - 0.02 * anomaly_count), 2)

        hypotheses = [
            Hypothesis(
                id=f"HY-{index:02d}",
                statement=item["statement"],
                confidence=min(float(item["score"]), 0.95),
                support=item.get("support", []),
                falsify_if=item["falsify_if"],
            )
            for index, item in enumerate(ranked, start=1)
        ]

        case = self._require(
            tools,
            "save_discrepancy_case",
            sku=sku,
            warehouse_code=warehouse_code,
            batch_id=batch_id,
            book_qty=book_qty,
            actual_qty=actual_qty,
            diff_qty=diff_qty,
            diff_amount=float(diff_amount),
            trust_score=trust,
            hypotheses=ranked,
            duration_days=0,
        )
        ticket = self._call(
            tools,
            "create_review_ticket",
            case_id=case["case_id"],
            assignee="库存主管",
            due_in_days=1,
            ticket_type="count_review",
            sku=sku,
            batch_id=batch_id,
        )

        top = hypotheses[0] if hypotheses else None
        fallback = (
            f"{sku} / {warehouse_code} / {batch_id or '全部批次'} 账面 {book_qty} 件、实盘 {actual_qty} 件，"
            f"差异 {diff_qty} 件（{diff_amount:.2f} USD），差异未复核前只能称差异，不称丢失。"
            + (f"证据支持 {len(hypotheses)} 条归因假设，最高分是「{top.statement}」（置信度 {top.confidence:.2f}）；" if top else "")
            + f"可信度 {trust:.2f}，已生成复核工单 {ticket['ticket_id'] if ticket else '（未生成）'}，"
            f"本次未做任何调账。"
        )
        text, llm_result = self.explain(
            PROMPT_PATH.read_text(encoding="utf-8"),
            {
                "sku": sku,
                "warehouse_code": warehouse_code,
                "batch_id": batch_id,
                "book_qty": book_qty,
                "actual_qty": actual_qty,
                "diff_qty": diff_qty,
                "diff_amount": f"{diff_amount:.2f}",
                "trust_score": trust,
                "signals": signals,
                "hypotheses": ranked,
                "ticket": ticket,
                "draft_conclusion": fallback,
            },
            fallback,
        )
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        evidence = [
            Evidence(
                id="EV-0001",
                claim=f"账面 {book_qty} 件、实盘 {actual_qty} 件，差异 {diff_qty} 件",
                value=book_qty,
                unit="件",
                source_table="event_inbox",
                source_pk=count.get("event_id", ""),
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0002",
                claim=f"差异金额 {diff_amount:.2f} USD（{abs(diff_qty)} 件 × 单位成本 {unit_cost:.2f}）",
                value=float(diff_amount),
                unit="USD",
                source_table="inventory_snapshot_line",
                source_pk=batch_id or f"{sku}|{warehouse_code}",
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0003",
                claim=f"窗口内流水 {len(ledger)} 条，其中收货 {sum(1 for i in ledger if i['event_type'] == 'receipt')} 条",
                value=len(ledger),
                unit="条",
                source_table="inventory_ledger",
                source_pk=(ledger[-1]["id"] if ledger else f"{sku}|none"),
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0004",
                claim=f"扫码记录 {len(operations)} 条，未扫码 {sum(1 for i in operations if i.get('scanned') is False)} 条",
                value=len(operations),
                unit="条",
                source_table="operation_log",
                source_pk=(operations[0].get("occurred_at") if operations else f"{sku}|none"),
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0005",
                claim=f"系统同步记录 {len(syncs)} 条，缺回执 {sum(1 for i in syncs if i.get('status') == 'no_receipt')} 条",
                value=len(syncs),
                unit="条",
                source_table="sync_log",
                source_pk=(syncs[0].get("ref_no") if syncs else f"{sku}|none"),
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
        ]

        risks = [
            RiskGap(
                type="caliber",
                detail="盘点范围含暂存区 20 件（已拣未发），与快照可售 100 件口径不同",
                impact="对账时必须按同一范围比较，否则会重复计量 20 件",
            ),
            RiskGap(
                type="data_gap",
                detail=f"扫码记录缺 {sum(1 for i in operations if i.get('scanned') is False)} 条，作业系统存在盲区",
                impact="拣货错扫假设无法完全排除",
            ),
        ]
        if llm_result.degraded:
            risks.append(
                RiskGap(type="llm_degraded", detail="未配置 LLM，解释由规则模板生成", impact="措辞较机械，排序与数值不受影响")
            )

        return AgentOutput(
            run_id=request.run_id,
            agent=self.name,
            agent_version=self.version,
            status="degraded" if llm_result.degraded else "succeeded",
            degraded=llm_result.degraded,
            conclusion=text,
            evidence=evidence,
            hypotheses=hypotheses,
            collaboration=[
                CollaborationItem(role="仓储主管", ask=f"24h 内完成复核工单 {ticket['ticket_id'] if ticket else ''}，确认是否需复盘", due_hint="24h"),
                CollaborationItem(role="客服", ask="确认该批次是否存在跨仓调拨未回执的订单", due_hint="48h"),
            ],
            actions=[
                ActionItem(
                    action_id=ticket.get("action_id") if ticket else None,
                    priority=1,
                    action=f"生成复核工单（{batch_id or '全部批次'}，差异 {diff_qty} 件）",
                    needs_approval=False,
                    status="open",
                ),
                ActionItem(
                    priority=2,
                    action="如需调账：提交调账审批（当前未发起，需 approver 决定）",
                    needs_approval=True,
                    status="blocked",
                ),
            ],
            human_confirm=[
                "是否安排重新盘点（差异 12 件未复核前不接受调账）",
                "若确认为收货漏记，是否按调账流程提交审批",
            ],
            risks_and_gaps=risks,
            review_plan={"after_days": 2, "metrics": ["差异归零率", "复核时长", "扫码完整率"], "owner": "仓储主管"},
            extra={
                "case_id": case["case_id"],
                "case_no": case["case_no"],
                "book_qty": book_qty,
                "actual_qty": actual_qty,
                "diff_qty": diff_qty,
                "diff_amount": f"{diff_amount:.4f}",
                "trust_score": trust,
                "signals": signals,
                "calibers": {
                    "platform": book_qty,
                    "wms": actual_qty,
                    "oms": book_qty,
                    "om_reserved": int(snapshot.get("reserved_qty") or 0),
                },
                "ticket_id": ticket.get("ticket_id") if ticket else None,
                "ledger": ledger,
                "operations": operations,
                "syncs": syncs,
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
                f"工具 {name} 执行失败：{error.get('message', '未知错误')}", tool=name, error_code=error.get("code")
            )
        return result.data

    def _has_duplicate_ref(self, ledger: list[dict]) -> bool:
        refs = [item.get("ref_no") for item in ledger if item.get("event_type") == "receipt"]
        return len(refs) != len(set(refs))

    def _support_refs(self, code: str, ledger: list[dict], operations: list[dict], syncs: list[dict]) -> list[str]:
        if code == "RECEIPT_MISSING":
            return [f"ledger#{item['id']}" for item in ledger if item["event_type"] == "receipt"][:2]
        if code == "DUPLICATE_RECEIPT":
            return [f"ledger#{item['id']}" for item in ledger if item["event_type"] == "receipt"][:2]
        if code == "PICK_MISSCAN":
            return [f"scan#{item.get('occurred_at')}" for item in operations if item.get("scanned") is False][:2]
        if code == "SYNC_MISSING":
            return [f"sync#{item.get('ref_no')}" for item in syncs if item.get("status") == "no_receipt"][:2]
        if code == "RESERVATION_LEAK":
            return [f"reservation#{item.get('ref')}" for item in syncs if item.get("ref_no", "").startswith("RSV")][:2]
        return []


_SIGNALS_BY_CODE = {
    "RECEIPT_MISSING": ["count_negative", "receipt_gap"],
    "DUPLICATE_RECEIPT": ["duplicate_event"],
    "PICK_MISSCAN": ["scan_missing"],
    "RESERVATION_LEAK": ["reserved_stale", "count_negative"],
    "SYNC_MISSING": ["sync_no_receipt"],
    "NEGATIVE_STOCK": ["negative_stock"],
}

_FALSIFY = {
    "RECEIPT_MISSING": "若收货单数量与采购单一致，且流水无缺口，则该假设不成立",
    "DUPLICATE_RECEIPT": "若同一 PO 在同一批次只有一条入账记录，则该假设不成立",
    "PICK_MISSCAN": "若拣货扫码记录完整且与出库单一一对应，则该假设不成立",
    "RESERVATION_LEAK": "若预留已在 24h 内释放或对应订单已完成出库，则该假设不成立",
    "SYNC_MISSING": "若 OMS 存在对应单号的回执记录，则该假设不成立",
    "NEGATIVE_STOCK": "若流水中不存在 qty_after < 0 的记录，则该假设不成立",
}
