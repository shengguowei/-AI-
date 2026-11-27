"""AI 中台 P0 验收：认证、转发、重试、流水。

对应方案 §11：验收 1（无密钥 401）、4（500 后成功，两次尝试）、7（正文不落库）。
用 MockTransport 而不是真上游：这里要验证的是中台的判定与留痕，不是供应商今天是否可用。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.db import Database
from apps.hub.main import create_app
from apps.hub.security import generate_key

ADMIN = "test-admin-token"
PEPPER = "test-pepper"


def _settings(tmp_path: Path, *, require_redis: bool = False, retries: int = 1) -> Settings:
    return Settings(
        db_path=tmp_path / "hub.db",
        redis_url="redis://:hub_local_dev@127.0.0.1:6399/0",  # 故意指向关闭端口
        require_redis=require_redis,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        upstreams={
            "mock": Upstream(
                name="mock",
                base_url="https://upstream.test/v1",
                api_key="sk-test",
                models=("deepseek-chat",),
            )
        },
        default_upstream="mock",
        retries=retries,
        retry_backoff_ms=0,
        bootstrap_enabled=False,
    )


def _seed(tmp_path: Path) -> tuple[Settings, str]:
    settings = _settings(tmp_path)
    db = Database(settings.db_path)
    db.init_schema()
    db.create_app("wh-agent", "wh-agent")
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key("wh-agent", prefix, hashed)
    db.close()
    return settings, raw


def _chat_body(text: str = "库存还能撑几天？") -> dict:
    return {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "你是仓储分析助手"},
            {"role": "user", "content": text},
        ],
        "temperature": 0.2,
    }


def _ok_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "model": "deepseek-chat",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "约 6 天"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        },
    )


def _wait_for(fn, timeout: float = 3.0):
    """流水是异步落库的：测试必须等它真的落下去，而不是 sleep 一个魔法数字。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("等待流水落库超时")


@pytest.fixture()
def client_factory(tmp_path: Path):
    clients: list[TestClient] = []

    def build(handler, *, settings: Settings | None = None) -> TestClient:
        resolved = settings or _settings(tmp_path)
        app = create_app(resolved, transport=httpx.MockTransport(handler))
        test_client = TestClient(app)
        test_client.__enter__()
        clients.append(test_client)
        return test_client

    yield build
    for item in clients:
        item.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 验收 1：认证
# ---------------------------------------------------------------------------


def test_missing_key_is_401_and_never_calls_upstream(client_factory):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok_response()

    client = client_factory(handler)
    response = client.post("/v1/chat/completions", json=_chat_body())

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WH-401-UNAUTHORIZED"
    assert calls == [], "没有密钥就不该产生任何上游请求"


def test_wrong_key_is_401(client_factory):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不该被调用
        raise AssertionError("上游不应被调用")

    client = client_factory(handler)
    response = client.post(
        "/v1/chat/completions",
        json=_chat_body(),
        headers={"Authorization": "Bearer hk_not_a_real_key"},
    )
    assert response.status_code == 401


def test_dev_auth_header_alone_is_not_enough(client_factory):
    """中台只认 API Key：主系统的 X-Role 那套在网关这里无效。"""
    client = client_factory(lambda request: _ok_response())
    response = client.post("/v1/chat/completions", json=_chat_body(), headers={"X-Role": "admin"})
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 验收 4：上游 500 一次后成功
# ---------------------------------------------------------------------------


