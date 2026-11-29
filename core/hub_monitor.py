"""AI 中台监测数据层：从 `hub.db` 只读出面板需要的六组视图。

三个设计约束：

1. **直读库而不是调中台管理接口**。中台 `/admin/usage/*` 只有聚合结果，拿不到
   单次调用的 attempt 瀑布，也算不出按模型的分位延迟；而这两样恰恰是排障时
   最先要看的东西。代价是多知道一个库路径，换来的是能一路点到单条调用。

2. **只读连接**。`mode=ro` + WAL：不打写锁，也不参与 `busy_timeout` 竞争。
   中台自己在写这个库，监测面板不能成为它的写侧干扰源。

3. **演示数据独立成库**。`hub_demo.db` 与 `hub.db` 互不相干。合成数据一旦混进
   真实流水，「这个月花了多少」就再也说不清了——这类污染事后无法剥离。
"""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# 面板只用到这四张表，所以演示库自己建一份最小 DDL，不依赖 `apps.hub` 的 SCHEMA。
# 依赖方向是 core → 无；core 反向 import apps 会让"配置层零业务依赖"这条规矩失效。
_DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_request (
    request_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    app_code TEXT NOT NULL,
    agent TEXT,
    model_requested TEXT NOT NULL,
    model_used TEXT,
    provider TEXT,
    status TEXT NOT NULL,
    http_status INTEGER,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    token_source TEXT,
    latency_ms INTEGER,
    overage TEXT,
    error_code TEXT,
    stream INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_attempt (
    request_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    model TEXT,
    provider TEXT,
    status TEXT NOT NULL,
    http_status INTEGER,
    error_code TEXT,
    latency_ms INTEGER,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    unmetered INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (request_id, seq)
);
CREATE TABLE IF NOT EXISTS hub_quota (
    app_code TEXT NOT NULL,
    period TEXT NOT NULL,
    token_limit INTEGER,
    cost_limit_usd REAL,
    rpm_limit INTEGER,
    tpm_limit INTEGER,
    overage_policy TEXT,
    downgrade_model TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (app_code, period)
);
CREATE TABLE IF NOT EXISTS hub_model (
    model_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    upstream_model TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    context_window INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_demo_req_created ON hub_request(created_at);
CREATE INDEX IF NOT EXISTS idx_demo_att_req ON hub_attempt(request_id);
"""


# --------------------------------------------------------------------------- #
# 连接与工具
# --------------------------------------------------------------------------- #


def open_readonly(path: Path) -> sqlite3.Connection | None:
    """打开只读连接。库不存在返回 None——这是正常状态，不是错误。

    `mode=ro` 而不是普通连接：面板没有任何写需求，给不了写权限就不给，
    省掉一类"监测工具把生产库改坏了"的事故。
    """
    if not Path(path).exists():
        return None
    uri = f"file:{Path(path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _since(hours: int) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="milliseconds")


def _pct(values: list[int], q: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = min(int(len(ordered) * q), len(ordered) - 1)
    return int(ordered[index])


def _num(value: Any) -> float:
    return float(value or 0)


def _window(conn: sqlite3.Connection, start: str, end: str | None = None) -> dict[str, Any]:
    """一个时间窗的汇总。`end` 为空表示到现在。"""
    where = "created_at >= ?"
    params: list[Any] = [start]
    if end:
        where += " AND created_at < ?"
        params.append(end)

    row = conn.execute(
        f"SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_in),0) AS tin, COALESCE(SUM(tokens_out),0) AS tout, "
        f"COALESCE(SUM(cost_usd),0) AS cost, "
        f"SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok, "
        f"SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
        f"SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected, "
        f"SUM(CASE WHEN model_used IS NOT NULL AND model_used != model_requested THEN 1 ELSE 0 END) AS switched "
        f"FROM hub_request WHERE {where}",
        params,
    ).fetchone()

    latencies = [
        int(item[0])
        for item in conn.execute(
            f"SELECT latency_ms FROM hub_request WHERE {where} AND latency_ms IS NOT NULL", params
        )
    ]
    calls = int(row["calls"] or 0)
    return {
        "calls": calls,
        "tokens_in": int(row["tin"] or 0),
        "tokens_out": int(row["tout"] or 0),
        "cost_usd": round(_num(row["cost"]), 6),
        "ok": int(row["ok"] or 0),
        "failed": int(row["failed"] or 0),
        "rejected": int(row["rejected"] or 0),
        "switched": int(row["switched"] or 0),
        "p50_ms": _pct(latencies, 0.50),
        "p95_ms": _pct(latencies, 0.95),
        "p99_ms": _pct(latencies, 0.99),
        "success_rate": round(int(row["ok"] or 0) / calls, 4) if calls else 0.0,
        "switch_rate": round(int(row["switched"] or 0) / calls, 4) if calls else 0.0,
    }


def _delta(current: float, previous: float) -> float | None:
    """环比。上期为 0 时返回 None 而不是 100%——
    "从 0 涨起来"的百分比没有意义，显示成 100% 会误导人以为翻了一倍。"""
    if not previous:
        return None
    return round((current - previous) / previous, 4)


# --------------------------------------------------------------------------- #
# 六组视图
# --------------------------------------------------------------------------- #


def overview(conn: sqlite3.Connection, hours: int = 24) -> dict[str, Any]:
    now = datetime.now(UTC)
    start = (now - timedelta(hours=hours)).isoformat(timespec="milliseconds")
    prev_start = (now - timedelta(hours=hours * 2)).isoformat(timespec="milliseconds")
    current = _window(conn, start)
    previous = _window(conn, prev_start, start)
    return {
        "window_hours": hours,
        "current": current,
        "previous": previous,
        "delta": {
            key: _delta(current[key], previous[key])
            for key in ("calls", "tokens_in", "tokens_out", "cost_usd", "p95_ms")
        },
    }


def model_matrix(conn: sqlite3.Connection, hours: int = 24, registered: list[dict] | None = None) -> list[dict]:
    """按模型聚合。**已注册但零流量的模型也会出现**（计数为 0）。

    这一条是刻意的：刚添加完模型的用户第一反应是"加成功了吗"，
    如果列表里看不到它，会以为没加上，然后重复添加。
    """
    start = _since(hours)
    rows = conn.execute(
        "SELECT model_used AS model, provider, COUNT(*) AS calls, COALESCE(SUM(tokens_in),0) AS tin, "
        "COALESCE(SUM(tokens_out),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost, "
        "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok, "
        "SUM(CASE WHEN status IN ('failed','rejected') THEN 1 ELSE 0 END) AS bad, "
        "SUM(CASE WHEN model_used != model_requested THEN 1 ELSE 0 END) AS switched, "
        "MAX(created_at) AS last_seen "
        "FROM hub_request WHERE created_at >= ? AND model_used IS NOT NULL "
        "GROUP BY model_used, provider ORDER BY cost DESC",
        (start,),
    ).fetchall()

    latencies: dict[str, list[int]] = {}
    for item in conn.execute(
        "SELECT model_used, latency_ms FROM hub_request "
        "WHERE created_at >= ? AND model_used IS NOT NULL AND latency_ms IS NOT NULL",
        (start,),
    ):
        latencies.setdefault(str(item["model_used"]), []).append(int(item["latency_ms"]))

    items: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        model = str(row["model"])
        calls = int(row["calls"] or 0)
        seen.add(model)
        items.append(
            {
                "model": model,
                "provider": row["provider"],
                "calls": calls,
                "tokens_in": int(row["tin"] or 0),
                "tokens_out": int(row["tout"] or 0),
                "cost_usd": round(_num(row["cost"]), 6),
                "success_rate": round(int(row["ok"] or 0) / calls, 4) if calls else 0.0,
                "error_rate": round(int(row["bad"] or 0) / calls, 4) if calls else 0.0,
                "switched": int(row["switched"] or 0),
                "p95_ms": _pct(latencies.get(model, []), 0.95),
                "last_seen": row["last_seen"],
                "registered": True,
                "traffic": True,
            }
        )

    for entry in registered or []:
        name = str(entry.get("model_id") or entry.get("id") or "")
        if not name or name in seen:
            continue
        items.append(
            {
                "model": name,
                "provider": entry.get("provider") or entry.get("owned_by"),
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "success_rate": 0.0,
                "error_rate": 0.0,
                "switched": 0,
                "p95_ms": 0,
                "last_seen": None,
                "registered": True,
                "traffic": False,
            }
        )
    return items


def trend(conn: sqlite3.Connection, hours: int = 24) -> dict[str, Any]:
    """按小时分桶。桶是 UTC 整点字符串，前端负责转本地时区显示。"""
    start = _since(hours)
    rows = conn.execute(
        "SELECT substr(created_at, 1, 13) AS bucket, model_used AS model, COUNT(*) AS calls, "
        "COALESCE(SUM(tokens_in + tokens_out),0) AS tokens, COALESCE(SUM(cost_usd),0) AS cost "
        "FROM hub_request WHERE created_at >= ? AND model_used IS NOT NULL "
        "GROUP BY bucket, model_used ORDER BY bucket",
        (start,),
    ).fetchall()

    buckets: list[str] = []
    totals: dict[str, dict[str, float]] = {}
    series: dict[str, dict[str, dict[str, float]]] = {}
    for row in rows:
        bucket = str(row["bucket"])
        model = str(row["model"])
        if bucket not in totals:
            buckets.append(bucket)
            totals[bucket] = {"calls": 0, "tokens": 0, "cost": 0.0}
        totals[bucket]["calls"] += int(row["calls"] or 0)
        totals[bucket]["tokens"] += int(row["tokens"] or 0)
        totals[bucket]["cost"] += _num(row["cost"])
        series.setdefault(model, {})[bucket] = {
            "calls": int(row["calls"] or 0),
            "tokens": int(row["tokens"] or 0),
            "cost": round(_num(row["cost"]), 6),
        }

    return {
        "buckets": buckets,
        "totals": {b: {**v, "cost": round(v["cost"], 6)} for b, v in totals.items()},
        "series": series,
    }


def cost_attribution(conn: sqlite3.Connection, hours: int = 24, limit: int = 12) -> dict[str, Any]:
    """Agent × 模型 的成本分布。排序后只留前 N 个 Agent 与模型，
    剩下的并成 "其他"——热力图超过 12×8 就读不出东西了。"""
    start = _since(hours)
    rows = conn.execute(
        "SELECT COALESCE(NULLIF(agent,''),'(未标注)') AS agent, model_used AS model, "
        "COALESCE(SUM(cost_usd),0) AS cost, COUNT(*) AS calls "
        "FROM hub_request WHERE created_at >= ? AND model_used IS NOT NULL "
        "GROUP BY agent, model_used",
        (start,),
    ).fetchall()

    agent_totals: dict[str, float] = {}
    model_totals: dict[str, float] = {}
    cells: dict[tuple[str, str], dict[str, float]] = {}
    for row in rows:
        agent, model = str(row["agent"]), str(row["model"])
        cost = _num(row["cost"])
        agent_totals[agent] = agent_totals.get(agent, 0.0) + cost
        model_totals[model] = model_totals.get(model, 0.0) + cost
        key = (agent, model)
        cell = cells.setdefault(key, {"cost": 0.0, "calls": 0})
        cell["cost"] += cost
        cell["calls"] += int(row["calls"] or 0)

    agents = [a for a, _ in sorted(agent_totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]]
    models = [m for m, _ in sorted(model_totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]]
    matrix = [
        [round(cells.get((a, m), {}).get("cost", 0.0), 6) for m in models]
        for a in agents
    ]
    calls_matrix = [
        [int(cells.get((a, m), {}).get("calls", 0)) for m in models]
        for a in agents
    ]
    return {"agents": agents, "models": models, "cost": matrix, "calls": calls_matrix}


def traces(conn: sqlite3.Connection, limit: int = 30, model: str | None = None) -> list[dict]:
    """最近的调用及其 attempt 链。attempt 一次性批量取，避免 N+1。"""
    where = ""
    params: list[Any] = []
    if model:
        where = " WHERE model_used = ?"
        params.append(model)
    rows = conn.execute(
        f"SELECT * FROM hub_request{where} ORDER BY created_at DESC LIMIT ?",
        (*params, limit),
    ).fetchall()
    if not rows:
        return []

    ids = [str(row["request_id"]) for row in rows]
    placeholders = ",".join("?" for _ in ids)
    attempts = conn.execute(
        f"SELECT * FROM hub_attempt WHERE request_id IN ({placeholders}) ORDER BY request_id, seq",
        ids,
    ).fetchall()
    grouped: dict[str, list[dict]] = {}
    for item in attempts:
        grouped.setdefault(str(item["request_id"]), []).append(
            {
                "seq": int(item["seq"]),
                "model": item["model"],
                "provider": item["provider"],
                "status": item["status"],
                "http_status": item["http_status"],
                "error_code": item["error_code"],
                "latency_ms": int(item["latency_ms"] or 0),
            }
        )

    return [
        {
            "request_id": row["request_id"],
            "trace_id": row["trace_id"],
            "agent": row["agent"] or "(未标注)",
            "model_requested": row["model_requested"],
            "model_used": row["model_used"],
            "provider": row["provider"],
            "status": row["status"],
            "tokens_in": int(row["tokens_in"] or 0),
            "tokens_out": int(row["tokens_out"] or 0),
            "cost_usd": round(_num(row["cost_usd"]), 6),
            "latency_ms": int(row["latency_ms"] or 0),
            "attempts": grouped.get(str(row["request_id"]), []),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def quotas(conn: sqlite3.Connection) -> list[dict]:
    """配额水位。用量从流水实时聚合，而不是读 `hub_usage_counter`——
    后者是异步批量写的，面板上会出现"明明跑了很多，进度条还是 0"。"""
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")

    rows = conn.execute("SELECT * FROM hub_quota ORDER BY app_code, period").fetchall()
    items: list[dict] = []
    for row in rows:
        period = str(row["period"])
        since = month_start if period == "month" else day_start
        used = conn.execute(
            "SELECT COALESCE(SUM(tokens_in + tokens_out),0) AS tokens, COALESCE(SUM(cost_usd),0) AS cost "
            "FROM hub_request WHERE app_code = ? AND created_at >= ?",
            (row["app_code"], since),
        ).fetchone()
        token_limit = row["token_limit"]
        cost_limit = row["cost_limit_usd"]
        tokens = int(used["tokens"] or 0)
        cost = _num(used["cost"])
        items.append(
            {
                "app_code": row["app_code"],
                "period": period,
                "tokens_used": tokens,
                "token_limit": int(token_limit) if token_limit else None,
                "token_ratio": round(tokens / token_limit, 4) if token_limit else None,
                "cost_used_usd": round(cost, 6),
                "cost_limit_usd": float(cost_limit) if cost_limit else None,
                "cost_ratio": round(cost / cost_limit, 4) if cost_limit else None,
                "rpm_limit": row["rpm_limit"],
                "tpm_limit": row["tpm_limit"],
                "overage_policy": row["overage_policy"],
                "downgrade_model": row["downgrade_model"],
            }
        )
    return items


def registered_models(conn: sqlite3.Connection) -> list[dict]:
    """动态注册表。面板的模型矩阵用它补零流量行，添加模型对话框也用它做去重提示。"""
    try:
        rows = conn.execute("SELECT * FROM hub_model ORDER BY model_id").fetchall()
    except sqlite3.Error:
        return []  # 老库还没这张表，按"没有动态模型"处理，不报错
    return [
        {
            "model_id": row["model_id"],
            "provider": row["provider"],
            "upstream_model": row["upstream_model"],
            "display_name": row["display_name"],
            "context_window": int(row["context_window"] or 0),
            "enabled": bool(row["enabled"]),
            "note": row["note"],
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# 演示库
# --------------------------------------------------------------------------- #

_DEMO_MODELS: tuple[tuple[str, str, float, int], ...] = (
    # (模型, 供应商, 单次成本量级, 延迟中位数)
    ("deepseek-chat", "deepseek", 0.00042, 1400),
    ("deepseek-reasoner", "deepseek", 0.00260, 6100),
    ("qwen-max", "dashscope", 0.00180, 2300),
    ("gpt-4o-mini", "openai", 0.00031, 1100),
    ("claude-3-5-sonnet", "anthropic", 0.00480, 3800),
)

_DEMO_AGENTS: tuple[tuple[str, int], ...] = (
    ("inventory_risk", 30),
    ("sales_diagnosis", 22),
    ("profit_attribution", 16),
    ("discrepancy", 12),
    ("aging_disposition", 9),
    ("returns_grading", 7),
    ("assistant", 4),
)

# 白天多、夜里少。真实流量的形状，用来看趋势图是否"像那么回事"。
_HOUR_WEIGHT = (1, 1, 1, 1, 1, 2, 3, 5, 8, 11, 13, 12, 9, 10, 13, 14, 12, 9, 7, 6, 4, 3, 2, 1)


def generate_demo(path: Path, *, hours: int = 72, seed: int = 20261127) -> None:
    """生成一份可重复的演示库。固定 seed：截图与文档里的数字能对上，
    否则每次刷新图都在变，没法拿来讲同一件事。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    rng = random.Random(seed)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_DEMO_SCHEMA)
        now = datetime.now(UTC)
        agent_pool = [name for name, weight in _DEMO_AGENTS for _ in range(weight)]
        model_pool = ["deepseek-chat"] * 46 + ["qwen-max"] * 20 + ["deepseek-reasoner"] * 16 + [
            "gpt-4o-mini"
        ] * 12 + ["claude-3-5-sonnet"] * 6
        price = {name: cost for name, _, cost, _ in _DEMO_MODELS}
        latency = {name: ms for name, _, _, ms in _DEMO_MODELS}
        provider = {name: prov for name, prov, _, _ in _DEMO_MODELS}

        requests: list[tuple] = []
        attempts: list[tuple] = []
        for hour_offset in range(hours, 0, -1):
            stamp_hour = now - timedelta(hours=hour_offset)
            # 权重按**本地时区**取，不是 UTC：使用者的直觉是"白天忙、夜里闲"，
            # 若按 UTC 排，在北京看到的会是"凌晨两点最忙"，一眼就假。
            weight = _HOUR_WEIGHT[stamp_hour.astimezone().hour]
            count = max(1, int(weight * rng.uniform(0.6, 1.4)))
            for _ in range(count):
                model = rng.choice(model_pool)
                agent = rng.choice(agent_pool)
                created = stamp_hour + timedelta(minutes=rng.randint(0, 59), seconds=rng.randint(0, 59))
                created_at = created.isoformat(timespec="milliseconds")
                request_id = f"req_{int(created.timestamp() * 1000):013d}{rng.randint(100, 999)}"
                base_latency = int(latency[model] * rng.uniform(0.55, 1.9))
                tokens_in = rng.randint(700, 3600)
                tokens_out = rng.randint(180, 900)

                roll = rng.random()
                # 12% 主模型失败后换备：这是 attempt 瀑布最有价值的场景
                if roll < 0.12:
                    backup = rng.choice([m for m, *_ in _DEMO_MODELS if m != model])
                    used = backup
                    status, http_status = "ok", 200
                    first_latency = int(base_latency * rng.uniform(0.2, 0.5))
                    attempts.append(
                        (
                            request_id, 1, model, provider[model], "upstream_error", 500,
                            "WH-500-UPSTREAM_ERROR", first_latency, tokens_in, 0, 0, created_at,
                        )
                    )
                    attempts.append(
                        (
                            request_id, 2, used, provider[used], "ok", 200, None,
                            int(latency[used] * rng.uniform(0.6, 1.5)), tokens_in, tokens_out, 0, created_at,
                        )
                    )
                    cost = round(price[used] * rng.uniform(0.7, 1.5), 6)
                    latency_total = first_latency + int(latency[used] * rng.uniform(0.6, 1.5))
                    overage = "fallback"
                    model_used = used
                elif roll < 0.17:
                    attempts.append(
                        (
                            request_id, 1, model, provider[model], "error", 429,
                            "WH-429-RATE_LIMITED", base_latency, tokens_in, 0, 1, created_at,
                        )
                    )
                    status, http_status = "failed", 429
                    cost, latency_total, overage = 0.0, base_latency, None
                    model_used = model
                elif roll < 0.20:
                    status, http_status = "rejected", 429
                    cost, latency_total, overage = 0.0, int(base_latency * 0.05), None
                    model_used = None
                else:
                    attempts.append(
                        (
                            request_id, 1, model, provider[model], "ok", 200, None,
                            base_latency, tokens_in, tokens_out, 0, created_at,
                        )
                    )
                    status, http_status = "ok", 200
                    cost = round(price[model] * rng.uniform(0.6, 1.7), 6)
                    latency_total, overage = base_latency, ("degrade" if rng.random() < 0.04 else None)
                    model_used = model

                requests.append(
                    (
                        request_id, f"tr_{request_id[4:]}", "wh-agent", agent, model, model_used,
                        provider.get(model_used) if model_used else None, status, http_status,
                        tokens_in, tokens_out, cost, "usage", latency_total, overage,
                        None if status == "ok" else "WH-500-UPSTREAM_ERROR", 0, created_at,
                    )
                )

        conn.executemany(
            "INSERT INTO hub_request (request_id, trace_id, app_code, agent, model_requested, model_used, "
            "provider, status, http_status, tokens_in, tokens_out, cost_usd, token_source, latency_ms, "
            "overage, error_code, stream, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            requests,
        )
        conn.executemany(
            "INSERT INTO hub_attempt (request_id, seq, model, provider, status, http_status, error_code, "
            "latency_ms, tokens_in, tokens_out, unmetered, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            attempts,
        )

        today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")
        conn.executemany(
            "INSERT OR REPLACE INTO hub_quota (app_code, period, token_limit, cost_limit_usd, rpm_limit, "
            "tpm_limit, overage_policy, downgrade_model, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                # 限额按"真实一天的用量"量级设：3 天约 110 万 token / 0.9 USD。
                # 定成千万级会让水位条永远贴着 0，等于这个区块什么都看不出来。
                ("wh-agent", "day", 620_000, 1.6, 600, 400_000, "degrade", "deepseek-chat", today),
                ("wh-agent", "month", 13_000_000, 32.0, 600, 400_000, "degrade", "deepseek-chat", month),
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO hub_model (model_id, provider, upstream_model, display_name, "
            "context_window, enabled, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("qwen-plus", "dashscope", "qwen-plus", "通义千问 Plus", 131072, 1, "演示：备用中档模型", today, today),
                ("glm-4-flash", "zhipu", "glm-4-flash", "智谱 Flash", 32768, 0, "演示：已停用", today, today),
            ],
        )
        conn.commit()
    finally:
        conn.close()


# 演示库超过这个时长没更新就重生成。取 6 小时：面板默认看「最近 24 小时」，
# 生成时铺的是「最近 72 小时」，留一天多的余量；再久就会滑出查询窗口。
_DEMO_STALE_HOURS = 6


def ensure_demo(path: Path) -> Path:
    """演示库不存在、或数据已经滑出查询窗口时，重生成一份。

    **为什么要判新旧，而不是"有文件就用"**：`generate_demo` 铺的是相对**生成那一刻**
    的最近 72 小时。文件放着不动，一天后「最近 24 小时」就滑到空区间——
    面板上四张图全空，看起来像接口坏了，实际是演示数据过期。
    这个坑先在测试里炸过一次（`test_trend_totals_match_buckets` 拿到空 buckets），
    真实使用中表现完全相同。

    读不到最新时间（表不存在、文件损坏）也当成过期处理：重生成比报错有用，
    因为这里唯一的作用就是"给面板一份能看的演示数据"。
    """
    target = Path(path)
    if target.exists() and not _demo_is_stale(target):
        return target
    generate_demo(target)
    return target


def _demo_is_stale(path: Path) -> bool:
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            newest = conn.execute("SELECT MAX(created_at) FROM hub_request").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    if not newest:
        return True
    try:
        stamp = datetime.fromisoformat(newest)
    except ValueError:
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamp) > timedelta(hours=_DEMO_STALE_HOURS)
