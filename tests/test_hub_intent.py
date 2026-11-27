"""意图层验收：判定、天花板、分灶预算、降档豁免、管理端。

这些用例服务同一个问题：**中台凭什么把一次调用归到某一档，并据此限它的额度**。
所以每条断言都落在"可被质疑的地方"：
- 判定依据有没有留痕（而不是只给一个结论）；
- 误判时调用方能不能自己纠正（显式声明）；
- 拦下来的时候，账上有没有留下这次拦截。

Redis 用真库：分灶预算靠的是脚本原子性，换成假 Redis 这些用例就只剩表演。
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.db import Database
from apps.hub.intent import classify
from apps.hub.main import create_app
from apps.hub.security import generate_key

REDIS_URL = "redis://:hub_local_dev@127.0.0.1:6379/0"
ADMIN = "intent-admin-token"
PEPPER = "intent-pepper"


def _redis_available() -> bool:
    try:
        sync_redis.Redis.from_url(REDIS_URL, socket_timeout=1).ping()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _redis_available(), reason="本机无 Redis（先跑 deploy/docker-compose.hub.yml）")


def _ok(*, model: str = "deepseek-chat") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-intent",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "好"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        },
    )


def _settings(tmp_path: Path, db: Database) -> Settings:
    return Settings(
        port=0,
        db_path=tmp_path / "hub_intent.db",
        redis_url=REDIS_URL,
        require_redis=True,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        upstreams={"mock": Upstream(name="mock", base_url="http://mock/v1", api_key="x", models=("deepseek-chat",))},
        default_upstream="mock",
        bootstrap_app="intent-app",
        log_level="WARNING",
        # 批量落库间隔压到 20ms：用例要"发完请求立刻查库"，默认 200ms 会让断言
        # 随机失败——那种失败最容易被误判成逻辑 bug。
        batch_interval_ms=20,
    )


def _seed(tmp_path: Path) -> tuple[Settings, str, str]:
    code = f"intent-{uuid.uuid4().hex[:6]}"
    raw, prefix, hashed = generate_key(PEPPER)
    db = Database(tmp_path / "hub_intent.db")
    db.init_schema()
    db.create_app(code, code)
    db.create_key(code, prefix, hashed)
    # 日配额给足，确保这些用例测的是意图而不是总闸。
    for period in ("day", "month"):
        db.upsert_quota(
            code,
            period,
            token_limit=50_000_000,
            cost_limit_usd=10_000.0,
            rpm_limit=0,
            tpm_limit=0,
            overage_policy="degrade",
            downgrade_model="cheap-model",
        )
    db.close()
    return _settings(tmp_path, db), code, raw


def _client(settings: Settings) -> TestClient:
    app = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    return TestClient(app)


def _body(text: str, model: str = "deepseek-chat") -> dict:
    return {"model": model, "messages": [{"role": "user", "content": text}]}


# ---------------------------------------------------------------------------
# 判定本身：纯函数，不碰网络
# ---------------------------------------------------------------------------


def test_declared_intent_wins_over_keywords():
    """显式声明必须压过关键词。否则调用方会开始猜"怎么写才不被改判"，声明就废了。"""
    result = classify(_body("分析这批货的库存风险"), declared="reply")
    assert result.intent == "reply"
    assert result.source == "header"
    assert result.confidence == 1.0


def test_unknown_declared_intent_falls_back_but_leaves_trace():
    """声明了不认识的意图：不报错，但证据里必须留痕——否则调用方以为自己声明生效了。"""
    result = classify(_body("给这个产品写 listing 卖点"), declared="does_not_exist")
    assert result.intent == "copy"
    assert result.source == "rule"
    assert "unknown-header" in result.evidence


def test_agent_mapping_beats_rules_but_loses_to_header():
    agent_map = {"inventory_risk": "analysis"}
    mapped = classify(_body("你好"), agent="inventory_risk", agent_map=agent_map)
    assert (mapped.intent, mapped.source, mapped.confidence) == ("analysis", "mapping", 0.9)
    declared = classify(_body("你好"), declared="chat", agent="inventory_risk", agent_map=agent_map)
    assert (declared.intent, declared.source) == ("chat", "header")


def test_tools_field_is_treated_as_structural_evidence():
    payload = {**_body("查一下这个订单"), "tools": [{"type": "function", "function": {"name": "query"}}]}
    result = classify(payload)
    assert result.intent == "tool_use"
    assert "tools" in result.evidence


def test_long_input_does_not_hijack_translation():
    """长上下文只说明"输入贵"，不说明"在做什么"。曾把 3000 句翻译判成 analysis。"""
    result = classify(_body("translate this sentence " * 3000))
    assert result.intent == "translate"


def test_conflicting_signals_degrade_to_chat_instead_of_guessing():
    """两个意图分数打平时归 chat：判错还带高置信度，比说"我不确定"更危险。"""
    result = classify(_body("分析并翻译这段"))
    assert result.intent == "chat"
    assert result.source == "rule"
    assert result.evidence.startswith("ambiguous:")
    assert result.confidence < 0.5


# ---------------------------------------------------------------------------
# 天花板：确定性拒绝必须发生在花钱之前
# ---------------------------------------------------------------------------


def test_per_call_cap_rejects_before_quota_is_reserved(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    with _client(settings) as client:
        # classify 上限 2000 token，这里约 2600。
        long_text = "请帮我分类打标判断标签：" + "库存数据 " * 1_200
        response = client.post(
            "/v1/chat/completions", json=_body(long_text), headers={"Authorization": f"Bearer {key}"}
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "WH-400-INTENT_TOKEN_CAP"

    db = Database(tmp_path / "hub_intent.db")
    rows = db.fetchall("SELECT status, intent, error_code FROM hub_request WHERE app_code = ?", (code,))
    db.close()
    # 拦截也要留痕：否则中台侧完全看不到"有多少请求被自己的策略挡住了"。
    assert rows and rows[0]["status"] == "rejected"
    assert rows[0]["intent"] == "classify"
    assert rows[0]["error_code"] == "WH-400-INTENT_TOKEN_CAP"


def test_per_call_cap_is_bypassed_by_explicit_declaration(tmp_path: Path):
    """同一个超长请求，声明成 analysis（上限 32000）就该放行——误判要能自救。"""
    settings, _code, key = _seed(tmp_path)
    with _client(settings) as client:
        long_text = "请帮我分类打标判断标签：" + "库存数据 " * 1_200
        response = client.post(
            "/v1/chat/completions",
            json=_body(long_text),
            headers={"Authorization": f"Bearer {key}", "X-Hub-Intent": "analysis"},
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Hub-Intent"] == "analysis"
        assert response.headers["X-Hub-Intent-Source"] == "header"


# ---------------------------------------------------------------------------
# 分灶预算
# ---------------------------------------------------------------------------


def _set_policy(db_path: Path, intent: str, **fields) -> None:
    db = Database(db_path)
    current = db.get_intent_policies()[intent]
    db.upsert_intent_policy(
        intent,
        label=current["label"],
        max_tokens_per_call=int(fields.get("cap", current["max_tokens_per_call"])),
        daily_token_budget=int(fields.get("budget", current["daily_token_budget"])),
        budget_action=str(fields.get("action", current["budget_action"])),
        allow_downgrade=int(fields.get("downgrade", current["allow_downgrade"])),
        enabled=int(fields.get("enabled", current["enabled"])),
    )
    db.close()


def test_intent_budget_reject_only_affects_that_intent(tmp_path: Path):
    """分灶的意义：一个业务烧超只掐它自己，别的意图照跑。"""
    settings, code, key = _seed(tmp_path)
    # 单次 mock 返回 10+2=12 token。预算给 13：第一次通得过，第二次就必然超。
    _set_policy(tmp_path / "hub_intent.db", "classify", budget=13, action="reject")

    with _client(settings) as client:
        headers = {"Authorization": f"Bearer {key}", "X-Hub-Intent": "classify"}
        first = client.post("/v1/chat/completions", json=_body("分类打标"), headers=headers)
        assert first.status_code == 200, first.text
        second = client.post("/v1/chat/completions", json=_body("分类打标"), headers=headers)
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "WH-429-QUOTA_EXCEEDED"
        assert "意图 classify" in second.json()["error"]["message"]

        # 换个意图，额度完全不受影响。
        other = client.post(
            "/v1/chat/completions", json=_body("你好"), headers={"Authorization": f"Bearer {key}", "X-Hub-Intent": "chat"}
        )
        assert other.status_code == 200, other.text

    db = Database(tmp_path / "hub_intent.db")
    rejected = db.fetchall(
        "SELECT error_code, overage FROM hub_request WHERE app_code = ? AND status = 'rejected'", (code,)
    )
    db.close()
    assert rejected and rejected[0]["overage"] == "intent_budget"


def test_intent_budget_warn_passes_but_marks_overage(tmp_path: Path):
    settings, _code, key = _seed(tmp_path)
    _set_policy(tmp_path / "hub_intent.db", "classify", budget=1, action="warn")
    with _client(settings) as client:
        headers = {"Authorization": f"Bearer {key}", "X-Hub-Intent": "classify"}
        assert client.post("/v1/chat/completions", json=_body("分类打标"), headers=headers).status_code == 200
        second = client.post("/v1/chat/completions", json=_body("分类打标"), headers=headers)
        assert second.status_code == 200
        assert second.headers["X-Hub-Overage"].startswith("intent_budget_warned")


# ---------------------------------------------------------------------------
# 降档豁免
# ---------------------------------------------------------------------------


def test_copy_intent_refuses_to_downgrade_when_quota_exhausted(tmp_path: Path):
    """文案直接发到平台上，降档产出会当着买家的面出现——宁可 429。"""
    settings, code, key = _seed(tmp_path)
    db = Database(tmp_path / "hub_intent.db")
    for period in ("day", "month"):
        db.upsert_quota(
            code,
            period,
            token_limit=1,
            cost_limit_usd=0,
            rpm_limit=0,
            tpm_limit=0,
            overage_policy="degrade",
            downgrade_model="cheap-model",
        )
    db.close()

    with _client(settings) as client:
        response = client.post(
            "/v1/chat/completions",
            json=_body("给这个产品写 listing 标题和卖点"),
            headers={"Authorization": f"Bearer {key}", "X-Hub-Intent": "copy"},
        )
        assert response.status_code == 429, response.text
        assert "不允许降档" in response.json()["error"]["message"]

        # 同一时刻，允许降档的意图仍然能拿到结果（只是模型降了一档）。
        allowed = client.post(
            "/v1/chat/completions",
            json=_body("你好"),
            headers={"Authorization": f"Bearer {key}", "X-Hub-Intent": "chat"},
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.headers["X-Hub-Overage"] == "degraded"
        assert allowed.headers["X-Hub-Model"] == "cheap-model"


# ---------------------------------------------------------------------------
# 管理端
# ---------------------------------------------------------------------------


def test_admin_can_read_and_update_intent_policies(tmp_path: Path):
    settings, _code, key = _seed(tmp_path)
    with _client(settings) as client:
        admin = {"X-Hub-Admin-Token": ADMIN}
        listing = client.get("/admin/intents", headers=admin)
        assert listing.status_code == 200
        intents = {item["intent"]: item for item in listing.json()["data"]["intents"]}
        assert set(intents) == {"classify", "extract", "reply", "translate", "copy", "analysis", "tool_use", "chat"}
        assert intents["analysis"]["max_tokens_per_call"] == 32_000
        assert intents["copy"]["allow_downgrade"] == 0

        updated = client.put("/admin/intents/classify", json={"max_tokens_per_call": 1234}, headers=admin)
        assert updated.status_code == 200
        assert updated.json()["data"]["max_tokens_per_call"] == 1234

        assert client.put("/admin/intents/nope", json={}, headers=admin).status_code == 400
        assert client.put("/admin/intents/classify", json={"max_tokens_per_call": -1}, headers=admin).status_code == 400

        mapping = client.put(
            "/admin/intents/map",
            json={"agent_map": {"my_agent": "copy"}},
            headers=admin,
        )
        assert mapping.status_code == 200
        assert mapping.json()["data"] == {"my_agent": "copy"}
        assert client.put(
            "/admin/intents/map", json={"agent_map": {"x": "not_an_intent"}}, headers=admin
        ).status_code == 400

        # 未带令牌必须 401：意图策略能决定"谁会先被掐"，不是可公开的信息。
        assert client.get("/admin/intents").status_code == 401


def test_intent_stats_and_config_are_consistent_with_requests(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    with _client(settings) as client:
        for text, intent in (("分类打标", "classify"), ("你好", "chat"), ("你好", None)):
            headers = {"Authorization": f"Bearer {key}"}
            if intent:
                headers["X-Hub-Intent"] = intent
            assert client.post("/v1/chat/completions", json=_body(text), headers=headers).status_code == 200

        time.sleep(0.2)  # 等写队列刷盘（间隔 20ms）
        stats = client.get("/admin/intents/stats", params={"days": 1}, headers={"X-Hub-Admin-Token": ADMIN})
        assert stats.status_code == 200
        items = {item["intent"]: item for item in stats.json()["data"]["items"]}
        assert items["classify"]["requests"] == 1
        assert items["chat"]["requests"] == 2
        assert items["classify"]["sources"] == {"header": 1}

        config = client.get("/admin/config", headers={"X-Hub-Admin-Token": ADMIN})
        assert config.status_code == 200
        data = config.json()["data"]
        # 配置必须按"改了要不要重启"分开：混在一起人就会改错地方。
        assert "restart_required" in data and "hot_reloadable" in data
        assert "daily_tokens" in data["hot_reloadable"]["quota_defaults"]
        assert "X-Hub-Intent" in data["headers"]


def test_intent_field_is_persisted_and_filterable(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    with _client(settings) as client:
        client.post(
            "/v1/chat/completions",
            json=_body("给这个产品写 listing 卖点"),
            headers={"Authorization": f"Bearer {key}"},
        )
        time.sleep(0.2)  # 等写队列刷盘（间隔 20ms）
        found = client.get(
            "/admin/requests",
            params={"intent": "copy", "intent_source": "rule"},
            headers={"X-Hub-Admin-Token": ADMIN},
        )
        assert found.status_code == 200
        items = found.json()["data"]["items"]
        assert len(items) == 1
        assert items[0]["intent"] == "copy"
        assert items[0]["intent_source"] == "rule"
        # 证据也要落库：没有证据的判定，事后没人敢改规则。
        assert items[0]["intent_evidence"]