def test_retry_after_500_records_two_attempts(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return _ok_response()

    client = client_factory(handler, settings=settings)
    response = client.post(
        "/v1/chat/completions", json=_chat_body(), headers={"Authorization": f"Bearer {key}"}
    )

    assert response.status_code == 200, response.text
    assert len(calls) == 2
    assert response.headers["X-Hub-Attempts"] == "2"
    assert response.headers["X-Hub-Provider"] == "mock"
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "约 6 天"
    assert body["hub"]["tokens_in"] == 120
    assert body["hub"]["attempts"] == 2

    request_id = response.headers["X-Hub-Request-Id"]
    db = client.app.state.db
    record = _wait_for(lambda: db.get_request(request_id))
    assert record["status"] == "ok"
    assert record["http_status"] == 200
    assert record["tokens_in"] == 120 and record["tokens_out"] == 30
    assert record["prompt_digest"] and len(record["prompt_digest"]) == 12
    assert record["client_ip"] is not None

    attempts = db.get_attempts(request_id)
    assert [a["seq"] for a in attempts] == [1, 2]
    assert attempts[0]["status"] == "upstream_error" and attempts[0]["http_status"] == 500
    assert attempts[1]["status"] == "ok"


def test_all_attempts_fail_returns_502(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    client = client_factory(handler, settings=settings)
    response = client.post(
        "/v1/chat/completions", json=_chat_body(), headers={"Authorization": f"Bearer {key}"}
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "WH-502-UPSTREAM_UNAVAILABLE"

    db = client.app.state.db
    record = _wait_for(lambda: db.get_request(response.headers["X-Hub-Request-Id"]))
    assert record["status"] == "failed"
    assert record["cost_usd"] == 0
    assert len(db.get_attempts(record["request_id"])) == 2


def test_upstream_4xx_is_passed_through_without_retry(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "model not found"}})

    client = client_factory(handler, settings=settings)
    response = client.post(
        "/v1/chat/completions", json=_chat_body(), headers={"Authorization": f"Bearer {key}"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-UPSTREAM_REJECTED"
    assert len(calls) == 1, "4xx 重试只会把同一个错误再犯一次"


# ---------------------------------------------------------------------------
# 验收 7（提前奠基）：正文不落库
# ---------------------------------------------------------------------------


def test_prompt_text_never_reaches_database(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)
    secret_sentence = "这是一段只该存在于请求体里的业务原文-品牌X-成本价17.3"

    client = client_factory(lambda request: _ok_response(), settings=settings)
    response = client.post(
        "/v1/chat/completions",
        json=_chat_body(secret_sentence),
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 200

    db = client.app.state.db
    request_id = response.headers["X-Hub-Request-Id"]
    record = _wait_for(lambda: db.get_request(request_id))
    assert record["prompt_chars"] == len("你是仓储分析助手") + 1 + len(secret_sentence)

    dump = json.dumps(db.fetchall("SELECT * FROM hub_request"), ensure_ascii=False)
    assert secret_sentence not in dump
    assert "品牌X" not in dump
    assert "成本价17.3" not in dump


# ---------------------------------------------------------------------------
# 其他 P0 行为
# ---------------------------------------------------------------------------


def test_models_endpoint_lists_catalog(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response(), settings=settings)
    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200
    assert any(item["id"] in {"deepseek-chat", "mock:deepseek-chat"} for item in response.json()["data"])


def test_bad_payload_is_400_without_upstream_call(client_factory, tmp_path: Path):
    settings, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok_response()

    client = client_factory(handler, settings=settings)
    response = client.post("/v1/chat/completions", json={"messages": []}, headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-BAD_REQUEST"
    assert calls == []


def test_admin_requires_token_and_can_issue_key(client_factory, tmp_path: Path):
    settings, _ = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response(), settings=settings)

    assert client.get("/admin/apps").status_code == 401
    apps = client.get("/admin/apps", headers={"X-Hub-Admin-Token": ADMIN})
    assert apps.status_code == 200
    assert apps.json()["data"][0]["code"] == "wh-agent"

    issued = client.post("/admin/apps/wh-agent/keys", headers={"X-Hub-Admin-Token": ADMIN})
    assert issued.status_code == 201
    raw = issued.json()["data"]["key"]
    assert raw.startswith("hk_")
    # 明文只返回一次：再查列表只应有前缀
    keys = client.get("/admin/apps", headers={"X-Hub-Admin-Token": ADMIN}).json()["data"][0]["active_keys"]
    assert keys == 2

    works = client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
    assert works.status_code == 200


# ---------------------------------------------------------------------------
# 验收 22：运行中断 Redis 必须 fail-closed
# ---------------------------------------------------------------------------


def test_redis_outage_fails_closed(tmp_path: Path):
    import redis as sync_redis


    url = "redis://:hub_local_dev@127.0.0.1:6379/0"
    try:
        sync_redis.Redis.from_url(url, socket_timeout=1).ping()
    except Exception:  # noqa: BLE001
        pytest.skip("本机无 Redis，跳过 fail-closed 用例")

    settings = _settings(tmp_path, require_redis=True)
    settings.redis_url = url
    db = Database(settings.db_path)
    db.init_schema()
    db.create_app("wh-agent", "wh-agent")
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key("wh-agent", prefix, hashed)
    db.close()

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok_response()

    hub_app = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub_app) as http:
        # 模拟运行期断连：把客户端置空，等价于"Redis 不再可用"。
        # 不在测试里真的停容器——那会牵连同机其他用例与手工演示环境。
        hub_app.state.redis._client = None
        response = http.post(
            "/v1/chat/completions", json=_chat_body(), headers={"Authorization": f"Bearer {raw}"}
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "WH-503-STATE_UNAVAILABLE"
        assert calls == [], "Redis 不可用时不能放行到上游"
