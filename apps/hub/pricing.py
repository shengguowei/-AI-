"""单价与成本估算。

为什么不 import `core.agents.pricing`：中台要能独立部署，主系统改一次定价表不该
让中台跟着发版；反过来，中台的价格覆盖（`hub_pricing` 表 / `HUB_PRICING_JSON`）
也不该影响主系统的成本口径。两张表、两个来源，各自可解释。

单位一律 USD / 1M tokens。三级来源：override（表或环境变量）→ table（内置）→ default。
`source` 必须跟着成本一起落库：估算的钱和账单的钱不是一回事。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable

DEFAULT_PRICE: tuple[float, float] = (0.30, 1.20)

# 按前缀匹配，长前缀优先。只保证量级正确，精确口径用 hub_pricing 覆盖。
BUILTIN: tuple[tuple[str, tuple[float, float]], ...] = (
    ("deepseek-reasoner", (0.55, 2.19)),
    ("deepseek-chat", (0.27, 1.10)),
    ("gpt-4o-mini", (0.15, 0.60)),
    ("gpt-4o", (2.50, 10.00)),
    ("gpt-4.1-mini", (0.40, 1.60)),
    ("qwen-max", (1.60, 6.40)),
    ("qwen-plus", (0.40, 1.20)),
    ("qwen-turbo", (0.05, 0.20)),
    ("glm-4-flash", (0.00, 0.00)),
    ("glm-4", (0.50, 0.50)),
    ("doubao", (0.11, 0.22)),
    ("claude-3-5-sonnet", (3.00, 15.00)),
    ("claude-3-5-haiku", (0.80, 4.00)),
)


class Pricing:
    def __init__(self, overrides: Iterable[dict] = ()) -> None:
        self._overrides: dict[str, tuple[float, float]] = {}
        for row in overrides:
            try:
                self._overrides[row["model_prefix"]] = (
                    float(row["input_usd_per_m"]),
                    float(row["output_usd_per_m"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
        for model, price in _env_overrides().items():
            self._overrides[model] = price

    def reload(self, overrides: Iterable[dict] = ()) -> None:
        """重建覆盖表。

        控制台改价后必须立刻生效：价格是"钱"的口径，让运维为了改一个单价
        去重启网关，等于把"改价"这件事变成一次发版——而重启会中断在途请求。
        重建而不是增量合并：表只有几十行，增量合并还要处理"删掉的价格怎么办"。
        """
        self.__init__(overrides)  # noqa: PLC2801 - 逻辑只在 __init__ 一处，重复一遍必然漂移

    def price_of(self, model: str | None) -> tuple[tuple[float, float], str]:
        name = (model or "").strip()
        if not name or name in {"null", "none"}:
            return (0.0, 0.0), "none"
        if name in self._overrides:
            return self._overrides[name], "override"
        for prefix, price in BUILTIN:
            if name.startswith(prefix):
                return price, "table"
        return DEFAULT_PRICE, "default"

    def cost(self, model: str | None, tokens_in: int, tokens_out: int) -> tuple[float, str]:
        (price_in, price_out), source = self.price_of(model)
        usd = (tokens_in / 1_000_000) * price_in + (tokens_out / 1_000_000) * price_out
        return round(usd, 6), source


def _env_overrides() -> dict[str, tuple[float, float]]:
    raw = os.getenv("HUB_PRICING_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for key, value in data.items():
        try:
            if isinstance(value, dict):
                out[str(key)] = (float(value.get("in", DEFAULT_PRICE[0])), float(value.get("out", DEFAULT_PRICE[1])))
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                out[str(key)] = (float(value[0]), float(value[1]))
        except (TypeError, ValueError):
            continue
    return out
