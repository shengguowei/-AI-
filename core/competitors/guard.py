"""结论门禁：四条规则，全部在报告**落库之前**跑。

为什么门禁写在代码里而不是写进 prompt：prompt 是"请求模型别说错"，门禁是
"说错了进不去库"。前者靠概率，后者靠断言，而这份模块的整个价值就在于后者。

四条规则的严厉程度不同，这个差异是刻意的：

- G1 证据完备 / G2 指标可依 / G4 措辞可证 —— **降级**。缺证据的结论不是废纸，
  它是"假设"，标注清楚后仍有参考价值，而随手丢弃会让人误以为没有这个结论。
- G3 数字有据 —— **硬失败**。一个编造的数字比一句空话危险得多：空话不会被执行，
  数字会。所以它直接 422，整份报告不落库。

`confidence` 由本模块计算，**不采信 claim 自称的值**。否则门禁就变成一句自我声明。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from core.competitors.metrics import STATUS_OK, MetricResult
from core.errors import rule_violation

CONFIDENCE_VERIFIED = "verified"
CONFIDENCE_HYPOTHESIS = "hypothesis"

BLOCK_NO_EVIDENCE = "no-evidence"
BLOCK_METRIC_INSUFFICIENT = "metric-insufficient"
BLOCK_UNVERIFIED_WORDING = "unverified-wording"

# 出现这些词时，一句话从"结论"变成"传闻"。命中即降级，不看出处多权威——
# 门禁无法核实传闻真假，只能拒绝把它标成已核实。
UNVERIFIED_WORDS: tuple[str, ...] = (
    "据悉",
    "据称",
    "据了解",
    "据说",
    "传闻",
    "听说",
    "网传",
    "可能",
    "或许",
    "预计",
    "或将",
    "有望",
    "推测",
)

# 前面的 `(?<![\d.\-])` 是为了不吃进负号与小数碎片：`2026-11-01` 里
# `-11`、`-01` 都长得像负数，会被当成"编造的数字"把报告误杀。
_NUMBER = re.compile(r"(?<![\d.\-])-?\d+(?:\.\d+)?%?")
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_EVIDENCE = re.compile(r"^[a-z_]+:\S+$")

# 日期与序数不是结论数字，但它们长得和结论数字一样。先整段剔除再抽取，
# 比"事后豁免"可靠：豁免只能按数值猜，剔除是按语法定的。
# 刻意不豁免"天/周"以外的量词——"降价 20 美元"必须被校验，"第 3 天"不必。
_DATE_LIKE = re.compile(
    r"\d{4}\s*[-/年.]\s*\d{1,2}(?:\s*[-/月.]\s*\d{1,2})?"  # 2026-11-30 / 2026 年 11 月
    r"|\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?"  # 11 月 / 11 月 30 日
    r"|\d{1,2}\s*[日号]"  # 30 日
    r"|第\s*\d+\s*[天周次]"  # 第 3 天
)


@dataclass(frozen=True)
class GuardStats:
    claims: int
    verified: int

    @property
    def hypothesis(self) -> int:
        return self.claims - self.verified

    @property
    def verified_ratio(self) -> float:
        return round(self.verified / self.claims, 4) if self.claims else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "claims": self.claims,
            "verified": self.verified,
            "hypothesis": self.hypothesis,
            "verified_ratio": self.verified_ratio,
        }


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # 指标里的比率是 round 过的 float，直接 Decimal(float) 会带二进制尾巴
        return Decimal(str(round(value, 6)))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            return None
    return None


def _collect_numbers(node: Any, out: set[Decimal]) -> None:
    if isinstance(node, dict):
        for item in node.values():
            _collect_numbers(item, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_numbers(item, out)
    else:
        number = _as_decimal(node)
        if number is not None:
            out.add(number)


def number_pool(metric_results: Iterable[MetricResult]) -> set[Decimal]:
    """可引用数字池 = 全部 `ok` 指标 `value` 里的每一个数。

    刻意收全量而不是只收 claim 自报的那几个指标：G2 已经就"引用了一个算不出来的
    指标"做降级，这里再收紧一次会把两个规则的边界搅在一起，最后谁都解释不清。
    门禁要回答的是"这个数字是不是来自本地数据"，不是"它是不是来自你自己点名的那张表"。
    """
    pool: set[Decimal] = set()
    for result in metric_results:
        if result.status == STATUS_OK:
            _collect_numbers(result.value, pool)
    return pool


def _grounded(token: str, pool: set[Decimal]) -> bool:
    percent = token.endswith("%")
    raw = token[:-1] if percent else token
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return False
    if not percent and _YEAR.match(raw):
        # 年份不是结论。放行它，代价是"2026%"这种荒谬表述可能漏网——
        # 概率极低，而误杀"2026 年 11 月"会天天发生。
        return True

    # 容差由 **claim 自己的小数位数** 决定，而不是给一个相对误差：
    # 真值 10.005% 写成"10.0%"是人在四舍五入，必须放行；写成"37%"是编造，必须拒绝。
    # 给固定容差会两头不讨好——放宽到能容纳舍入，就必然放过 37%。
    digits = len(raw.split(".")[1]) if "." in raw else 0
    quantum = Decimal(1).scaleb(-digits - (2 if percent else 0))
    scaled = number / 100 if percent else number
    try:
        scaled = scaled.quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return False

    for value in pool:
        try:
            if scaled == value.quantize(quantum, rounding=ROUND_HALF_UP):
                return True
        except (InvalidOperation, ValueError):
            continue
    # 不做绝对值兜底：`gap=-0.10` 写成"高出 10.0%"必须被拒，
    # 否则门禁只管数字大小、不管方向，而方向错了结论就是反的。
    return False


def ungrounded_numbers(text: str, pool: set[Decimal]) -> list[str]:
    stripped = _DATE_LIKE.sub(" ", text)
    return [token for token in _NUMBER.findall(stripped) if not _grounded(token, pool)]


def unverified_words(text: str) -> list[str]:
    return [word for word in UNVERIFIED_WORDS if word in text]


def guard_claims(
    claims: Sequence[dict[str, Any]],
    metric_results: Iterable[MetricResult],
    known_evidence: set[str] | None = None,
    extra_numbers: Iterable[Any] = (),
) -> tuple[list[dict[str, Any]], GuardStats]:
    """按 G3 → G1/G2/G4 的顺序处理每一条 claim。

    `known_evidence` 传窗口内真实存在的 `snapshot:<id>` 集合；传 None 时只校验格式，
    留给不查库的单元测试用。

    `extra_numbers` 是报告级事实（如 `coverage.ok=4`）。模板句里"5 项指标中 4 项可用"
    并不是编造，但它不在任何指标 `value` 里，不显式传进来就会被 G3 误杀。
    """
    results = {result.key: result for result in metric_results}
    pool = number_pool(results.values())
    _collect_numbers(list(extra_numbers), pool)

    guarded: list[dict[str, Any]] = []
    for claim in claims:
        text = str(claim.get("text") or "")
        metric_keys = tuple(str(key) for key in (claim.get("metric_keys") or ()))
        evidence_ids = tuple(str(item) for item in (claim.get("evidence_ids") or ()))

        # G3 先跑：它决定整份报告能不能存在，其余规则只决定这一条怎么标注。
        offending = ungrounded_numbers(text, pool)
        if offending:
            raise rule_violation(
                "结论里出现了指标算不出来的数字，报告拒绝生成",
                rule="COMP-UNGROUNDED-NUMBER",
                offending=offending[:10],
                claim_text=text[:120],
            )

        reason: str | None = None

        bad_evidence = [item for item in evidence_ids if not _EVIDENCE.match(item)]
        missing_evidence = (
            [item for item in evidence_ids if known_evidence is not None and item not in known_evidence]
            if known_evidence is not None
            else []
        )
        if not evidence_ids or bad_evidence or missing_evidence:
            reason = BLOCK_NO_EVIDENCE
        elif any(key not in results or results[key].status != STATUS_OK for key in metric_keys):
            reason = BLOCK_METRIC_INSUFFICIENT
        elif unverified_words(text):
            reason = BLOCK_UNVERIFIED_WORDING

        guarded.append(
            {
                **{key: value for key, value in claim.items() if key != "confidence"},
                "metric_keys": list(metric_keys),
                "evidence_ids": list(evidence_ids),
                "confidence": CONFIDENCE_HYPOTHESIS if reason else CONFIDENCE_VERIFIED,
                "blocked_reason": reason,
            }
        )

    stats = GuardStats(
        claims=len(guarded),
        verified=sum(1 for item in guarded if item["confidence"] == CONFIDENCE_VERIFIED),
    )
    return guarded, stats
