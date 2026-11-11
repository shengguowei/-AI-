"""库存写操作：四量原语 + 盘/调/报三类单据。

`core/imports/opening.py` 只负责"把一批货首次灌进系统"，本包负责之后的一切变动。
两者共用同一条约束：批次剩余量 = 四量分段之和（I1），快照 = 批次推导值（I2）。
"""

from core.inventory import stock_docs, stock_ops

__all__ = ["stock_docs", "stock_ops"]
