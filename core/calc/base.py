"""计算结果外壳与公式注册表。

CalcResult 的 inputs 必须回填原始入参 —— 这是"数值可复算"的唯一证据。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class CalcResult(BaseModel):
    value: float | int | None
    unit: str
    inputs: dict[str, Any]
    formula_id: str
    formula_version: str = "1.0"
    computed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    steps: list[dict[str, Any]] = Field(default_factory=list)
    parts: dict[str, float | int | str | None] = Field(default_factory=dict)
    note: str | None = None


Registry = dict[str, Callable[..., CalcResult]]

FORMULAS: Registry = {}


def formula(formula_id: str, version: str = "1.0") -> Callable[[Callable[..., CalcResult]], Callable[..., CalcResult]]:
    def _wrap(fn: Callable[..., CalcResult]) -> Callable[..., CalcResult]:
        FORMULAS[f"{formula_id}@{version}"] = fn
        return fn

    return _wrap


class FormulaRegistry:
    """对外暴露只读查询，便于 /meta 与审计展示公式版本。"""

    @staticmethod
    def list() -> list[dict[str, str]]:
        return [{"formula_id": key.split("@")[0], "version": key.split("@")[1]} for key in sorted(FORMULAS)]

    @staticmethod
    def get(formula_id: str, version: str = "1.0") -> Callable[..., CalcResult]:
        key = f"{formula_id}@{version}"
        if key not in FORMULAS:
            raise KeyError(f"未注册公式 {key}")
        return FORMULAS[key]


def ceil_to_step(value: float, step: int) -> int:
    if step <= 0:
        return int(math.ceil(value))
    return int(math.ceil(value / step) * step)
