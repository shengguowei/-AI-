"""业务模块总装。`apps/api/main.py` 只 import 这里一次。

新增模块 = 新增目录 + 在本文件加一行 import + 调用它的 register()。
不允许修改 core/**（扩展性验收：`git diff core/` 必须为 0 行）。
"""

from __future__ import annotations

from modules import _example_inbound_forecast, aging_disposition, discrepancy, inventory_risk, returns_grading

MODULES = [
    inventory_risk,
    discrepancy,
    aging_disposition,
    returns_grading,
    _example_inbound_forecast,
]


def register_all() -> None:
    for module in MODULES:
        module.register()


register_all()
