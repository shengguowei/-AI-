"""A4 退货回仓质检分流工具注册（8 个）。"""

from __future__ import annotations

from core.tools import calc as calc_tools
from core.tools import query as query_tools
from core.tools.action import create_qc_task, propose_return_grading, request_write_back
from core.tools.rag import search_policy
from core.tools.registry import register_tool
from core.tools.spec import ToolSpec

AGENT = "returns_grading"


def register() -> None:
    register_tool(ToolSpec(name="get_return_case", type="query", domain="returns", handler=query_tools.get_return_case, description="退货三态与明细", agent=AGENT))
    register_tool(ToolSpec(name="get_return_reason_text", type="query", domain="returns", handler=query_tools.get_return_reason_text, description="脱敏原因文本", agent=AGENT))
    register_tool(
        ToolSpec(
            name="analyze_return_image",
            type="multimodal",
            domain="returns",
            handler=query_tools.analyze_return_image,
            timeout_ms=2000,
            description="外观图像辅助分（MVP 为 mock，可插拔）",
            agent=AGENT,
        )
    )
    register_tool(ToolSpec(name="search_grading_rules", type="rag", domain="returns", handler=search_policy, timeout_ms=1500, description="分级规则检索（版本化）", agent=AGENT))
    register_tool(ToolSpec(name="calc_disposition_value", type="calc", domain="returns", handler=calc_tools.tool_disposition_value, timeout_ms=300, description="单件净回收", agent=AGENT))
    register_tool(
        ToolSpec(
            name="propose_grading",
            type="action",
            domain="returns",
            handler=propose_return_grading,
            read_only=False,
            requires_approval=False,
            write_scope="return_case",
            description="写入分级建议（不切状态）",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="create_qc_task",
            type="action",
            domain="returns",
            handler=create_qc_task,
            read_only=False,
            requires_approval=False,
            write_scope="qc_task",
            description="创建质检任务",
            agent=AGENT,
        )
    )
    register_tool(
        ToolSpec(
            name="write_back_sellable",
            type="action",
            domain="returns",
            handler=request_write_back,
            read_only=False,
            requires_approval=True,
            write_scope="action_request",
            description="回写可售（必须 qc_status=passed + 审批）",
            agent=AGENT,
        )
    )
