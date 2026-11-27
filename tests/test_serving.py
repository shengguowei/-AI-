"""静态托管面与安全响应头。

这一组用例针对的是「业务逻辑都对、但把服务挂到公网就会被扫」的那类问题。
最有代表性的是 SPA 兜底路由：为了让前端刷新不 404，通常写一个 `/{full_path:path}`
直接返回 index.html；顺手用同一个参数去拼静态文件，就等于给了任意文件读取。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.config import get_settings

ROOT = Path(__file__).resolve().parent.parent
STATIC_READY = (get_settings().static_dir / "index.html").exists()

needs_dist = pytest.mark.skipif(not STATIC_READY, reason="未构建前端（apps/web/dist 不存在）")


@needs_dist
def test_spa_fallback_does_not_read_files_outside_dist(client):
    """`..%2f` 拼接必须被拦下：返回首页 HTML，而不是把源码/数据库吐出来。"""
    for probe in (
        "/..%2f..%2f..%2fpyproject.toml",
        "/..%2f..%2f..%2fdata%2fwh.db",
        "/assets/../../core/config.py",
    ):
        response = client.get(probe)
        body = response.text
        # 命中兜底时返回的是首页，HTML 里不会出现这些内容
        assert "[project]" not in body, f"{probe} 读到了 pyproject.toml"
        assert "SQLite format 3" not in body, f"{probe} 读到了数据库文件"
        assert "class Settings" not in body, f"{probe} 读到了源码"
        assert response.status_code in (200, 404)


@needs_dist
def test_unknown_api_path_returns_json_404(client):
    """`/api/**` 不能被前端兜底吞成 200+HTML，否则调用方永远拿不到 404。"""
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    payload = response.json()
    assert payload["error"]["code"] == "WH-404-NOT_FOUND"
    assert payload["meta"]["trace_id"]


@needs_dist
def test_spa_fallback_still_serves_deep_links(client):
    """修完穿越之后，前端深链必须照旧可用（#p5 之前的那一段路径）。"""
    response = client.get("/p5")
    assert response.status_code == 200
    assert "<div id=\"root\">" in response.text


@needs_dist
def test_index_html_is_not_cached(client):
    """index.html 必须每次回源。

    它是唯一引用带哈希资源名的入口：被浏览器按启发式缓存住之后，
    重新构建的新页面就"进不了菜单"——代码明明在、页面就是没有，
    而现场看到的只是一个正常的旧系统。
    """
    for path in ("/", "/p42"):
        response = client.get(path)
        assert response.status_code == 200
        assert "no-cache" in response.headers.get("cache-control", ""), f"{path} 未禁缓存"


def test_security_headers_present(client):
    """基础安全响应头：缺了这些，等保/安全扫描会直接判不合规。"""
    response = client.get("/api/v1/health")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "strict-origin-when-cross-origin" == response.headers["Referrer-Policy"]
    # trace_id 必须回给调用方，否则报障时无从下手
    assert response.headers["X-Trace-Id"]


def test_csp_allows_self_and_inline_style_only(client):
    policy = client.get("/api/v1/health").headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in policy
    # antd 大量使用行内 style，禁掉会让整站样式失效
    assert "style-src 'self' 'unsafe-inline'" in policy
    # 但脚本绝不允许行内
    assert "script-src 'self'" in policy
    assert "script-src 'self' 'unsafe-inline'" not in policy
