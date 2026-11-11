"""A6 销量变化诊断工具注册（7 个，全部只读）。

**这个模块刻意没有任何 action 类工具。** 没有改价、没有上下架、没有调库存。
运营 Agent 判断错一次，代价不是一条记录，是一条链接的流量与权重，
而这两样恢复起来要几周——比财务改错一个数更难挽回。

`get_stock_movement` 虽然是 query，但它刻意**不返回缺货天数**：
数据结构支撑不了那个结论，工具层就不该提供一个能算出假数的手柄。
"""

from __future__ import annotations

from core.tools import sales as sales_tools
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "sales_diagnosis"


def register() -> None:
    register_tool(
        ToolSpec(
            name="list_sku_sales",
            type="query",
            domain="ops",
            handler=sales_tools.list_sku_sales,
            description="全部 SKU 的窗口销量对比（用于挑出最该看的那个）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_sales_window",
            type="query",
            domain="ops",
            handler=sales_tools.get_sales_window,
            description="单 SKU 逐日销量与两个窗口的日均对比",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_promotion_state",
            type="query",
            domain="ops",
            handler=sales_tools.get_promotion_state,
            description="促销计划与实测倍数（含逐日 uplift、衰减率）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_listing_price_state",
            type="query",
            domain="ops",
            handler=sales_tools.get_listing_price_state,
            description="Listing 状态、现价与调价单是否真的落地",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_stock_movement",
            type="query",
            domain="ops",
            handler=sales_tools.get_stock_movement,
            description="期内出入库事件（明确不反推缺货天数）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_refund_window",
            type="query",
            domain="ops",
            handler=sales_tools.get_refund_window,
            description="两窗口的订单量与退款率（口碑旁证）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="calc_sales_diagnosis",
            type="calc",
            domain="ops",
            handler=sales_tools.calc_sales_diagnosis,
            timeout_ms=800,
            description="综合诊断：窗口变化 + 逐项排除 + 剩余无法解释的部分",
            agent=AGENT,
        )
    )
