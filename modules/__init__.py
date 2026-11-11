"""业务模块总装。`apps/api/main.py` 只 import 这里一次。

新增模块 = 新增目录 + 在本文件加一行 import + 调用它的 register()。
不允许修改 core/**（扩展性验收：`git diff core/` 必须为 0 行）。
"""

from __future__ import annotations

from modules import (
    _example_inbound_forecast,
    aging_disposition,
    discrepancy,
    inventory_risk,
    profit_attribution,
    returns_grading,
    sales_diagnosis,
)

MODULES = [
    inventory_risk,
    discrepancy,
    aging_disposition,
    returns_grading,
    # 财务域的第一个 Agent：只读，出归因与核查建议，不碰账
    profit_attribution,
    # 运营域的第一个 Agent：只读，出排除结论与核查建议，不动商品与价格
    sales_diagnosis,
    _example_inbound_forecast,
]


def register_all() -> None:
    for module in MODULES:
        module.register()


register_all()
