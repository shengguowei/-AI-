"""采集端口契约：12 条，任何适配器（含桩）都要过。

这 12 条不是"测试写得全"，而是"以后填实现不用返工"的实际保证——端口一旦松了口，
填进来的第一个真实适配器就会顺手把 0 当缺失、把截断当正常、把全失败当"没有数据"，
而这些都是报告里签过字之后才会被发现的错。

对应 01_方案.md §4.4：

| # | 契约 | 用例 |
|---|---|---|
| 1 | 同一 idempotency_key 重复调用，产出完全相同 | test_manual_csv_is_idempotent |
| 2 | capture_date 在窗口内，且不晚于 captured_at | test_capture_date_stays_in_window |
| 3 | 币种非空、大写三字母（换算在下游） | test_currency_contract_is_enforced |
| 4 | 缺字段是 None，不是 0 / 空串 | test_missing_fields_stay_none |
| 5 | 截断要 partial=True 并给 warnings | test_truncation_sets_partial_with_warning |
| 6 | 限速抛 429，不自己 sleep | test_adapter_rate_limit_surfaces_as_429 |
| 7 | 预算之内（超了就是契约违约） | test_budget_is_a_hard_upper_bound |
| 8 | 部分成功：8 条 capture + 2 条 warning | test_partial_success_keeps_captures |
| 9 | artifact 必带 sha256 与 storage_ref | test_artifact_needs_digest_and_ref |
| 10 | source 必填且等于 Collector.name | test_source_must_equal_collector_name |
| 11 | 适配器不自行去重（去重是 service 的事） | test_adapter_does_not_dedup |
| 12 | 全失败抛错，不返回空列表 | test_empty_result_is_contract_violation |
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from core.competitors.collect import registry
from core.competitors.collect.base import (
    DEFAULT_BUDGET,
    CollectArtifact,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
)
from core.competitors.collect.ingest import capture_to_row, group_rows
from core.competitors.collect.manual_csv import ManualCsvCollector
from core.config import KNOWN_COLLECTORS, Settings, get_settings, override_settings
from core.errors import ApiError, collect_rate_limited

START = date(2026, 1, 1)
TARGET = "B0COLLECT1"


def _request(**overrides: Any) -> CollectRequest:
    base: dict[str, Any] = {
        "target_code": TARGET,
        "marketplace": "US",
        "window_start": START,
        "window_end": START + timedelta(days=9),
        "idempotency_key": "k-1",
    }
    base.update(overrides)
    return CollectRequest(**base)


def _row(day: int, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "target_code": TARGET,
        "marketplace": "US",
        "capture_date": START + timedelta(days=day),
        "price": Decimal("19.99"),
        "currency": "USD",
        "review_count": 100 + day,
        "rating": Decimal("4.3"),
        "bsr": 1200,
        "image_count": 7,
        "has_video": "yes",
        "has_aplus": "no",
        "title_len": 132,
        "note": "csv",
    }
    row.update(overrides)
    return row


def _rows(days: int = 10, start: int = 0, **overrides: Any) -> list[dict[str, Any]]:
    return [_row(start + index, **overrides) for index in range(days)]


def _capture(day: int, **overrides: Any) -> RawCapture:
    base: dict[str, Any] = {
        "capture_date": START + timedelta(days=day),
        "captured_at": datetime(2026, 1, 1, 3, tzinfo=UTC) + timedelta(days=day),
        "price": Decimal("19.99"),
        "currency": "USD",
    }
    base.update(overrides)
    return RawCapture(**base)


class _Adapter:
    """可控的假适配器：用来验证"校验会咬人"，而不是只验证 manual_csv 合格。"""

    name = "fake"
    requires_network = False

    def __init__(self, result: CollectResult) -> None:
        self._result = result

    def probe(self) -> CollectorHealth:
        return CollectorHealth(name=self.name, status="ok")

    def collect(self, request: CollectRequest) -> CollectResult:
        return self._result


class _RaisingAdapter(_Adapter):
    def __init__(self, error: ApiError) -> None:
        super().__init__(CollectResult(source="fake"))
        self._error = error

    def collect(self, request: CollectRequest) -> CollectResult:
        raise self._error


def _result(**overrides: Any) -> CollectResult:
    base: dict[str, Any] = {"source": "fake", "captures": (_capture(0),)}
    base.update(overrides)
    return CollectResult(**base)


def _problems(result: CollectResult, request: CollectRequest | None = None) -> list[str]:
    from core.competitors.collect.base import contract_problems

    return contract_problems(_Adapter(result), request or _request(), result)


# ---- 契约 1：幂等 ---------------------------------------------------------


def test_manual_csv_is_idempotent() -> None:
    """同一份输入跑两次，结果必须逐字段相同（含 captured_at）。"""
    collector = ManualCsvCollector(_rows())
    request = _request()
    first = registry.collect(collector, request)
    second = registry.collect(collector, request)
    assert first == second
    # 反证：时间戳不参与构造。真实时刻记在 comp_snapshot.imported_at，不在这里。
    assert {item.captured_at.hour for item in first.captures} == {0}


# ---- 契约 2：窗口与时刻 ---------------------------------------------------


def test_capture_date_stays_in_window() -> None:
    request = _request(window_start=START + timedelta(days=2), window_end=START + timedelta(days=4))
    result = registry.collect(ManualCsvCollector(_rows()), request)
    days = [item.capture_date for item in result.captures]
    assert days == [START + timedelta(days=offset) for offset in (2, 3, 4)]
    assert all(item.captured_at.date() >= item.capture_date for item in result.captures)


def test_capture_outside_window_is_contract_violation() -> None:
    result = _result(captures=(_capture(30),))
    assert any("不在窗口" in item for item in _problems(result))


# ---- 契约 3：币种 ---------------------------------------------------------


def test_currency_contract_is_enforced() -> None:
    assert any("currency" in item for item in _problems(_result(captures=(_capture(0, currency="usd"),))))
    assert any("currency" in item for item in _problems(_result(captures=(_capture(0, currency=""),))))

    # 直连端口时它同样是违约（HTTP 入口另有一道 preflight 会先拒，见 test_competitor_flow）
    collector = ManualCsvCollector(_rows(3, currency="usd"))
    with pytest.raises(ApiError) as excinfo:
        registry.collect(collector, _request())
    assert excinfo.value.status_code == 500
    assert excinfo.value.code == "WH-500-COLLECT_CONTRACT"


# ---- 契约 4：缺字段是 None ------------------------------------------------


def test_missing_fields_stay_none() -> None:
    rows = [_row(0, review_count=None, rating=None, bsr=None, image_count=None, has_video=None, has_aplus=None)]
    capture = registry.collect(ManualCsvCollector(rows), _request()).captures[0]
    assert capture.review_count is None
    assert capture.rating is None
    assert capture.bsr is None
    assert capture.image_count is None
    assert capture.has_video is None
    assert capture.has_aplus is None
    # 关键区别：0 条评论不是"没数据"，不能被补成 0
    zero = registry.collect(ManualCsvCollector([_row(0, review_count=0)]), _request()).captures[0]
    assert zero.review_count == 0


def test_yes_no_maps_to_bool_and_garbage_to_none() -> None:
    capture = registry.collect(
        ManualCsvCollector([_row(0, has_video="no", has_aplus="maybe")]), _request()
    ).captures[0]
    assert capture.has_video is False
    assert capture.has_aplus is None, "认不出来的值要留空，不能猜成 False"


# ---- 契约 5 / 7：截断与预算 -----------------------------------------------


def test_truncation_sets_partial_with_warning() -> None:
    request = _request(budget=3)
    result = registry.collect(ManualCsvCollector(_rows(10)), request)
    assert len(result.captures) == 3
    assert result.partial is True
    assert result.warnings and "超出预算" in result.warnings[0]
    # 取前 3 天，不是随便 3 天
    assert [item.capture_date for item in result.captures] == [START + timedelta(days=index) for index in range(3)]


def test_budget_is_a_hard_upper_bound() -> None:
    result = _result(captures=tuple(_capture(index) for index in range(DEFAULT_BUDGET + 1)))
    assert any("超出预算" in item for item in _problems(result, _request()))


def test_partial_without_warnings_is_contract_violation() -> None:
    assert any("partial" in item for item in _problems(_result(partial=True)))


# ---- 契约 8：部分成功 -----------------------------------------------------


def test_partial_success_keeps_captures() -> None:
    result = _result(
        captures=tuple(_capture(index) for index in range(8)),
        warnings=("第 9 天超时", "第 10 天被限速"),
        partial=True,
    )
    collected = registry.collect(_Adapter(result), _request())
    assert len(collected.captures) == 8
    assert len(collected.warnings) == 2
    assert collected.partial is True


# ---- 契约 9：产物引用 -----------------------------------------------------


def test_artifact_needs_digest_and_ref() -> None:
    bad = CollectArtifact(kind="screenshot", storage_ref="", sha256="", captured_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert any("sha256" in item for item in _problems(_result(artifacts=(bad,))))

    good = replace(bad, storage_ref="files/2026/01/abc.png", sha256="a" * 64)
    assert _problems(_result(artifacts=(good,))) == []

    wrong_kind = replace(good, kind="exe")
    assert any("kind" in item for item in _problems(_result(artifacts=(wrong_kind,))))


# ---- 契约 10：来源署名 ----------------------------------------------------


def test_source_must_equal_collector_name() -> None:
    assert any("source" in item for item in _problems(_result(source="api_v2")))


# ---- 契约 11：不自行去重 --------------------------------------------------


def test_adapter_does_not_dedup() -> None:
    """同一天两行都要出来：去重是 service 的事（作废后重录同一天是合法路径）。"""
    rows = [_row(0), _row(0, price="21.99")]
    result = registry.collect(ManualCsvCollector(rows), _request())
    assert len(result.captures) == 2


# ---- 契约 12：全失败 ------------------------------------------------------


def test_empty_result_is_contract_violation() -> None:
    assert any("空" in item for item in _problems(_result(captures=())))


def test_empty_window_is_422_not_empty_list() -> None:
    with pytest.raises(ApiError) as excinfo:
        registry.collect(ManualCsvCollector(_rows(3)), _request(window_start=START + timedelta(days=100), window_end=START + timedelta(days=120)))
    assert excinfo.value.status_code == 422
    assert excinfo.value.details["rule"] == "COMP-COLLECT-EMPTY-WINDOW"


# ---- 契约 6：限速 ---------------------------------------------------------


def test_adapter_rate_limit_surfaces_as_429() -> None:
    adapter = _RaisingAdapter(collect_rate_limited("rpa", retry_after_ms=3000))
    with pytest.raises(ApiError) as excinfo:
        registry.collect(adapter, _request())
    assert excinfo.value.status_code == 429
    assert excinfo.value.retryable is True
    assert excinfo.value.details["rule"] == "COMP-COLLECT-RATE-LIMITED"


# ---- 请求自身的基本约束 ---------------------------------------------------


def test_request_rejects_reversed_window_and_bad_budget() -> None:
    with pytest.raises(ValueError):
        _request(window_start=START, window_end=START - timedelta(days=1))
    with pytest.raises(ValueError):
        _request(budget=0)


# ---- 开关：默认保守、桩 501、未知 400 -------------------------------------


@pytest.fixture()
def collectors_enabled():
    """临时改 COMPETITOR_COLLECTORS。Settings 是 frozen dataclass，只能整体替换。"""
    base = get_settings()

    def _apply(*names: str) -> None:
        override_settings(Settings(**{**base.__dict__, "competitor_collectors": names}))

    yield _apply
    override_settings(base)


def test_config_collector_list_matches_registry() -> None:
    """配置层为了零业务依赖，用的是字面量副本；这里保证两边不漂。"""
    assert tuple(KNOWN_COLLECTORS) == registry.known()


def test_default_switch_only_enables_manual_csv() -> None:
    assert registry.configured() == ("manual_csv",)
    assert registry.enabled("manual_csv") is True
    assert registry.enabled("http_api") is False


def test_disabled_collector_returns_501() -> None:
    with pytest.raises(ApiError) as excinfo:
        registry.build("http_api")
    assert excinfo.value.status_code == 501
    assert excinfo.value.code == "WH-501-COLLECT_DISABLED"
    assert excinfo.value.details["rule"] == "COMP-COLLECT-DISABLED"


def test_enabled_stub_returns_501_not_implemented(collectors_enabled) -> None:
    """把桩打开也不等于能跑：501 明确说"这条路还没修通"，不是 500 那种"我们坏了"。"""
    collectors_enabled("manual_csv", "rpa")
    adapter = registry.build("rpa")
    assert registry.enabled("rpa") is True
    with pytest.raises(ApiError) as excinfo:
        registry.collect(adapter, _request())
    assert excinfo.value.status_code == 501
    assert excinfo.value.code == "WH-501-COLLECT_NOT_IMPLEMENTED"


def test_unknown_collector_returns_400() -> None:
    with pytest.raises(ApiError) as excinfo:
        registry.build("scrapy")
    assert excinfo.value.status_code == 400
    assert excinfo.value.details["rule"] == "COMP-COLLECT-UNKNOWN"
    assert excinfo.value.details["known"] == list(registry.known())


def test_probe_lists_disabled_ones_too() -> None:
    health = {item.name: item for item in registry.probe_all()}
    assert set(health) == set(registry.known())
    assert health["manual_csv"].status == "ok"
    assert health["http_api"].status == "unconfigured"
    assert "未在 COMPETITOR_COLLECTORS 中启用" in health["http_api"].detail


def test_prod_validate_rejects_unknown_collector_name() -> None:
    base = get_settings()
    settings = Settings(**{**base.__dict__, "app_env": "prod", "competitor_collectors": ("manual_csv", "scrapy")})
    with pytest.raises(ValueError) as excinfo:
        settings.validate()
    assert "scrapy" in str(excinfo.value)


# ---- 桥接层：分组与行映射 -------------------------------------------------


def test_group_rows_keeps_file_order() -> None:
    rows = [_row(2), _row(0, target_code="B0OTHER"), _row(1)]
    groups = group_rows(rows)
    assert list(groups) == [(TARGET, "US"), ("B0OTHER", "US")]
    assert [row["capture_date"] for row in groups[(TARGET, "US")]] == [START + timedelta(days=2), START + timedelta(days=1)]


def test_capture_to_row_carries_every_snapshot_field() -> None:
    row = capture_to_row(_capture(3), TARGET, "US")
    assert set(row) == {
        "target_code",
        "marketplace",
        "capture_date",
        "price",
        "currency",
        "review_count",
        "rating",
        "bsr",
        "image_count",
        "has_video",
        "has_aplus",
        "title_len",
        "note",
    }
    assert row["capture_date"] == START + timedelta(days=3)


# ---- 端到端：确认导入路径真的走端口了 -------------------------------------
# 单元用例能证明适配器守规矩，但证明不了"生产路径真的经过它"。这两条走 HTTP，
# 断言落在只有端口才能解释的地方：source 写的是适配器的名字、字段一个没丢。

CSV_HEADER = (
    "target_code,marketplace,capture_date,price,currency,review_count,"
    "rating,bsr,image_count,has_video,has_aplus,title_len,note"
)


def _csv(days: int = 5, note: str = "首页第 2 位") -> bytes:
    lines = [CSV_HEADER]
    for index in range(days):
        day = (START + timedelta(days=index)).isoformat()
        lines.append(f"{TARGET},US,{day},19.99,USD,{100 + index},4.3,1200,7,yes,no,132,{note}")
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def _upload(client, content: bytes):
    return client.post(
        "/api/v1/imports/commit",
        params={"kind": "competitor_snapshots"},
        files={"file": ("competitor_snapshots.csv", content, "text/csv")},
    )


def _snapshot_items(client) -> list[dict[str, Any]]:
    targets = client.get("/api/v1/competitors/targets").json()["data"]["items"]
    target_id = next(item["id"] for item in targets if item["target_code"] == TARGET)
    response = client.get("/api/v1/competitors/snapshots", params={"target_id": target_id})
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def test_import_goes_through_port_and_keeps_fields(client, reset) -> None:
    reset()
    response = _upload(client, _csv())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["created"] == 5

    items = _snapshot_items(client)
    assert len(items) == 5
    # source 记的是适配器的 name——这是"这条路真的经过端口"的唯一证据
    assert {item["source"] for item in items} == {"manual_csv"}
    # 端口往返不许丢字段：备注、标题长度、布尔都在
    assert {item["note"] for item in items} == {"首页第 2 位"}
    assert {item["title_len"] for item in items} == {132}
    assert {item["has_video"] for item in items} == {True}
    assert {item["has_aplus"] for item in items} == {False}
    # 列表端点按日期倒序返回；这里只关心"5 天一天不少"
    assert sorted(item["capture_date"] for item in items) == [
        (START + timedelta(days=index)).isoformat() for index in range(5)
    ]


def test_reimport_same_file_writes_nothing(client, reset) -> None:
    """验收口径 2：同一个 idempotency_key（文件摘要）调两次，快照行数不增加。"""
    reset()
    assert _upload(client, _csv()).status_code == 200
    before = len(_snapshot_items(client))

    second = _upload(client, _csv())
    assert second.status_code == 409, second.text
    assert second.json()["error"]["details"]["rule"] == "COMP-SNAPSHOT-EXISTS"
    assert len(_snapshot_items(client)) == before
