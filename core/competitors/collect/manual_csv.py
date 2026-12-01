"""`manual_csv`：把人工录入的行包成 RawCapture。

它不是"采集"的替代品，作用是把**现有录入路径接到端口上**。这条路径跑通之后，
将来换 `http_api` 的真实实现时，下游（预校验、落库、指标、报告）一行都不用改。

构造 = 绑定数据源（已由 `core.imports.parse` 解析成 dict 的行），
调用 = 按窗口取数。网络适配器同理：构造绑凭据与参数，调用时去抓。

**不做的事**（每一条都写清理由，免得日后被"顺手"加回来）：
- 不解析 CSV：解码与类型转换在 `core.imports.parse`，那里已经处理了 BOM、GB18030、
  千分位、枚举容忍。再写一遍必然与它长出两种脾气。
- 不换算币种、不去重、不判口径：换算在归一化层，去重在 `service.commit_snapshots`
  （作废后重录同一天是合法操作，采集器自行去重会把这条路堵死）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from core.competitors.collect.base import (
    COLLECTOR_OK,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
)
from core.errors import rule_violation


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _bool(value: Any) -> bool | None:
    """`yes/no` 与真正的布尔都收。

    认不出来的值返回 `None` 而不是 `False`：猜错的方向恰好是"把有视频判成没视频"，
    而缺失的字段在指标里是"样本不足"，看得见；猜错的值是"有数据但是错的"，看不见。
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"yes", "y", "true", "1"}:
        return True
    if text in {"no", "n", "false", "0"}:
        return False
    return None


class ManualCsvCollector:
    """已实现的适配器。无网络依赖，因此 `requires_network=False`。"""

    name = "manual_csv"
    requires_network = False
    # 构造时必须喂已解析的行。定时作业没有文件可传，调度层据此把这个适配器排除掉
    # （否则作业会以"每次都没数据"的形式静默空跑，而不是报一句"这个采集器不能定时用"）。
    needs_input = True

    def __init__(self, rows: Sequence[Mapping[str, Any]] = ()) -> None:
        # 复制一份：调用方后续改自己的 list 不该影响已经绑定好的数据源。
        self._rows: tuple[Mapping[str, Any], ...] = tuple(dict(row) for row in rows)

    def probe(self) -> CollectorHealth:
        return CollectorHealth(
            name=self.name,
            status=COLLECTOR_OK,
            detail=f"人工录入，本批 {len(self._rows)} 行；无外部依赖",
            requires_network=False,
        )

    def collect(self, request: CollectRequest) -> CollectResult:
        matched = [row for row in self._rows if self._matches(row, request)]
        if not matched:
            # 空窗口是**调用方口径问题**，不是外部故障：422 让人去改窗口/文件，
            # 返回空列表则会一路变成"这个竞品没有数据"，把录入问题伪装成市场结论。
            raise rule_violation(
                f"窗口 {request.window_start}–{request.window_end} 内没有 "
                f"{request.target_code}（{request.marketplace}）的观测行",
                rule="COMP-COLLECT-EMPTY-WINDOW",
                target_code=request.target_code,
                marketplace=request.marketplace,
            )

        # 按日期排序：RawCapture 的次序不该依赖 CSV 行的先后，否则同一份文件
        # 换个排序方式重导，落库顺序就变了，而"同一份输入得同一份结果"是幂等的前提。
        matched.sort(key=lambda row: row["capture_date"])

        warnings: list[str] = []
        partial = False
        if len(matched) > request.budget:
            warnings.append(
                f"窗口内 {len(matched)} 行超出预算 {request.budget}，只取前 {request.budget} 行"
            )
            matched = matched[: request.budget]
            partial = True

        return CollectResult(
            source=self.name,
            captures=tuple(self._capture(row) for row in matched),
            warnings=tuple(warnings),
            partial=partial,
        )

    @staticmethod
    def _matches(row: Mapping[str, Any], request: CollectRequest) -> bool:
        if str(row.get("target_code") or "").strip() != request.target_code:
            return False
        if str(row.get("marketplace") or "").strip() != request.marketplace:
            return False
        day = row.get("capture_date")
        if not isinstance(day, date):
            return False
        return request.window_start <= day <= request.window_end

    @classmethod
    def _capture(cls, row: Mapping[str, Any]) -> RawCapture:
        day: date = row["capture_date"]
        return RawCapture(
            capture_date=day,
            # 人工录入没有采集时刻（CSV 里没这一列）。取当天 00:00 UTC 而不是 now()：
            # now() 会让同一份文件重跑得到不同结果，幂等测试与复算都会失效。
            # 真实的导入时刻记在 `comp_snapshot.imported_at`，两者不是一回事。
            captured_at=datetime.combine(day, time(0, 0), tzinfo=UTC),
            price=Decimal(str(row["price"])),
            # 原样透传，不 `.upper()`：币种写法是数据问题，由预校验按 COMP-CURRENCY 拒绝，
            # 采集器替人纠错会让"为什么库里出现两种写法"永远查不清。
            currency=str(row.get("currency") or "").strip(),
            review_count=_int(row.get("review_count")),
            rating=None if row.get("rating") is None else Decimal(str(row["rating"])),
            bsr=_int(row.get("bsr")),
            image_count=_int(row.get("image_count")),
            has_video=_bool(row.get("has_video")),
            has_aplus=_bool(row.get("has_aplus")),
            title=_text(row.get("title")),
            title_len=_int(row.get("title_len")),
            note=_text(row.get("note")),
            raw_ref=None,
        )
