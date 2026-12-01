"""`keepa_api`：把第三方价格历史接口取回来的时间序列，切成逐日观测。

数据源已经把"某天的价格、排名、星级、评论数"整理成阶梯序列，所以这里只做三件事——
按窗口前向填充、把没观测到的留成 `None`、把错误翻成端口错误码。真去抓页面的实现
不该长这样，也不该默认开启。

三条必须钉住的取舍：

1. **前向填充，绝不插值。** 价格是阶梯函数：一个点一直有效到下一个点，所以"某天多少钱"
   取当天最后一个点。把相邻两点平均会造出一个从没出现过的价格，而这类错在报表上看
   不出来（数字很合理），只会让"11 月 15 日降到 26.9 元"变成一段虚构的历史。
2. **`value` 为 `null` 就是当日无报价（断货）**，那一天不产出 capture。价格是必填字段，
   拿上一个价或 0 补上等于把断货记成"照常在卖"，交叉弹性与价格战识别全跟着错。
3. **接口只有"最近 N 天"，没有起止日期**，所以窗口越靠过去要的天数越多；超过上限
   （3650 天）直接 422 让人改口径，不悄悄截断——截断出来的半份数据会被当成完整市场。

`probe()` 刻意不发请求：它挂在健康检查上，一次探活打一枪第三方配额是最容易被忽略的
浪费。真实连通性由第一次 `collect()` 回答。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from core.competitors.collect.base import (
    COLLECTOR_OK,
    COLLECTOR_UNCONFIGURED,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
)
from core.config import get_settings
from core.errors import (
    collect_auth,
    collect_blocked,
    collect_parse,
    collect_rate_limited,
    rule_violation,
)

# 站点 → 接口的 domain 参数。**不认识就不猜**：退回 com 会把日本站的价格记成美元，
# 这种错误在库里看不出来，只会让"这个市场真便宜"变成一条假结论。
MARKETPLACE_DOMAINS = {
    "US": "com",
    "CA": "ca",
    "MX": "mx",
    "BR": "com.br",
    "GB": "co.uk",
    "DE": "de",
    "FR": "fr",
    "IT": "it",
    "ES": "es",
    "NL": "nl",
    "SE": "se",
    "PL": "pl",
    "TR": "tr",
    "JP": "jp",
    "AU": "com.au",
    "IN": "in",
    "AE": "ae",
    "SG": "sg",
}

# 只在数据源没给 `unit` 时兜底。仍然要过端口那关（大写三字母），所以这里全大写。
MARKETPLACE_CURRENCIES = {
    "US": "USD",
    "CA": "CAD",
    "MX": "MXN",
    "BR": "BRL",
    "GB": "GBP",
    "DE": "EUR",
    "FR": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "NL": "EUR",
    "SE": "SEK",
    "PL": "PLN",
    "TR": "TRY",
    "JP": "JPY",
    "AU": "AUD",
    "IN": "INR",
    "AE": "AED",
    "SG": "SGD",
}

# 只要这四条：价格、排名、星级、评论数。枚举是实测出来的——评论数叫 `COUNT_REVIEWS`，
# 写成 `COUNT` 数据源会拒（不是静默少一条），所以固定成常量并让它被用例钉住。
DATA_TYPES = ("NEW", "SALES", "RATING", "COUNT_REVIEWS")

# 接口 days 参数的上限。
MAX_HISTORY_DAYS = 3650

# 降采样会吃掉中间的变价，所以按"每天两个点"要；上限与接口的 maxPointsPerSeries 对齐。
POINTS_PER_DAY = 2
MAX_POINTS = 1000

Fetcher = Callable[[Mapping[str, Any]], Mapping[str, Any]]


def _timestamp(value: Any) -> datetime | None:
    """ISO 时间（带 Z 或带偏移）→ UTC 时间。认不出来返回 None，不抛。"""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _points(series: Any) -> list[tuple[datetime, Any]]:
    """把一条序列压成"按时间排序的点"，无效点（没日期）直接丢掉。"""
    if not isinstance(series, Mapping):
        return []
    raw = series.get("points")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    points: list[tuple[datetime, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        ts = _timestamp(item.get("date"))
        if ts is None:
            continue
        points.append((ts, item.get("value")))
    points.sort(key=lambda pair: pair[0])
    return points


def _at(points: Sequence[tuple[datetime, Any]], moment: datetime) -> tuple[datetime, Any] | None:
    """阶梯取点：返回最后一个"不晚于 moment"的点。

    两个点落在同一天是常见情况（同一天改过两次价），`bisect_right` 正好取到最后一
    个——"当天收盘时的价"才是那一天该记的价。
    """
    index = bisect_right([pair[0] for pair in points], moment)
    if index == 0:
        return None
    return points[index - 1]


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return None


def _unit(series: Any) -> str:
    if not isinstance(series, Mapping):
        return ""
    unit = series.get("unit")
    return str(unit).strip() if unit else ""


def _currency(series: Any, marketplace: str) -> str | None:
    """先认数据源给的 `unit`，认不出来才用站点兜底。

    价格单位（USD）与排名单位（count/rank）共用这个字段，所以必须校验形状：
    把 "count/rank" 当币种写进库，端口那关会拒（形状不对），但拒在落库前更好。
    """
    unit = _unit(series)
    if len(unit) == 3 and unit.isalpha() and unit.isupper():
        return unit
    return MARKETPLACE_CURRENCIES.get(marketplace.strip().upper())


def _unwrap(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """兼容两种信封：`{"data": {...}}` 与直接返回负载。

    网关会在外面包一层（还带 credits 之类），直连时没有。两边都认，是因为
    "换一个部署地址就取不到数"这种故障最容易在上线当天才发现。
    """
    inner = raw.get("data")
    return inner if isinstance(inner, Mapping) else raw


def _snippet(response: Any, limit: int = 200) -> str:
    try:
        text = response.text or ""
    except Exception:  # noqa: BLE001 - 取不到正文不该盖掉真正的错误
        return ""
    text = " ".join(text.split())
    return text[:limit]


def _retry_after_ms(response: Any) -> int | None:
    raw = response.headers.get("Retry-After") if hasattr(response, "headers") else None
    if not raw:
        return None
    try:
        return int(float(raw) * 1000)
    except (TypeError, ValueError):
        return None


class KeepaApiCollector:
    """价格历史接口的适配器。构造可注入依赖，测试全程离线。"""

    name = "keepa_api"
    requires_network = True

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout_s: float | None = None,
        fetcher: Fetcher | None = None,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._base_url_arg = base_url
        self._token_arg = token
        self._timeout_arg = timeout_s
        self._fetcher = fetcher
        self._today = today

    # ------------------------------------------------------------------
    # 配置延迟读取：`probe_all()` 每次新建实例，但测试里 `override_settings` 之后
    # 再构造才拿得到新值。延迟读让"先构造、后改配置"也不会抱着旧凭据不放。
    @property
    def base_url(self) -> str:
        if self._base_url_arg is not None:
            return self._base_url_arg.rstrip("/")
        return (get_settings().competitor_keepa_base_url or "").rstrip("/")

    @property
    def token(self) -> str:
        if self._token_arg is not None:
            return self._token_arg
        return get_settings().competitor_keepa_token or ""

    @property
    def timeout_s(self) -> float:
        if self._timeout_arg is not None:
            return float(self._timeout_arg)
        return float(get_settings().competitor_keepa_timeout_s)

    def _today_date(self) -> date:
        provider = self._today
        return provider() if provider is not None else datetime.now(UTC).date()

    def _missing_config(self) -> list[str]:
        pairs = (
            ("COMPETITOR_KEEPA_BASE_URL", self.base_url),
            ("COMPETITOR_KEEPA_TOKEN", self.token),
        )
        return [name for name, value in pairs if not value]

    # ------------------------------------------------------------------
    def probe(self) -> CollectorHealth:
        missing = self._missing_config()
        if missing:
            return CollectorHealth(
                name=self.name,
                status=COLLECTOR_UNCONFIGURED,
                detail=f"缺少 {' / '.join(missing)}",
                requires_network=True,
            )
        return CollectorHealth(
            name=self.name,
            status=COLLECTOR_OK,
            detail=f"已指向 {self.base_url}；探活不发请求，连通性由首次取数回答",
            requires_network=True,
        )

    def collect(self, request: CollectRequest) -> CollectResult:
        missing = self._missing_config()
        if missing:
            # 归到 AUTH 而不是新造一个码：处置动作相同（补凭据后重跑），
            # 而且详情里直接点名缺哪个环境变量，不用去翻日志。
            raise collect_auth(self.name, f"未配置 {' / '.join(missing)}")

        span = (request.window_end - request.window_start).days + 1
        # 接口只认"最近 N 天"，窗口起点决定了要回溯多少天。
        days_param = (self._today_date() - request.window_start).days + 1
        if days_param > MAX_HISTORY_DAYS:
            raise rule_violation(
                f"窗口起点 {request.window_start} 距今 {days_param} 天，超出数据源的 "
                f"{MAX_HISTORY_DAYS} 天上限；请缩短窗口，或改用人工导入补历史",
                rule="COMP-COLLECT-WINDOW-TOO-OLD",
                target_code=request.target_code,
                marketplace=request.marketplace,
            )

        body = {
            "asin": request.target_code,
            "domain": MARKETPLACE_DOMAINS.get(request.marketplace.strip().upper(), ""),
            "dataTypes": list(DATA_TYPES),
            "days": max(days_param, 1),
            "maxPointsPerSeries": min(MAX_POINTS, max(span * POINTS_PER_DAY, 30)),
        }
        if not body["domain"]:
            raise rule_violation(
                f"不认识的站点 {request.marketplace!r}：不下发请求。请先在 "
                "core/competitors/collect/keepa_api.py 的 MARKETPLACE_DOMAINS 里登记",
                rule="COMP-COLLECT-UNKNOWN-MARKETPLACE",
                target_code=request.target_code,
                marketplace=request.marketplace,
            )

        payload = _unwrap(self._fetch(body))
        series = payload.get("series")
        if not isinstance(series, Mapping):
            raise collect_parse(self.name, "响应里没有 series 对象；可能是数据源的错误信封")

        price_points = _points(series.get("NEW"))
        currency = _currency(series.get("NEW"), request.marketplace)
        title = payload.get("title")
        title_text = str(title).strip() if isinstance(title, str) and title.strip() else None

        warnings: list[str] = []
        partial = False

        absent = [name for name in ("SALES", "RATING", "COUNT_REVIEWS") if not _points(series.get(name))]
        if absent:
            # 整条序列缺席也算"部分"：库里的行会缺 BSR/星级/评论数，报告必须知道
            # 这份观测不完整，否则覆盖率与增长率会按"有数据"来算。
            warnings.append("数据源未返回 " + "、".join(absent) + " 序列，对应字段留空（不是 0）")
            partial = True

        rating_points = _points(series.get("RATING"))
        bsr_points = _points(series.get("SALES"))
        review_points = _points(series.get("COUNT_REVIEWS"))

        days = [request.window_start + timedelta(days=offset) for offset in range(span)]
        if len(days) > request.budget:
            # 时间序列取最近的：日报是滑动窗口，缺昨天比缺一个月前更疼。
            # 人工 CSV 按行序取前 N 行，两者刻意不同，理由写在各自的模块里。
            days = days[-request.budget :]
            warnings.append(f"窗口 {span} 天超出预算 {request.budget}，只取最近 {request.budget} 天")
            partial = True

        captures: list[RawCapture] = []
        no_price = 0
        for day in days:
            cutoff = datetime.combine(day, time(23, 59, 59, 999999), tzinfo=UTC)
            price_point = _at(price_points, cutoff)
            price = _decimal(price_point[1]) if price_point else None
            if price is None or price <= 0 or currency is None:
                no_price += 1
                continue
            ratings = _at(rating_points, cutoff)
            ranks = _at(bsr_points, cutoff)
            reviews = _at(review_points, cutoff)
            captures.append(
                RawCapture(
                    capture_date=day,
                    # 观测时刻取当天 00:00 UTC，与 manual_csv 一致：同一次取数重跑必须
                    # 得到逐字段相同的结果，否则幂等与复算都失效。真实抓取时刻在
                    # `comp_snapshot.imported_at`，价格生效时刻写在 note 里。
                    captured_at=datetime.combine(day, time(0, 0), tzinfo=UTC),
                    price=price,
                    currency=currency,
                    review_count=_int(reviews[1]) if reviews else None,
                    rating=_decimal(ratings[1]) if ratings else None,
                    bsr=_int(ranks[1]) if ranks else None,
                    # 这三项这个接口不给，留 None。图片数/视频/A+ 要另开端点，
                    # 混进来会让"每次采集都打三个接口"，那是作业层该决定的事。
                    image_count=None,
                    has_video=None,
                    has_aplus=None,
                    title=title_text,
                    title_len=len(title_text) if title_text else None,
                    note=f"价格自 {price_point[0]:%Y-%m-%d %H:%M} UTC 起生效",
                    raw_ref=f"keepa_api:{payload.get('requestId')}" if payload.get("requestId") else None,
                )
            )

        if no_price:
            warnings.append(f"{no_price} 天无报价（断货或数据源缺口），未写入快照")
            partial = True

        if not captures:
            # 与 manual_csv 用同一条规则：这是"口径/覆盖"问题，不是外部故障，
            # 所以 422 让人改窗口或换目标；返回空列表会一路变成"这个竞品没有数据"。
            raise rule_violation(
                f"窗口 {request.window_start}–{request.window_end} 内没有 "
                f"{request.target_code}（{request.marketplace}）的报价",
                rule="COMP-COLLECT-EMPTY-WINDOW",
                target_code=request.target_code,
                marketplace=request.marketplace,
                warnings=list(warnings),
            )

        return CollectResult(
            source=self.name,
            captures=tuple(captures),
            warnings=tuple(warnings),
            partial=partial,
        )

    # ------------------------------------------------------------------
    def _fetch(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """唯一一次网络调用。错误按"调用方该做什么"分类，不按 HTTP 状态码分类。"""
        if self._fetcher is not None:
            return self._fetcher(body)

        url = f"{self.base_url}/v2/keepa/get-price-history"
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        try:
            response = httpx.post(url, json=dict(body), headers=headers, timeout=self.timeout_s)
        except httpx.TimeoutException as exc:
            # 超时与封禁的处置动作相同：退避后重试，不要改参数。
            raise collect_blocked(self.name, f"请求超时（{self.timeout_s}s）：{exc}") from exc
        except httpx.HTTPError as exc:
            raise collect_blocked(self.name, f"连接失败：{type(exc).__name__}: {exc}") from exc

        status = response.status_code
        if status == 429:
            raise collect_rate_limited(self.name, _retry_after_ms(response))
        if status in (401, 403):
            raise collect_auth(self.name, f"HTTP {status}：{_snippet(response)}")
        if status >= 500:
            raise collect_blocked(self.name, f"上游 HTTP {status}：{_snippet(response)}")
        if status >= 400:
            raise collect_parse(self.name, f"HTTP {status}：{_snippet(response)}")
        try:
            raw = response.json()
        except ValueError as exc:
            raise collect_parse(self.name, f"响应不是 JSON：{_snippet(response)}") from exc
        if not isinstance(raw, Mapping):
            raise collect_parse(self.name, "响应顶层不是对象")
        return raw
