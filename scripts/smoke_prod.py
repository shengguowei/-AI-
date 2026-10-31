"""生产级能力端到端冒烟（需要服务已启动）：运行 → 链路 → 时间线 → 人工修订 → 并发冲突 → 告警闭环 → 黄金指标。

用法：
    make dev                                   # 另开一个终端先起服务
    .venv/Scripts/python.exe scripts/smoke_prod.py

这一步是**真 HTTP 调用**，不是 TestClient —— 它能抓到 TestClient 抓不到的时序问题：
依赖收尾在响应之后才跑，客户端拿到 200 立刻回查链路可能查不到数据。
"""

import json
import os
import urllib.error
import urllib.request

B = "http://127.0.0.1:8000/api/v1"
_TOKEN: str | None = None


def _token() -> str:
    """对运行中的服务要先登录。冒烟脚本用 admin 账号，口令可用环境变量覆盖。"""
    global _TOKEN
    if _TOKEN:
        return _TOKEN
    password = os.getenv("SMOKE_PASSWORD", "Demo@2026")
    request = urllib.request.Request(
        B + "/auth/login",
        method="POST",
        data=json.dumps({"username": "admin", "password": password}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:
            _TOKEN = json.load(response)["data"]["token"]
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"登录失败（{exc.code}）：请确认 admin 口令，或设置 SMOKE_PASSWORD") from exc
    return _TOKEN


def call(method, path, body=None, role="admin"):
    req = urllib.request.Request(
        B + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


# 1) 跑 Agent
status, env = call("POST", "/agents/inventory_risk/run", {"input": {"sku": "SKU-A"}})
if env.get("error"):
    raise SystemExit(f"运行失败：{env['error']}")
run = env["data"]
rid = run["run_id"]
print("1) run:", status, "run_id", rid[:14], "duration_ms", env["meta"]["duration_ms"],
      "degraded", run["degraded"])
print("   结论:", run["conclusion"][:44].replace("\n", " "))

# 2) 链路
status, env = call("GET", f"/observability/trace/{rid}", role="viewer")
span = env["data"]["summary"]
print("2) trace:", status, "spans", span["span_count"], "kinds", span["kinds"],
      "failed", span["failed_count"], "degraded", span.get("degraded_count"), "slowest", span["slowest_span"])

# 3) 事件时间线
status, env = call("GET", f"/observability/runs/{rid}/timeline", role="viewer")
print("3) timeline:", status, "events", len(env["data"]["events"]))

# 4) 人工修订
ops = [
    {"op": "set_conclusion", "value": {
        "conclusion": "经现场盘点复核，SKU-A 可售 300 件属实，断货风险由红色降为黄色，建议延后 7 天补货。"}},
    {"op": "add_risk", "value": {
        "detail": "该供应商近两月短装 2 次，补货需加 3 天缓冲", "impact": "到货延迟 3 天"}},
    {"op": "add_evidence", "value": {
        "claim": "现场实盘可售 300 件", "value": 300, "unit": "件",
        "source_table": "manual_count", "source_pk": "PD-2026-0912",
        "basis": "仓管张伟 2026-10-29 现场复盘并签字"}},
]
status, env = call("POST", f"/runs/{rid}/revisions",
                   {"expected_revision": 0, "reason": "现场盘点确认数量无误，补充人工核实情况", "ops": ops},
                   role="approver")
rev = env.get("data") or {}
print("4) revise:", status, "revision_no", rev.get("revision_no"), "run_status", rev.get("run_status"),
      "affected_actions", (env.get("meta") or {}).get("affected_actions"))

# 5) 乐观锁：用过期版本号再提交必须 409
status, env = call("POST", f"/runs/{rid}/revisions",
                   {"expected_revision": 0, "reason": "并发覆盖测试，应该被拦住", "ops": ops},
                   role="approver")
print("5) conflict:", status, (env.get("error") or {}).get("code"))

# 6) 修订历史 + diff
status, env = call("GET", f"/runs/{rid}/revisions", role="viewer")
print("6) history:", status, "revisions", len(env["data"]["items"]))
status, env = call("GET", f"/runs/{rid}/diff?from_no=0&to_no=1", role="viewer")
diff = env["data"]
print("   diff:", status, "变更字段", sorted(diff.keys()))

# 7) 运行输出带修订痕迹
status, env = call("GET", f"/runs/{rid}", role="viewer")
out = env["data"]
print("7) output revision_no:", out.get("revision_no"), "by", out.get("revised_by"),
      "| 人工证据", sum(1 for e in out["evidence"] if e.get("manual")))

# 8) 告警闭环
status, env = call("GET", "/observability/alerts", role="viewer")
items = env["data"]["items"]
print("8) alerts:", status, "unacked", len(items))
if items:
    no = items[0]["alert_no"]
    status, env = call("POST", f"/observability/alerts/{no}/ack", {"note": "已确认，现场复核后手动关闭"}, role="operator")
    print("   ack:", status, (env.get("data") or {}).get("status") or (env.get("error") or {}).get("code"))
    status, env = call("POST", f"/observability/alerts/{no}/close", {}, role="operator")
    print("   close:", status, (env.get("data") or {}).get("status") or (env.get("error") or {}).get("code"))

# 9) 黄金指标
status, env = call("GET", "/observability/summary?window_minutes=120", role="viewer")
m = env["data"]
r, t = m["runs"], m["tools"]
print("9) summary:", status, "runs", r["total"], "成功率", r["success_rate"], "P95", r["p95_ms"], "ms",
      "| 工具", t["total"], "失败率", t["fail_rate"], "| 告警", m["alerts"].get("open"),
      "| 修订", m["revisions"])
