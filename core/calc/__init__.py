"""计算服务。纯函数，不碰数据库、不调 LLM，可单测、可复算。"""

from core.calc.aging import calc_aging_buckets, calc_holding_cost
from core.calc.balance import BalanceResult, InboundEvent, simulate_daily_balance
from core.calc.base import CalcResult, FormulaRegistry, formula
from core.calc.coverage import calc_coverage_days, calc_days_of_supply
from core.calc.diff import calc_diff_matrix, score_hypotheses
from core.calc.netreq import calc_net_requirement
from core.calc.recovery import calc_disposition_value, simulate_disposition
from core.calc.sales import (
    ExclusionItem,
    ExclusionTable,
    PromoObserved,
    WindowCompare,
    WindowStat,
    exclusion_table,
    promotion_uplift,
    window_compare,
)
from core.calc.sourcing import (
    CompareResult,
    Constraints,
    OptionResult,
    SourcingOption,
    compare_sourcing_options,
)

__all__ = [
    "BalanceResult",
    "CalcResult",
    "CompareResult",
    "Constraints",
    "ExclusionItem",
    "ExclusionTable",
    "FormulaRegistry",
    "InboundEvent",
    "OptionResult",
    "PromoObserved",
    "SourcingOption",
    "WindowCompare",
    "WindowStat",
    "calc_aging_buckets",
    "calc_coverage_days",
    "calc_days_of_supply",
    "calc_diff_matrix",
    "calc_disposition_value",
    "calc_holding_cost",
    "calc_net_requirement",
    "compare_sourcing_options",
    "exclusion_table",
    "formula",
    "promotion_uplift",
    "score_hypotheses",
    "simulate_daily_balance",
    "simulate_disposition",
    "window_compare",
]
