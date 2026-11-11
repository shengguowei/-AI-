"""A6 模块入口。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy
from core.agents.registry import register_agent
from modules.sales_diagnosis.agent import SalesDiagnosisAgent
from modules.sales_diagnosis.tools import register as register_tools

TOOL_NAMES = [
    "list_sku_sales",
    "get_sales_window",
    "get_promotion_state",
    "get_listing_price_state",
    "get_stock_movement",
    "get_refund_window",
    "calc_sales_diagnosis",
]

META = AgentMeta(
    name="sales_diagnosis",
    version="1.0.0",
    purpose="销量变化诊断：窗口对比、逐项排除、剩余无法解释的部分（只读，不动商品与价格）",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: SalesDiagnosisAgent(llm),
    enabled=True,
    phase="MVP",
    # 面板挂在「Listing」页（前端路由 p24 的 listing tab），不单开一页：
    # 诊断回答的是"这一行的销量为什么长这样"，离开商品列表就没有锚点。
    page="p24",
    prompt_version="v1",
    # 没有写动作，所以不需要审批链上的 hitl_policy。
    # 留空列表是刻意的：将来真有人给它加改价或改状态的动作，这里必须先补策略才能上线。
    hitl_policy=[],
    failure_policy=FailurePolicy(timeout_ms=8000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
