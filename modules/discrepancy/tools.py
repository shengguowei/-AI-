"""A2 账实差异工具注册（9 个）。"""

from __future__ import annotations

from core.tools import calc as calc_tools
from core.tools import query as query_tools
from core.tools.action import create_review_ticket, save_discrepancy_case
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "discrepancy"


def register() -> None:
    register_tool(ToolSpec(name="get_stock_snapshot", type="query", domain="inventory", handler=query_tools.get_stock_snapshot, description="账面与三口径库存", agent=AGENT))
    register_tool(ToolSpec(name="get_ledger_events", type="query", domain="inventory", handler=query_tools.get_ledger_events, description="窗口内库存流水（正序）", agent=AGENT))
    register_tool(ToolSpec(name="get_operation_logs", type="query", domain="inventory", handler=query_tools.get_operation_logs, description="扫码/拣货作业记录", agent=AGENT))
    register_tool(ToolSpec(name="get_sync_logs", type="query", domain="inventory", handler=query_tools.get_sync_logs, description="系统间同步与回执", agent=AGENT))
    register_tool(ToolSpec(name="get_count_result", type="query", domain="inventory", handler=query_tools.get_count_result, description="盘点结果明细", agent=AGENT))
    register_tool(ToolSpec(name="calc_diff_matrix", type="calc", domain="discrepancy", handler=calc_tools.tool_diff_matrix, timeout_ms=500, description="差异数量与金额", agent=AGENT))
    register_tool(ToolSpec(name="score_hypotheses", type="calc", domain="discrepancy", handler=calc_tools.tool_score_hypotheses, timeout_ms=500, description="假设打分与排序（唯一来源）", agent=AGENT))
    register_tool(
        ToolSpec(
            name="save_discrepancy_case",
            type="action",
            domain="discrepancy",
            handler=save_discrepancy_case,
            read_only=False,
            requires_approval=False,
            write_scope="discrepancy_case",
            description="落差异案件与假设（不调账）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="create_review_ticket",
            type="action",
            domain="discrepancy",
            handler=create_review_ticket,
            read_only=False,
            requires_approval=False,
            write_scope="task_ticket",
            description="生成复核/盘点工单（不调账）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="draft_count_task",
            type="action",
            domain="discrepancy",
            handler=create_review_ticket,
            read_only=False,
            requires_approval=False,
            write_scope="task_ticket",
            description="生成盘点任务",
            agent=AGENT,
        )
    )
