"""A3 库龄与去库存工具注册（10 个）。"""

from __future__ import annotations

from core.tools import calc as calc_tools
from core.tools import query as query_tools
from core.tools.action import draft_disposition_action, draft_transfer_request
from core.tools.rag import search_policy
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "aging_disposition"


def register() -> None:
    register_tool(ToolSpec(name="get_batch_aging", type="query", domain="aging", handler=query_tools.get_batch_aging, description="批次级库龄与金额（双口径）", agent=AGENT))
    register_tool(ToolSpec(name="get_sellable_status", type="query", domain="aging", handler=query_tools.get_sellable_status, description="可售/不可售分解", agent=AGENT))
    register_tool(ToolSpec(name="get_demand_signal", type="query", domain="aging", handler=query_tools.get_demand_signal, description="需求速度与趋势", agent=AGENT))
    register_tool(ToolSpec(name="get_listing_status", type="query", domain="aging", handler=query_tools.get_listing_status, description="Listing 与变体状态", agent=AGENT))
    register_tool(ToolSpec(name="get_return_reasons", type="query", domain="aging", handler=query_tools.get_return_reasons, description="退货原因分布（脱敏）", agent=AGENT))
    register_tool(ToolSpec(name="calc_aging_buckets", type="calc", domain="aging", handler=calc_tools.tool_aging_buckets, timeout_ms=500, description="库龄分桶与四量", agent=AGENT))
    register_tool(ToolSpec(name="calc_holding_cost", type="calc", domain="aging", handler=calc_tools.tool_holding_cost, timeout_ms=300, description="持有成本（向下取整到 10）", agent=AGENT))
    register_tool(ToolSpec(name="simulate_disposition", type="calc", domain="aging", handler=calc_tools.tool_disposition_compare, timeout_ms=600, description="处置方案净回收比较", agent=AGENT))
    register_tool(ToolSpec(name="search_disposition_policy", type="rag", domain="aging", handler=search_policy, timeout_ms=1500, description="处置制度检索", agent=AGENT))
    register_tool(
        ToolSpec(
            name="draft_action_ticket",
            type="action",
            domain="aging",
            handler=draft_disposition_action,
            read_only=False,
            requires_approval=True,
            write_scope="action_request",
            description="生成处置草稿（调拨/折扣/移除），需审批",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="draft_transfer_request",
            type="action",
            domain="aging",
            handler=draft_transfer_request,
            read_only=False,
            requires_approval=True,
            write_scope="action_request",
            description="生成调拨草稿（继承计龄）",
            agent=AGENT,
        )
    )
