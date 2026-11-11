"""A5 利润归因工具注册（6 个，全部只读）。

**这个模块刻意没有任何 action 类工具。** 不是"暂时没加"，是设计：
财务 Agent 一旦能付款、能调账，它每一次数字出错都要用真金白银买单。
归因的价值在于把五个 tab 里的数拼成一句人话，不在于替人操作。
所以白名单里只有 query 与 calc，写动作在结构上就不可能发生。
"""

from __future__ import annotations

from core.tools import finance as finance_tools
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "profit_attribution"


def register() -> None:
    register_tool(
        ToolSpec(
            name="get_profit_books",
            type="query",
            domain="finance",
            handler=finance_tools.get_profit_books,
            description="最近 N 个月损益账簿（含完整性、关账状态）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="calc_profit_attribution",
            type="calc",
            domain="finance",
            handler=finance_tools.calc_profit_attribution,
            timeout_ms=800,
            description="两期净利差异的六因素精确拆解（残差恒为 0）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_channel_contribution",
            type="query",
            domain="finance",
            handler=finance_tools.get_channel_contribution,
            description="按渠道拆净利变化，含新开/停掉的店",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_rate_bridge",
            type="calc",
            domain="finance",
            handler=finance_tools.get_rate_bridge,
            timeout_ms=500,
            description="五项费率对比（pp），金额不可比时看这个",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_expense_composition",
            type="query",
            domain="finance",
            handler=finance_tools.get_expense_composition,
            description="费用按科目对比，含新增科目",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="get_period_state",
            type="query",
            domain="finance",
            handler=finance_tools.get_period_state,
            description="期间关账状态（判断结论能否对上已定版报表）",
            agent=AGENT,
        )
    )
