"""`keepa_api` 适配器：用一只真实商品的真实响应当夹具，全程离线。

夹具 `fixtures/keepa/price_history_owala_30d.json` 是 2026-12-01 从数据源取回的原始
响应（只删了 MCP 层的 credits 字段）。用它而不是手搓假数据，是因为手搓的假数据一定
会长成"我以为接口的样子"——真实的坑（同一天两次变价、评论数一次跳 7709、第一条
价格点早于窗口起点）只有真数据里才有。

这些用例回答三个问题：
1. 阶梯前向填充对不对（不插值、同日取最后一个点）；
2. 缺的东西有没有留成 `None`（而不是 0，也不是上一个价）；
3. 出错时给的是不是"调用方能据以行动"的错误码。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.competitors.collect import registry
from core.competitors.collect.base import CollectRequest
from core.competitors.collect.keepa_api import DATA_TYPES, KeepaApiCollector
from core.config import Settings, get_settings, override_settings
from core.errors import ApiError

FIXTURE = Path(__file__).parent / "fixtures" / "keepa" / "price_history_owala_30d.json"
ASIN = "B085DV8T75"
WINDOW_START = date(2026, 11, 1)
WINDOW_END = date(2026, 11, 30)
TODAY = date(2026, 12, 1)


def _payload() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _request(**overrides: Any) -> CollectRequest:
    base: dict[str, Any] = {
        "target_code": ASIN,
        "marketplace": "US",
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "idempotency_key": "keepa-1",
    }
    base.update(overrides)
    return CollectRequest(**base)


def _collector(payload: Any = None, *, today: date = TODAY, seen: list[Any] | None = None, **kwargs: Any):
    body = _payload() if payload is None else payload

    def fetcher(request: Any) -> Any:
        if seen is not None:
            seen.append(request)
        return body

    return KeepaApiCollector(
        base_url="https://gw.example.com",
        token="tk",
        fetcher=fetcher,
        today=lambda: today,
        **kwargs,
    )


def _http_collector(**kwargs: Any) -> KeepaApiCollector:
    """不注入 fetcher 的实例：让它真的走 `_fetch`，用来测错误翻译。

    注入 fetcher 的实例绕过了整个 HTTP 分支——测错误码时必须用这个，
    否则 monkeypatch 掉 `httpx.post` 也不会被调用（第一版就是这么错的）。
    """
    return KeepaApiCollector(
        base_url="https://gw.example.com", token="tk", today=lambda: TODAY, **kwargs
    )


def _prices(result: Any) -> dict[date, Decimal]:
    return {capture.capture_date: capture.price for capture in result.captures}


# ---- 填充与字段搬运 --------------------------------------------------------


def test_ladder_fill_produces_one_capture_per_day() -> None:
    """30 天窗口 → 30 条，一天不多一天不少；价格是阶梯，不是插值。"""
    result = _collector().collect(_request())

    assert len(result.captures) == 30
    assert [capture.capture_date for capture in result.captures] == [
        WINDOW_START + timedelta(days=offset) for offset in range(30)
    ]
    prices = _prices(result)
    assert prices[date(2026, 11, 1)] == Decimal("28.95")  # 首个点早于窗口，窗口内按阶梯继承
    assert prices[date(2026, 11, 2)] == Decimal("24")  # 当天 20:26 变价，取当天最后一个点
    assert prices[date(2026, 11, 10)] == Decimal("24")
    assert prices[date(2026, 11, 11)] == Decimal("29.99")  # 同日两点 28.95 → 29.99，取后者
    assert prices[date(2026, 11, 18)] == Decimal("29.99")
    assert prices[date(2026, 11, 19)] == Decimal("22.79")
    assert prices[date(2026, 11, 30)] == Decimal("22.79")


def test_review_jump_is_carried_not_smoothed() -> None:
    """11-24 → 11-25 评论数从 147029 跳到 154738。采集器不许平滑，也不许当异常丢掉。"""
    result = _collector().collect(_request())
    by_day = {capture.capture_date: capture for capture in result.captures}

    assert by_day[date(2026, 11, 24)].review_count == 147029
    assert by_day[date(2026, 11, 25)].review_count == 154738
    # 11-01 当天有两条（01:43 的 144149、21:19 的 144238），取最后一条——
    # "当天收盘时"才是这一天该记的数
    assert by_day[date(2026, 11, 1)].review_count == 144238


def test_rank_and_rating_follow_the_same_ladder() -> None:
    result = _collector().collect(_request())
    by_day = {capture.capture_date: capture for capture in result.captures}

    assert by_day[date(2026, 11, 16)].bsr == 1
    assert by_day[date(2026, 11, 17)].bsr == 2
    assert by_day[date(2026, 11, 30)].bsr == 3
    assert {capture.rating for capture in result.captures} == {Decimal("4.6")}


def test_currency_comes_from_source_unit_not_guess() -> None:
    """`unit` 是 USD 就直接用；排名序列的 `unit` 是 count/rank，不能当币种。"""
    result = _collector().collect(_request())
    assert {capture.currency for capture in result.captures} == {"USD"}


def test_title_and_effective_timestamp_are_recorded() -> None:
    result = _collector().collect(_request())
    first = result.captures[0]
    assert first.title and first.title.startswith("Owala")
    assert first.title_len == len(first.title)
    assert "起生效" in (first.note or "")
    # 观测时刻固定为当天 00:00 UTC：同一次取数重跑必须逐字段相同
    assert first.captured_at == datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


def test_same_input_twice_gives_identical_result() -> None:
    collector = _collector()
    assert collector.collect(_request()).captures == collector.collect(_request()).captures


# ---- 缺失与降级 ------------------------------------------------------------


def test_missing_series_stay_none_and_mark_partial() -> None:
    """数据源没给排名/星级/评论数时：字段留 None，partial=True，且说清缺了什么。"""
    payload = _payload()
    for name in ("SALES", "RATING", "COUNT_REVIEWS"):
        payload["data"]["series"][name] = {"points": [], "note": "No history available"}

    result = _collector(payload).collect(_request())

    assert len(result.captures) == 30
    assert result.partial is True
    assert any("SALES" in warning for warning in result.warnings)
    assert {capture.review_count for capture in result.captures} == {None}
    assert {capture.rating for capture in result.captures} == {None}
    assert {capture.bsr for capture in result.captures} == {None}


def test_discontinued_day_is_skipped_not_backfilled() -> None:
    """`value: null` = 当日无报价。那一天不写快照，绝不用上一个价补上。"""
    payload = _payload()
    series = payload["data"]["series"]["NEW"]
    series["points"] = [
        {"date": "2026-11-01T00:00:00.000Z", "value": 28.95},
        {"date": "2026-11-10T12:00:00.000Z", "value": None},
    ]

    result = _collector(payload).collect(_request())

    assert [capture.capture_date for capture in result.captures][-1] == date(2026, 11, 9)
    assert len(result.captures) == 9
    assert result.partial is True
    assert any("无报价" in warning for warning in result.warnings)


def test_budget_keeps_most_recent_days() -> None:
    """超预算时保留最近的日子：日报是滑动窗口，缺昨天比缺一个月前更疼。"""
    result = _collector().collect(_request(budget=10))

    assert len(result.captures) == 10
    assert result.captures[0].capture_date == date(2026, 11, 21)
    assert result.captures[-1].capture_date == WINDOW_END
    assert result.partial is True
    assert any("超出预算" in warning for warning in result.warnings)


def test_empty_series_raises_422_instead_of_empty_list() -> None:
    """整条价格序列为空（比如 ASIN 不对）→ 422，不能返回空列表被当成"没有竞品"。"""
    payload = _payload()
    payload["data"]["series"]["NEW"] = {"points": [], "current": None}

    with pytest.raises(ApiError) as excinfo:
        _collector(payload).collect(_request())

    assert excinfo.value.status_code == 422
    assert excinfo.value.details["rule"] == "COMP-COLLECT-EMPTY-WINDOW"


# ---- 前置校验：能在本地拒掉的，不浪费一次配额 ---------------------------------


def test_unknown_marketplace_never_calls_source() -> None:
    seen: list[Any] = []
    with pytest.raises(ApiError) as excinfo:
        _collector(seen=seen).collect(_request(marketplace="ZZ"))

    assert excinfo.value.details["rule"] == "COMP-COLLECT-UNKNOWN-MARKETPLACE"
    assert seen == []


def test_window_too_old_is_rejected_before_request() -> None:
    seen: list[Any] = []
    with pytest.raises(ApiError) as excinfo:
        _collector(seen=seen).collect(
            _request(window_start=date(2010, 1, 1), window_end=date(2010, 1, 31))
        )

    assert excinfo.value.details["rule"] == "COMP-COLLECT-WINDOW-TOO-OLD"
    assert seen == []


def test_missing_credentials_report_unconfigured_then_auth_error() -> None:
    """没配凭据：探活说清缺哪个变量，取数报 AUTH——都不发请求。"""
    collector = KeepaApiCollector(base_url="", token="", fetcher=None)

    health = collector.probe()
    assert health.status == "unconfigured"
    assert "COMPETITOR_KEEPA_BASE_URL" in health.detail
    assert "COMPETITOR_KEEPA_TOKEN" in health.detail

    with pytest.raises(ApiError) as excinfo:
        collector.collect(_request())
    assert excinfo.value.status_code == 502
    assert excinfo.value.details["rule"] == "COMP-COLLECT-AUTH"


def test_probe_with_credentials_does_not_send_request() -> None:
    seen: list[Any] = []
    health = _collector(seen=seen).probe()
    assert health.status == "ok"
    assert health.requires_network is True
    assert seen == []


# ---- 请求形状与错误翻译 ----------------------------------------------------


def test_request_body_matches_source_contract() -> None:
    seen: list[Any] = []
    _collector(seen=seen).collect(_request())

    body = seen[0]
    assert body["asin"] == ASIN
    assert body["domain"] == "com"
    assert tuple(body["dataTypes"]) == DATA_TYPES
    # 接口只有"最近 N 天"：窗口起点距今天 31 天，就要 31 天
    assert body["days"] == 31


class _Response:
    def __init__(self, status_code: int, payload: Any = None, text: str = "", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


@pytest.mark.parametrize(
    ("status", "headers", "rule"),
    [
        (401, {}, "COMP-COLLECT-AUTH"),
        (403, {}, "COMP-COLLECT-AUTH"),
        (429, {"Retry-After": "2"}, "COMP-COLLECT-RATE-LIMITED"),
        (503, {}, "COMP-COLLECT-BLOCKED"),
        (400, {}, "COMP-COLLECT-PARSE"),
    ],
)
def test_http_errors_map_to_actionable_codes(
    monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str], rule: str
) -> None:
    """错误码按"调用方该做什么"分类：补凭据 / 退避重试 / 改参数。"""
    monkeypatch.setattr(
        "core.competitors.collect.keepa_api.httpx.post",
        lambda *args, **kwargs: _Response(status, text="upstream says no", headers=headers),
    )

    with pytest.raises(ApiError) as excinfo:
        _http_collector().collect(_request())

    assert excinfo.value.details["rule"] == rule


def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "core.competitors.collect.keepa_api.httpx.post",
        lambda *args, **kwargs: _Response(429, text="slow down", headers={"Retry-After": "3"}),
    )

    with pytest.raises(ApiError) as excinfo:
        _http_collector().collect(_request())

    assert excinfo.value.details["retry_after_ms"] == 3000


def test_timeout_is_blocked_not_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """超时的处置是退避重试，不是改参数——所以归 BLOCKED 而不是 PARSE。"""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise httpx.TimeoutException("too slow")

    monkeypatch.setattr("core.competitors.collect.keepa_api.httpx.post", boom)

    with pytest.raises(ApiError) as excinfo:
        _http_collector().collect(_request())

    assert excinfo.value.details["rule"] == "COMP-COLLECT-BLOCKED"


def test_non_json_body_is_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "core.competitors.collect.keepa_api.httpx.post",
        lambda *args, **kwargs: _Response(200, payload=None, text="<html>gateway</html>"),
    )

    with pytest.raises(ApiError) as excinfo:
        _http_collector().collect(_request())

    assert excinfo.value.details["rule"] == "COMP-COLLECT-PARSE"


def test_bare_payload_without_envelope_is_accepted() -> None:
    """直连时没有 `data` 信封；两种都认，否则换个部署地址就取不到数。"""
    payload = _payload()["data"]
    result = _collector(payload).collect(_request())
    assert len(result.captures) == 30


# ---- 端口与开关 ------------------------------------------------------------


def test_result_passes_port_contract() -> None:
    """走端口校验这条路（唯一被认可的调用方式），而不是直接调 collect()。"""
    result = registry.collect(_collector(), _request())
    assert result.source == "keepa_api"
    assert len(result.captures) == 30


def test_keepa_is_registered_but_off_by_default() -> None:
    assert "keepa_api" in registry.known()
    assert "keepa_api" not in registry.configured()

    with pytest.raises(ApiError) as excinfo:
        registry.build("keepa_api")
    assert excinfo.value.status_code == 501
    assert excinfo.value.details["rule"] == "COMP-COLLECT-DISABLED"


def test_enabled_keepa_probe_reports_configured_state() -> None:
    base = get_settings()
    try:
        override_settings(
            Settings(
                **{
                    **base.__dict__,
                    "competitor_collectors": ("manual_csv", "keepa_api"),
                    "competitor_keepa_base_url": "https://gw.example.com",
                    "competitor_keepa_token": "tk",
                }
            )
        )
        health = {item.name: item for item in registry.probe_all()}
    finally:
        override_settings(base)

    assert health["keepa_api"].status == "ok"
    assert "gw.example.com" in health["keepa_api"].detail


def test_partial_without_warnings_would_break_contract() -> None:
    """反证：这组数据不该被判 partial 却没有 warnings——契约里那条断言的日常形态。"""
    result = _collector().collect(_request())
    assert result.partial is False
    assert result.warnings == ()
    assert replace(result, partial=True).warnings == ()
