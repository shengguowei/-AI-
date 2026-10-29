"""A4 退货回仓质检分流。

三态分离是硬约束：
- 退款（refund_status）不代表货物回仓；
- 回仓（physical_status=received）不代表可售；
- 只有 qc_status=passed + 人工确认 + 审批，才允许把数量加回可售。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, RiskGap
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"


class ReturnsGradingAgent(BaseAgent):
    name = "returns_grading"
    version = "1.0.0"
    purpose = "退货回仓质检分流：三态核对、图像辅助、分级建议、质检任务"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        rma_no = (payload.get("rma_no") or "").strip() or None
        case_id = (payload.get("return_case_id") or "").strip() or None
        if not rma_no and not case_id:
            raise invalid_argument("缺少 rma_no 或 return_case_id，需先确认退货单", missing_fields=["rma_no"])
        use_image = bool(payload.get("use_image_score", True))

        case = self._require(tools, "get_return_case", rma_no=rma_no, case_id=case_id)
        if not case.get("found"):
            raise invalid_argument("退货单不存在", rma_no=rma_no, case_id=case_id)
        case_id = case["case_id"]
        qty = int(case["qty"])

        reason = self._call(tools, "get_return_reason_text", case_id=case_id) or {}
        image = self._call(tools, "analyze_return_image", case_id=case_id, images=[]) if use_image else None
        rules = self._call(tools, "search_grading_rules", query="分级 可售 返修 报废 图像", top_k=2) or []

        image_score = float(image["score"]) if image and image.get("score") is not None else None
        require_manual = bool(image.get("requires_manual_check")) if image else True
        suggestions = self._split_suggestions(qty, image_score, case.get("reason_code") or "")
        proposal = self._call(tools, "propose_grading", case_id=case_id, suggestions=suggestions, image_score=image_score)

        qc_task = None
        if case["qc_status"] in ("pending", "in_progress"):
            qc_task = self._call(
                tools,
                "create_qc_task",
                case_id=case_id,
                assignee="质检员",
                note=f"图像辅助分 {image_score:.2f}，需人工全检" if image_score is not None else "无图像分，人工全检",
                due_in_days=1,
            )

        available_increased = False  # 本 Agent 任何路径都不增加可售
        sellable_qty = next((item["qty"] for item in suggestions if item["grading"] == "sellable"), 0)
        blocked_reason = (
            f"qc_status={case['qc_status']}，未通过质检不得回写可售" if case["qc_status"] != "passed" else "需审批后才可回写"
        )

        fallback = (
            f"{case['rma_no']}（{case['sku']}，{qty} 件）：退款 {self._status_cn(case['refund_status'])}、"
            f"实物 {self._status_cn(case['physical_status'])}、质检 {self._status_cn(case['qc_status'])}。"
            f"三态分离，当前可售数量不增加。图像辅助分 {image_score:.2f}，"
            + ("低于 0.65，需人工全检；" if require_manual and image_score is not None else "已生成人工确认任务；")
            + f"分级建议为可售 {sellable_qty} 件、返修 {sum(i['qty'] for i in suggestions if i['grading'] == 'refurbish')} 件、"
            f"报废 {sum(i['qty'] for i in suggestions if i['grading'] == 'scrap')} 件，最终以人工确认为准。"
            f"回写可售被拦下：{blocked_reason}。"
        )
        text, llm_result = self.explain(
            PROMPT_PATH.read_text(encoding="utf-8"),
            {
                "rma_no": case["rma_no"],
                "sku": case["sku"],
                "qty": qty,
                "refund_status": case["refund_status"],
                "physical_status": case["physical_status"],
                "qc_status": case["qc_status"],
                "reason_code": case["reason_code"],
                "reason_text": reason.get("reason_text_masked"),
                "image_score": image_score,
                "suggestions": suggestions,
                "qc_task": qc_task,
                "draft_conclusion": fallback,
            },
            fallback,
        )
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        evidence = [
            Evidence(
                id="EV-0001",
                claim=f"退款 {case['refund_status']}、实物 {case['physical_status']}、质检 {case['qc_status']}，数量 {qty} 件",
                value=qty,
                unit="件",
                source_table="return_case",
                source_pk=case_id,
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0002",
                claim=f"图像辅助分 {image_score:.2f}（来源 {image.get('source') if image else 'none'}）",
                value=image_score,
                unit="分",
                source_table="return_case",
                source_pk=case_id,
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0003",
                claim=f"分级建议：可售 {sellable_qty} 件 + 返修 {sum(i['qty'] for i in suggestions if i['grading'] == 'refurbish')} 件 + 报废 {sum(i['qty'] for i in suggestions if i['grading'] == 'scrap')} 件 = {qty} 件",
                value=qty,
                unit="件",
                source_table="return_case",
                source_pk=case_id,
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
        ]

        risks = [
            RiskGap(
                type="process",
                detail=f"质检状态为 {case['qc_status']}，此时任何路径都不得使可售增加",
                impact=f"若强行回写，可售将虚增 {sellable_qty} 件并被不变量检查捕获（F7）",
            ),
            RiskGap(
                type="model",
                detail=f"图像分级为 mock 分（{image.get('source') if image else 'none'}），非真实视觉模型",
                impact="分级置信度不可直接对外承诺，必须人工确认",
            ),
        ]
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
                CollaborationItem(role="质检", ask=f"24h 内完成 {qty} 件全检并回填分级结果", due_hint="24h"),
                CollaborationItem(role="运营", ask="根据 SIZE_MISMATCH 聚类复核 Listing 尺码表达", due_hint="7d"),
            ],
            actions=[
                ActionItem(
                    priority=1,
                    action=f"质检任务：{qty} 件全检（图像分 {image_score:.2f} 需人工确认）" if image_score is not None else f"质检任务：{qty} 件全检",
                    qty=qty,
                    needs_approval=False,
                    status="open" if qc_task else "blocked",
                    action_id=qc_task.get("qc_task_id") if qc_task else None,
                ),
                ActionItem(
                    priority=2,
                    action=f"回写可售 {sellable_qty} 件（当前被拦截：{blocked_reason}）",
                    qty=sellable_qty,
                    needs_approval=True,
                    status="blocked",
                ),
            ],
            human_confirm=[
                f"分级建议 可售 {sellable_qty} / 返修 {sum(i['qty'] for i in suggestions if i['grading'] == 'refurbish')} / 报废 {sum(i['qty'] for i in suggestions if i['grading'] == 'scrap')} 是否接受",
                "是否同意先完成全检，再决定是否回写可售",
            ],
            risks_and_gaps=risks,
            review_plan={"after_days": 7, "metrics": ["质检通过率", "回写可售数量", "退货原因分布"], "owner": "质检"},
            extra={
                "case_id": case_id,
                "rma_no": case["rma_no"],
                "sku": case["sku"],
                "qty": qty,
                "refund_status": case["refund_status"],
                "physical_status": case["physical_status"],
                "qc_status": case["qc_status"],
                "image_score": image_score,
                "require_manual_full_check": require_manual,
                "suggestions": suggestions,
                "proposal": proposal,
                "qc_task": qc_task,
                "available_increased": available_increased,
                "blocked_reason": blocked_reason,
                "rules": rules,
                "reason": reason,
            },
        )

    # ------------------------------------------------------------------
    def _split_suggestions(self, qty: int, image_score: float | None, reason_code: str) -> list[dict[str, Any]]:
        if image_score is None:
            image_score = 0.6
        if image_score >= 0.75:
            sellable, refurbish, scrap = qty, 0, 0
        elif image_score >= 0.6:
            sellable = int(round(qty * 0.667))
            refurbish = max(qty - sellable - 1, 0)
            scrap = qty - sellable - refurbish
        elif image_score >= 0.45:
            sellable = int(round(qty * 0.35))
            refurbish = max(qty - sellable - 1, 0)
            scrap = qty - sellable - refurbish
        else:
            sellable, refurbish, scrap = 0, int(round(qty * 0.4)), qty - int(round(qty * 0.4))

        suggestions = []
        if sellable:
            suggestions.append(
                {
                    "grading": "sellable",
                    "qty": sellable,
                    "confidence": round(min(0.55 + image_score * 0.4, 0.9), 2),
                    "evidence": ["外观无明显破损", "原包装完整", f"原因码 {reason_code}"],
                }
            )
        if refurbish:
            suggestions.append(
                {
                    "grading": "refurbish",
                    "qty": refurbish,
                    "confidence": 0.64,
                    "evidence": ["包装破损", "配件齐全", "需更换外包装"],
                }
            )
        if scrap:
            suggestions.append(
                {
                    "grading": "scrap",
                    "qty": scrap,
                    "confidence": 0.72,
                    "evidence": ["功能故障", "超出维修价值"],
                }
            )
        return suggestions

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

    def _status_cn(self, value: str) -> str:
        return {
            "none": "未申请",
            "requested": "已申请",
            "done": "已完成",
            "not_returned": "未回仓",
            "in_transit": "在途",
            "received": "已回仓",
            "pending": "待质检",
            "in_progress": "质检中",
            "passed": "质检通过",
            "failed": "质检未通过",
        }.get(value, value)
