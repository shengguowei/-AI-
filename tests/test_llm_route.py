"""LLM 出口热路由：切换、迟滞、持久化、以及"没配直连时不假装能降级"。

这一层的价值全在故障那一刻。所以用例重点不是"能不能切"，而是
- 切换的阈值是否对称（切走容易、切回难，否则抖动）；
- 进程重启后会不会把手工切换悄悄改回 auto；
- 缺配置时是否明确说"没有降级路径"，而不是给出一个假的 endpoint。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from core.agents.route import (
    FAIL_THRESHOLD,
    RECOVER_THRESHOLD,
    LlmRoute,
    get_route,
    reset_route,
)
from core.agents.routing import RoutingPlan
from core.config import Settings


@pytest.fixture(autouse=True)
def _clean_singleton():
    reset_route()
    yield
    reset_route()


def _settings(tmp_path: Path, *, direct: bool = True) -> Settings:
    return Settings(
        llm_base_url="http://hub.local:8088/v1",
        llm_model="deepseek-chat",
        llm_api_key="hk_from_hub",
        llm_direct_base_url="https://api.deepseek.com/v1" if direct else None,
        llm_direct_api_key="sk_real_key" if direct else None,
        llm_route_state_file=str(tmp_path / "route.json"),
    )


def test_manual_switch_changes_endpoint(tmp_path: Path):
    route = LlmRoute(_settings(tmp_path))
    assert route.resolve() == ("http://hub.local:8088/v1", "hk_from_hub")
    route.set_mode("direct", actor="ops", reason="中台维护")
    assert route.resolve() == ("https://api.deepseek.com/v1", "sk_real_key")
    assert route.is_direct() is True


def test_auto_switches_after_consecutive_failures_then_recovers(tmp_path: Path):
    route = LlmRoute(_settings(tmp_path))
    assert route.resolve()[0].startswith("http://hub.local")

    # 差一次不切：单次探测失败太容易是网络抖动
    for _ in range(FAIL_THRESHOLD - 1):
        assert route.record_probe(False) is None
    assert route.record_probe(False) == "direct"
    assert route.resolve()[0] == "https://api.deepseek.com/v1"

    # 恢复也要连续够次数，避免在两个出口之间来回跳
    for _ in range(RECOVER_THRESHOLD - 1):
        assert route.record_probe(True) is None
    assert route.record_probe(True) == "hub"
    assert route.resolve()[0].startswith("http://hub.local")


def test_probe_result_is_ignored_when_mode_is_manual(tmp_path: Path):
    route = LlmRoute(_settings(tmp_path))
    route.set_mode("hub", actor="ops")
    for _ in range(FAIL_THRESHOLD + 3):
        assert route.record_probe(False) is None
    # 手工锁定后就该听人的，不再自动切
    assert route.resolve()[0].startswith("http://hub.local")


def test_without_direct_config_auto_is_downgraded_to_hub(tmp_path: Path):
    route = LlmRoute(_settings(tmp_path, direct=False))
    snapshot = route.snapshot()
    assert snapshot["mode"] == "hub"
    assert snapshot["can_fallback"] is False
    assert "未配置" in snapshot["reason"]
    # 没有直连时，探测结果不该引发任何"切换"
    for _ in range(FAIL_THRESHOLD + 1):
        assert route.record_probe(False) is None


def test_switch_to_direct_without_config_is_rejected(tmp_path: Path):
    route = LlmRoute(_settings(tmp_path, direct=False))
    with pytest.raises(ValueError, match="LLM_DIRECT_BASE_URL"):
        route.set_mode("direct")
    with pytest.raises(ValueError):
        route.set_mode("sideways")


def test_mode_survives_restart(tmp_path: Path):
    first = LlmRoute(_settings(tmp_path))
    first.set_mode("direct", actor="ops", reason="排查中台")
    # 模拟重启：同一状态文件重新构造
    second = LlmRoute(_settings(tmp_path))
    assert second.snapshot()["mode"] == "direct"
    assert second.resolve()[0] == "https://api.deepseek.com/v1"


def test_get_route_reuses_instance_for_same_config_and_resets_on_change(tmp_path: Path):
    settings = _settings(tmp_path)
    first = get_route(settings)
    assert get_route(_settings(tmp_path)) is first
    # 换了直连地址就是另一套配置，不能复用旧状态
    changed = _settings(tmp_path, direct=False)
    assert get_route(changed) is not first


def test_switch_to_auto_starts_probe_loop(tmp_path: Path):
    """锁定在 hub 的进程切回 auto 时，探测线程必须跟着起来。

    否则会得到一个"`mode=auto`、`can_fallback=true`，但永远不会真的降级"的出口：
    状态页说有能力，故障时不动。这比没有这个功能更难查。
    """
    route = LlmRoute(_settings(tmp_path))
    route.set_mode("hub", actor="ops")
    assert route.probe_running() is False
    route.set_mode("auto", actor="ops")
    assert route.probe_running() is True
    route.stop_probe_loop()


def test_build_client_uses_direct_endpoint_and_drops_hub_headers(tmp_path: Path):
    from core.agents.routing import build_client

    settings = _settings(tmp_path)
    route = get_route(settings)
    route.set_mode("direct", actor="ops")

    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    plan = RoutingPlan(agent="default", policy="profile", tier="balanced", selected="deepseek-chat", survivors=["deepseek-chat"])
    client = build_client(
        settings,
        plan,
        extra_headers={"X-Trace-Id": "t-1", "X-Hub-Agent": "inventory_risk"},
    )
    # 注入 transport 才能在不发真实请求的情况下看清"发给谁、带了什么头"
    client.transport = httpx.MockTransport(handler)
    client.complete("system", "user", "兜底措辞")

    assert seen["url"].startswith("https://api.deepseek.com/v1")
    assert "x-hub-agent" not in seen
    assert seen.get("x-trace-id") == "t-1"
