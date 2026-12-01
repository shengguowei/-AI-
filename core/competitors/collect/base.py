"""采集器端口：一套形状，没有一次网络调用。

**为什么接口先于实现**：采集的难点是 ToS、封号与法务，不是 HTTP。接口定下来之后，
将来是官方 API、第三方数据源还是人工外包录入，对计算层是同一件事；反过来，
实现先进来，接口就一定会被实现迁就（"反正这块数据拿不到，字段就省了吧"）。

三条硬约束，由 `collect_checked()` 统一校验，12 条契约测试逐条验证：

1. 缺字段必须是 `None`，不能是 0 / 空串——"没观测到星级"与"星级 0"是两件事，
   后者会让"评分下降"这种结论凭空出现；
2. 采集器只搬运：不换算币种、不去重、不算指标——那些在下游，且要单独验收；
3. 全失败必须抛错，不能返回空列表——"没抓到"与"确实没有"是两件事，
   前者应该重试，后者应该改口径。

三者的共同点：**采集器的输出要不要得，只能由契约判断，不能由调用方猜**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from core.errors import collect_contract

# 探活状态。刻意只有三种：ok 能用 / unconfigured 没配凭据 / degraded 能跑但降级。
# 不设 error：探活失败要说清"缺什么"，只说 error 等于让人自己去翻日志。
COLLECTOR_OK = "ok"
COLLECTOR_UNCONFIGURED = "unconfigured"
COLLECTOR_DEGRADED = "degraded"

# 单次请求最多收几条。默认 60 按"一只竞品两个月的日报"给；上限 2000 与
# core.imports.MAX_ROWS 对齐——人工文件一次最多 2000 行，端口不该比入口更紧。
DEFAULT_BUDGET = 60
MIN_BUDGET = 1
MAX_BUDGET = 2000

# 币种只认大写三字母 ISO-4217 形状。**不在这里做大小写修正**：
# 修正是归一化层的职责，采集器替人做决定，会让"为什么这条是 USD 那条是 usd"永远查不清。
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")

ARTIFACT_KINDS = ("screenshot", "html", "json")


@dataclass(frozen=True)
class CollectorHealth:
    """探活结果。给部署侧与运维看的，不参与任何计算。"""

    name: str
    status: str
    detail: str = ""
    requires_network: bool = False

    @property
    def usable(self) -> bool:
        return self.status == COLLECTOR_OK


@dataclass(frozen=True)
class CollectRequest:
    """一次取数请求 = 一只竞品 + 一个窗口。

    为什么带 `target_code`（业务编码）而不只带 `target_id`：首次导入时库里还没有这只
    竞品，`target_id` 是落库时才生成的。所以 `target_id` 可空，自然键必填——网络适配器
    要的也一直是 ASIN 这类编码，不是我们的内部主键。

    `idempotency_key` 由调用方按"同一份输入"生成（导入路径用文件摘要），
    适配器不得掺入时间戳/随机数：同一个键重跑必须得到逐字节相同的结果。
    """

    target_code: str
    marketplace: str
    window_start: date
    window_end: date
    idempotency_key: str
    target_id: str | None = None
    budget: int = DEFAULT_BUDGET

    def __post_init__(self) -> None:
        if self.window_end < self.window_start:
            raise ValueError("采集窗口的结束日早于开始日")
        if not (MIN_BUDGET <= self.budget <= MAX_BUDGET):
            raise ValueError(f"budget 必须在 {MIN_BUDGET}–{MAX_BUDGET} 之间，当前 {self.budget}")


@dataclass(frozen=True)
class RawCapture:
    """一次观测的原始形状，字段与 `comp_snapshot` 一一对应。

    没有的字段一律 `None`——包括"评论数为 0"这种看似合理的补零：0 条评论与
    "这个平台不给评论数"在增长曲线上完全不同。
    """

    capture_date: date
    captured_at: datetime
    price: Decimal
    currency: str
    review_count: int | None = None
    rating: Decimal | None = None
    bsr: int | None = None
    image_count: int | None = None
    has_video: bool | None = None
    has_aplus: bool | None = None
    # 原文标题。人工 CSV 只给字符数，网络适配器通常是全文；两个都留，谁也不猜谁。
    title: str | None = None
    title_len: int | None = None
    note: str | None = None
    # 产物引用（截图 / 原始 JSON 在对象存储里的位置）。人工录入没有产物字节，为 None。
    raw_ref: str | None = None


@dataclass(frozen=True)
class CollectArtifact:
    """采集产物（截图、原始响应）。存引用不存字节：库里放二进制，备份就会失控。"""

    kind: str
    storage_ref: str
    sha256: str
    captured_at: datetime


@dataclass(frozen=True)
class CollectResult:
    """一次取数的结果。`partial` 是重点："抓到 8 天、缺 2 天"必须能表达。"""

    source: str
    captures: tuple[RawCapture, ...] = ()
    artifacts: tuple[CollectArtifact, ...] = ()
    warnings: tuple[str, ...] = field(default_factory=tuple)
    partial: bool = False


@runtime_checkable
class Collector(Protocol):
    """采集器端口。实现方只负责"把外部世界变成 RawCapture"，不碰任何计算。

    `name` 会落到 `comp_snapshot.source`，所以它同时是配置里的开关名与数据里的来源名——
    一个标识串两处用，才不会出现"配置写 http_api、数据记 api_v2"这种对不上的情况。

    可选属性 `needs_input = True` 表示"必须有外部输入才能工作"（人工上传的 CSV 就是）。
    定时作业没有文件可传，所以要靠它把这类适配器挡住——用 `hasattr` 读，
    声明在协议里会让 `isinstance` 对所有没写这个属性的实现返回 False。
    """

    name: str
    requires_network: bool

    def probe(self) -> CollectorHealth: ...

    def collect(self, request: CollectRequest) -> CollectResult: ...


def collect_checked(collector: Collector, request: CollectRequest) -> CollectResult:
    """调用适配器并校验契约。**唯一**被认可的调用方式。

    直接调 `collector.collect()` 也能跑，但那样契约就只是口头约定；这里多包一层，
    把"适配器返回了不该返回的东西"变成 500 而不是让它悄悄流进指标。
    """
    result = collector.collect(request)
    problems = contract_problems(collector, request, result)
    if problems:
        raise collect_contract(collector.name, problems)
    return result


def contract_problems(
    collector: Collector, request: CollectRequest, result: CollectResult
) -> list[str]:
    """契约校验，返回人话描述的问题清单（空列表 = 合格）。

    校验只覆盖"端口该保证的事"：来源署名、窗口、币种形状、非空、预算、产物引用。
    业务口径（星级 0–5、币种是否支持、日期是否未来）在 `service.preflight_rows`——
    那两层的区别很重要：这里判的是"适配器有没有守规矩"，那里判的是"这批数据能不能用"。
    """
    problems: list[str] = []
    if result.source != collector.name:
        problems.append(f"source 应为 {collector.name!r}，实际 {result.source!r}")
    if not result.captures:
        problems.append("captures 为空：全失败必须抛错，不能返回空列表")
    if len(result.captures) > request.budget:
        problems.append(f"返回 {len(result.captures)} 条，超出预算 {request.budget}")
    if result.partial and not result.warnings:
        problems.append("partial=True 却没有 warnings：调用方无从知道缺了什么")

    for index, capture in enumerate(result.captures):
        where = f"captures[{index}]"
        if not (request.window_start <= capture.capture_date <= request.window_end):
            problems.append(
                f"{where}.capture_date {capture.capture_date} 不在窗口 "
                f"{request.window_start}–{request.window_end} 内"
            )
        if capture.captured_at.date() < capture.capture_date:
            problems.append(f"{where}.captured_at 早于被观测的那一天")
        if not CURRENCY_PATTERN.match(capture.currency or ""):
            problems.append(f"{where}.currency 必须是大写三字母，实际 {capture.currency!r}")
        if capture.price is None or capture.price <= 0:
            problems.append(f"{where}.price 必须为正数，实际 {capture.price!r}")
        for name in ("review_count", "bsr", "image_count", "title_len"):
            value = getattr(capture, name)
            if value is not None and value < 0:
                problems.append(f"{where}.{name} 不能为负，实际 {value}")

    for index, artifact in enumerate(result.artifacts):
        where = f"artifacts[{index}]"
        if not (artifact.sha256 and artifact.storage_ref):
            problems.append(f"{where} 必须同时带 sha256 与 storage_ref，否则无法复核")
        if artifact.kind not in ARTIFACT_KINDS:
            problems.append(f"{where}.kind 只能是 {', '.join(ARTIFACT_KINDS)}，实际 {artifact.kind!r}")
    return problems
