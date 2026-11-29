"""中台监测面板：六个视图、演示源隔离、写操作的前置条件。

断言的重点不是"接口通了"，而是三件容易悄悄坏掉的事：
1. 已注册但零流量的模型必须出现在矩阵里（否则用户以为没加成功）；
2. 演示数据只能写 `hub_demo.db`，绝不能碰真实流水库；
3. 没配管理令牌时，添加模型必须明确报"缺哪个变量"，而不是静默失败。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core import hub_monitor
from core.config import Settings

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _demo():
    settings = Settings.load()
    return hub_monitor.ensure_demo(settings.hub_demo_db_path)


# ---------------------------------------------------------------------------
# 只读连接
# ---------------------------------------------------------------------------


def test_open_readonly_returns_none_for_missing_file(tmp_path: Path):
    """库不存在是正常状态，不是异常：面板要能给出"还没开始记流水"而不是 500。"""
    assert hub_monitor.open_readonly(tmp_path / "nope.db") is None


def test_demo_db_is_separate_from_live(tmp_path: Path):
    """演示库与真实库必须是两个文件。合成数据一旦混进真实流水，
    "这个月花了多少"就再也说不清，且无法事后剥离。"""
    settings = Settings.load()
    assert settings.hub_demo_db_path != settings.hub_db_path
    assert settings.hub_demo_db_path.name == "hub_demo.db"


# ---------------------------------------------------------------------------
# 六个视图
# ---------------------------------------------------------------------------


def test_overview_reports_full_kpi_set(client):
    data = _get(client, "/ai/monitor/overview?hours=24&source=demo")
    current = data["current"]
    for key in ("calls", "tokens_in", "tokens_out", "cost_usd", "p95_ms", "p99_ms", "success_rate", "switch_rate"):
        assert key in current, key
    assert current["calls"] > 0
    assert current["p50_ms"] <= current["p95_ms"] <= current["p99_ms"]
    # 面板不产生 AI 结论，未配模型时也不该被标成"降级"
    assert data.get("degraded") is None or data["source"] == "demo"


def test_model_matrix_includes_zero_traffic_registered_model(client):
    """刚加完模型的用户第一反应是"加成功了吗"。看不到它就会重复添加。"""
    data = _get(client, "/ai/monitor/models?hours=24&source=demo")
    items = {item["model"]: item for item in data["items"]}
    assert items, "矩阵不能为空"
    assert "glm-4-flash" in items, "演示库里已注册但停用的模型必须出现"
    assert items["glm-4-flash"]["traffic"] is False
    assert items["glm-4-flash"]["calls"] == 0
    assert any(item["traffic"] for item in items.values())
    assert "can_write" in data


def test_trend_totals_match_buckets(client):
    data = _get(client, "/ai/monitor/trend?hours=24&source=demo")
    assert data["buckets"], "演示数据应覆盖 24 小时"
    assert set(data["totals"]) <= set(data["buckets"])
    # 每个分组的桶都必须能在 totals 里找到，否则前端画图会对不上 x 轴
    for series in data["series"].values():
        assert set(series) <= set(data["totals"])


def test_cost_attribution_matrix_is_rectangular(client):
    data = _get(client, "/ai/monitor/cost?hours=24&source=demo")
    rows, cols = len(data["agents"]), len(data["models"])
    assert rows and cols
    assert len(data["cost"]) == rows
    assert all(len(line) == cols for line in data["cost"])
    assert len(data["calls"]) == rows


def test_traces_carry_attempt_chain(client):
    """主备切换必须能看见：只记一个最终模型，等于把"换过模型"这件事抹掉了。"""
    data = _get(client, "/ai/monitor/traces?limit=60&source=demo")
    items = data["items"]
    assert items
    chained = [item for item in items if len(item["attempts"]) > 1]
    assert chained, "演示数据里应有主模型失败后换备的调用"
    assert chained[0]["attempts"][0]["seq"] == 1
    assert chained[0]["attempts"][1]["seq"] == 2


def test_quota_reports_ratio_within_range(client):
    data = _get(client, "/ai/monitor/quota?source=demo")
    assert data["items"]
    for item in data["items"]:
        if item["token_ratio"] is not None:
            assert 0 <= item["token_ratio"] <= 5
        if item["cost_ratio"] is not None:
            assert 0 <= item["cost_ratio"] <= 5


def test_health_lists_both_sources(client):
    data = _get(client, "/ai/monitor/health")
    names = {item["source"] for item in data["sources"]}
    assert names == {"live", "demo"}
    assert data["default"] == "live"


# ---------------------------------------------------------------------------
# 写操作的前置条件
# ---------------------------------------------------------------------------


def test_add_model_without_token_explains_missing_config(client):
    """没配令牌时必须说清缺哪个变量。静默失败会让运维去翻中台日志，
    而真正的原因在主系统的配置里。"""
    settings = Settings.load()
    assert not settings.hub_admin_token, "测试环境不应配中台管理令牌"

    response = client.post(
        f"{BASE}/ai/monitor/models",
        json={"model_id": "qwen-max", "provider": "deepseek"},
    )
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "WH-503-HUB-NOT-CONFIGURED"
    assert "HUB_ADMIN_TOKEN" in error["details"]["need"]


def test_monitor_endpoints_require_govern_permission(client, as_role):
    as_role("viewer")
    try:
        assert client.get(f"{BASE}/ai/monitor/overview?source=demo").status_code == 403
        assert client.get(f"{BASE}/ai/monitor/models?source=demo").status_code == 403
    finally:
        as_role("admin")


def test_invalid_source_is_rejected(client):
    """本项目把参数校验错误统一封成 400（`WH-400-INVALID-ARGUMENT`），
    而不是 FastAPI 默认的 422——前端只解一层错误信封，不该为参数错误单独分支。"""
    response = client.get(f"{BASE}/ai/monitor/overview?source=bogus")
    assert response.status_code == 400
    assert response.json()["error"]["code"].startswith("WH-400")


# ---------------------------------------------------------------------------
# 演示库的新鲜度
# ---------------------------------------------------------------------------


def test_ensure_demo_keeps_fresh_file(tmp_path: Path):
    """新鲜文件不该被重生成：每次进页面重铺 72 小时数据，图和数字就一直在跳。"""
    path = tmp_path / "hub_demo.db"
    hub_monitor.generate_demo(path)
    before = path.stat().st_mtime_ns
    hub_monitor.ensure_demo(path)
    assert path.stat().st_mtime_ns == before


def test_ensure_demo_regenerates_stale_file(tmp_path: Path):
    """数据滑出 24 小时查询窗口时必须重生成。

    放宽成"有文件就用"的后果：装好第二天打开面板，四张图全空，
    看起来像接口坏了——实际只是演示数据停在昨天。这条用例锁的是这个退化。
    """
    path = tmp_path / "hub_demo.db"
    hub_monitor.generate_demo(path)
    conn = sqlite3.connect(str(path))
    stale = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
    conn.execute("UPDATE hub_request SET created_at = ?", (stale,))
    conn.commit()
    conn.close()

    hub_monitor.ensure_demo(path)

    conn = sqlite3.connect(str(path))
    newest = conn.execute("SELECT MAX(created_at) FROM hub_request").fetchone()[0]
    conn.close()
    assert datetime.fromisoformat(newest) > datetime.now(UTC) - timedelta(hours=2)


def test_ensure_demo_recovers_from_broken_file(tmp_path: Path):
    """文件损坏时重生成，而不是把 sqlite 的错误抛到页面上。"""
    path = tmp_path / "hub_demo.db"
    path.write_bytes(b"not a database")
    hub_monitor.ensure_demo(path)
    assert path.stat().st_size > 0
    with sqlite3.connect(str(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hub_request").fetchone()[0] > 0
