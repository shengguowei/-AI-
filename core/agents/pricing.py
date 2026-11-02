"""模型定价与成本估算。

为什么要有这一层：成本不进运行记录，成本治理就只能是事后对账。单次运行的成本
必须能回答三个问题——这次花了多少、花的合理吗、换模型能省多少。

单价单位一律 **USD / 1M tokens**（行业标准口径），避免"每千 token"和"每百万 token"
混用导致算错三个数量级。

定价来源三级：
1. `LLM_PRICING_JSON` 环境变量（最准，接供应商账单）；
2. 内置表（按模型名前缀匹配，覆盖常用国产与海外模型）；
3. 未知模型用 `DEFAULT_PRICE` 并在结果里标 `source=default`。

标 source 是刻意的：估出来的成本和账单算出来的成本不是一回事，混淆两者会让
"本月 AI 花了多少钱"变成一个谁都不敢负责的数字。
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from functools import lru_cache
from typing import Any

# (USD/1M input tokens, USD/1M output tokens)
DEFAULT_PRICE: tuple[float, float] = (0.30, 1.20)

# 按模型名前缀匹配，长前缀优先。价格随供应商调整会变，这里只保证量级正确，
# 精确口径必须通过 LLM_PRICING_JSON 覆盖。
_PRICE_TABLE: list[tuple[str, tuple[float, float]]] = [
    ("deepseek-chat", (0.27, 1.10)),
    ("deepseek-reasoner", (0.55, 2.19)),
    ("gpt-4o-mini", (0.15, 0.60)),
    ("gpt-4o", (2.50, 10.00)),
    ("gpt-4.1-mini", (0.40, 1.60)),
    ("qwen-plus", (0.40, 1.20)),
    ("qwen-max", (1.60, 6.40)),
    ("qwen-turbo", (0.05, 0.20)),
    ("glm-4", (0.50, 0.50)),
    ("glm-4-flash", (0.00, 0.00)),
    ("doubao", (0.11, 0.22)),
    ("claude-3-5-haiku", (0.80, 4.00)),
    ("claude-3-5-sonnet", (3.00, 15.00)),
]


def _override_table() -> dict[str, tuple[float, float]]:
    raw = os.getenv("LLM_PRICING_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 配置写坏了不能让调用链挂掉：退化成内置表，成本精度下降但不中断业务
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out[str(key)] = (float(value.get("in", DEFAULT_PRICE[0])), float(value.get("out", DEFAULT_PRICE[1])))
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            out[str(key)] = (float(value[0]), float(value[1]))
    return out


@lru_cache(maxsize=1)
def _cached_override() -> dict[str, tuple[float, float]]:
    return _override_table()


def price_of(model: str | None) -> tuple[tuple[float, float], str]:
    """返回 ((in_usd_per_m, out_usd_per_m), source)。source: override / table / default。"""
    name = (model or "").strip()
    if not name or name == "null":
        return ((0.0, 0.0), "none")
    override = _cached_override()
    if name in override:
        return (override[name], "override")
    for prefix, price in _PRICE_TABLE:
        if name.startswith(prefix):
            return (price, "table")
    return (DEFAULT_PRICE, "default")


def estimate_cost(model: str | None, tokens_in: int, tokens_out: int) -> dict[str, Any]:
    """估算一次调用成本。返回金额、单价与来源，便于前端标注"这是估算值"。"""
    (price_in, price_out), source = price_of(model)
    tin, tout = max(int(tokens_in or 0), 0), max(int(tokens_out or 0), 0)
    cost = Decimal(str(price_in)) * Decimal(tin) / Decimal("1000000") + Decimal(str(price_out)) * Decimal(tout) / Decimal("1000000")
    return {
        "model": model or "null",
        "tokens_in": tin,
        "tokens_out": tout,
        "price_in_per_m": f"{price_in:.4f}",
        "price_out_per_m": f"{price_out:.4f}",
        "cost_usd": str(cost.quantize(Decimal("0.000001"))),
        "cost_source": source,
    }


def pricing_table() -> list[dict[str, Any]]:
    """治理页用：当前生效的定价表（含覆盖项与来源）。"""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for model, price in sorted(_cached_override().items()):
        seen.add(model)
        rows.append({"model": model, "in": price[0], "out": price[1], "source": "override"})
    for prefix, price in _PRICE_TABLE:
        if prefix in seen:
            continue
        rows.append({"model": prefix, "in": price[0], "out": price[1], "source": "table"})
    rows.append({"model": "*（未登记模型）", "in": DEFAULT_PRICE[0], "out": DEFAULT_PRICE[1], "source": "default"})
    return rows
