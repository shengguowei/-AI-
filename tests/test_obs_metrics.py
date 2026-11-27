"""指标出口：/metrics 必须能被抓取端直接消费。

只验两件事，但都是真会出事的两件：
1. 返回的是 Prometheus 文本，不是被 SPA 兜底掉的 HTML（200 + HTML 比 404 更难发现）；
2. 配了口令就必须拦住不带口令的抓取。
"""

from __future__ import annotations


def test_metrics_endpoint_returns_prometheus_text(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    # 每一族都要有 TYPE，否则 Prometheus 会当成 untyped，告警规则写不了
    assert "# TYPE wh_up gauge" in body
    assert "wh_up 1" in body
    assert "# TYPE wh_agent_runs_window_total gauge" in body
    assert "# TYPE wh_alerts_open gauge" in body
    # 降级不能混进失败：这行必须独立存在
    assert 'status="degraded"' in body


def test_token_check_semantics():
    from core.obs import prometheus

    # 没配口令：内网/同机部署，直接放行
    assert prometheus.authorized("", "") is True
    # 配了口令：必须一字不差，空值不算通过
    assert prometheus.authorized("s3cret", "") is False
    assert prometheus.authorized("s3cret", "wrong") is False
    assert prometheus.authorized("s3cret", "s3cret") is True
