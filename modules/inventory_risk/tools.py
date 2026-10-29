"""A1 补货与库存风险工具注册（11 个）。"""

from __future__ import annotations

from core.tools import calc as calc_tools
from core.tools import query as query_tools
from core.tools.action import draft_purchase_request
from core.tools.rag import search_policy
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "inventory_risk"


def register() -> None:
    register_tool(
        ToolSpec(
            name="get_inventory_position",
            type="query",
            domain="inventory",
            handler=query_tools.get_inventory_position,
            description="读取最新快照的可售/预留/不可售/在途",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_sales_velocity",
            type="query",
            domain="inventory",
            handler=query_tools.get_sales_velocity,
            description="窗口化日均销量（必须返回窗口与样本天数）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_inbound_orders",
            type="query",
            domain="inbound",
            handler=query_tools.get_inbound_orders,
            description="在途采购行，只认 expected_sellable_date",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_supplier_leadtime",
            type="query",
            domain="replenishment",
            handler=query_tools.get_supplier_leadtime,
            description="供应商交期与 MOQ，缺失时 quality_flag=missing",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_promotion_plan",
            type="query",
            domain="replenishment",
            handler=query_tools.get_promotion_plan,
            description="未来促销计划（无数据返回空数组，不猜）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="calc_coverage_days",
            type="calc",
            domain="replenishment",
            handler=calc_tools.tool_coverage_days,
            timeout_ms=500,
            description="覆盖天数 = 可售 ÷ 日均",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="calc_net_requirement",
            type="calc",
            domain="replenishment",
            handler=calc_tools.tool_net_requirement,
            timeout_ms=500,
            description="净需求与箱规取整（保护期内到货才可抵扣）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="simulate_daily_balance",
            type="calc",
            domain="replenishment",
            handler=calc_tools.tool_simulate_balance,
            timeout_ms=800,
            description="逐日净库存推演 B(t)，返回首次缺口日与缺口量",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="compare_sourcing_options",
            type="calc",
            domain="replenishment",
            handler=calc_tools.tool_compare_sourcing,
            timeout_ms=800,
            description="方案对比与约束求解，不可行必须返回冲突项",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="search_replenishment_policy",
            type="rag",
            domain="replenishment",
            handler=search_policy,
            timeout_ms=1500,
            description="制度检索（返回版本与段落）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="draft_purchase_request",
            type="action",
            domain="replenishment",
            handler=draft_purchase_request,
            read_only=False,
            requires_approval=True,
            write_scope="action_request",
            description="生成采购草稿（不自动下单）",
            agent=AGENT,
        )
    )
