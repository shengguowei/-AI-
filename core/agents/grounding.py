"""数字落地校验（numeric grounding）。

项目的核心承诺是「数值不由模型产出」——但这只保证了**结构化字段**里的数字来自计算，
模型写的**那段结论文字**里仍然可以编数字，而人最容易信的恰恰是这句话。

业界做法（grounded generation / attribution）是：生成之后回头核对每个数字有没有出处，
对不上的就丢掉或重写。这里做同一件事，只是把"出处"收缩得很窄——**输入 JSON 里出现过的数**：

- 结论里出现的数字，必须在本次运行的输入事实里出现过；
- 没有出处的数字一律判定为"编的"，整段回落规则模板（degraded=true），
  并把违规数字写进 risks_and_gaps，让人一眼看到"模型想编什么"。

刻意不做的两件事：
1. 不做四则运算推断（比如模型写 "300 − 125 = 175" 里的 175 也算编的）。
   宁可回落到模板，也不放行一个我们没算过的数字。
2. 不改写文本（把 175 替换成正确值）——改写会让读者以为模型本来就算对了。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

# 带小数或整数的数字；前后不允许紧邻字母/数字，避免把 SKU-A1 里的 1 抓出来
_NUMBER = re.compile(r"(?<![\w.\-])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![\w\-])")
# 收集「出处」时允许带负号：payload 常把净损益存成 "-292.8000"，
# 上面的 _NUMBER 故意不认前导减号（否则会从日期里撕出碎片），
# 但这样一来负数事实就整个进不了允许集合。
_SIGNED_NUMBER = re.compile(r"(?<![\w.])(-?\d{1,3}(?:,\d{3})+|-?\d+(?:\.\d+)?)(?![\w\-])")
# 日期、时间、单号：这些不是"结论里的业务数字"，不该参与核对
_SKIP_TOKENS = [
    re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?"),
    re.compile(r"\d{4}年\d{1,2}月\d{1,2}日"),
    re.compile(r"\b[A-Z]{2,6}-[A-Z0-9\-]{2,}\b"),  # RMA-2026-0088 / ACT-0001 / SKU-A
]


@dataclass
class GroundingReport:
    checked: int = 0
    unsupported: list[str] = field(default_factory=list)
    skipped: int = 0

    @property
    def ok(self) -> bool:
        return not self.unsupported

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "unsupported": self.unsupported,
            "skipped": self.skipped,
            "ok": self.ok,
        }

    def summary(self) -> str:
        return "、".join(self.unsupported[:5])


def _walk_numbers(node: Any, out: set[Decimal]) -> None:
    if isinstance(node, bool):
        return
    if isinstance(node, int | float | Decimal):
        try:
            value = Decimal(str(node))
        except InvalidOperation:  # pragma: no cover - 理论不可达
            return
        out.add(value.normalize())
        # 负数的绝对值也算有出处。净回收/净损益为负时 payload 存 -292.8000，
        # 模型叙述常写成「成本 292.8」或用 Unicode 减号（−292.8）分隔，导致
        # 符号对不上而被判成编造。符号是方向不是新数值，不该整段回落。
        out.add(abs(value).normalize())
        # 百分比写法：payload 里是 0.25，文字里可能写 25%
        out.add((value * 100).normalize())
        out.add((value / 100).normalize())
        return
    if isinstance(node, str):
        # 字符串里嵌的数字也算有出处（比如 "13 天" 这类预先拼好的文案）
        for raw in _SIGNED_NUMBER.findall(_scrub(node)):
            value = _to_decimal(raw)
            if value is not None:
                out.add(value.normalize())
                out.add(abs(value).normalize())
        return
    if isinstance(node, dict):
        for item in node.values():
            _walk_numbers(item, out)
        return
    if isinstance(node, list | tuple | set):
        for item in node:
            _walk_numbers(item, out)


def _scrub(text: str) -> str:
    for pattern in _SKIP_TOKENS:
        text = pattern.sub(" ", text)
    return text


def _to_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:  # pragma: no cover
        return None


def allowed_numbers(payload: Any) -> set[Decimal]:
    """把输入事实里出现过的所有数字收集成一个集合。"""
    out: set[Decimal] = set()
    _walk_numbers(payload, out)
    return out


def audit_text(text: str, payload: Any) -> GroundingReport:
    """核对一段文字里的数字是否都能在输入事实里找到出处。"""
    allowed = allowed_numbers(payload)
    report = GroundingReport()
    scrubbed = _scrub(text or "")
    for raw in _NUMBER.findall(scrubbed):
        value = _to_decimal(raw)
        if value is None:  # pragma: no cover
            continue
        report.checked += 1
        if value.normalize() in allowed:
            continue
        report.unsupported.append(raw)
    return report


def audit_output_texts(output: Any, payload: Any) -> GroundingReport:
    """核对输出里所有"给人看"的文字：结论、动作描述、证据主张。

    数字都在 delta 里说清楚：同一句里出现两次只记一次。
    """
    texts: list[str] = [getattr(output, "conclusion", "") or ""]
    for action in getattr(output, "actions", []) or []:
        texts.append(getattr(action, "action", "") or "")
    for item in getattr(output, "evidence", []) or []:
        texts.append(getattr(item, "claim", "") or "")
    for item in getattr(output, "human_confirm", []) or []:
        texts.append(str(item))
    merged = GroundingReport()
    for text in texts:
        report = audit_text(text, payload)
        merged.checked += report.checked
        for raw in report.unsupported:
            if raw not in merged.unsupported:
                merged.unsupported.append(raw)
    return merged


def grounding_hint(payload: Any, *, limit: int = 40) -> str:
    """给模型的一段前置说明：这次允许引用哪些数字。

    超长清单不往提示词里塞（token 不划算），只强调纪律；短清单直接列出来，
    模型照着写基本不会触发回落。
    """
    values = sorted(allowed_numbers(payload))
    if not values:
        return "只能引用事实数据中出现的数字，不得自行计算或估算。"
    rendered = [_render(value) for value in values]
    if len(rendered) > limit:
        return "只能引用事实数据中出现的数字，不得自行计算或估算（数据里的数字很多，不要新造）。"
    return (
        "可引用的数字只有这些，不要新造、不要做四则运算："
        + "、".join(rendered)
        + "。日期与单号里的数字不受此限。"
    )


def _render(value: Decimal) -> str:
    """300.0 显示成 300，0.2500 显示成 0.25。"""
    normalized = value.normalize()
    if normalized == normalized.to_integral_value():
        return str(int(normalized))
    return format(normalized, "f")
