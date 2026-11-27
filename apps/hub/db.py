"""中台库：8 张表 + 单写者批量写入。

为什么是 SQLite 独立库而不是主系统的 `wh.db`：
- 中台要能在主系统停机时独立运行，反之亦然；
- 流水写入是高频追加，与业务库放一起会争抢同一把写锁（SQLite 单库单写）。

为什么写入要排队：
一次模型调用 3–8 秒，请求结束后写 1 条 request + N 条 attempt。直写会在压测时
把事件循环卡在 fsync 上；批量写把"每次请求一次 fsync"降为"每 200ms 一次"。
队列满时退化为同步单条写——用变慢换账目完整，这是刻意的背压方向。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("hub.db")

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_app (
    code       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_key (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    app_code   TEXT NOT NULL REFERENCES hub_app(code),
    key_prefix TEXT NOT NULL,
    key_hash   TEXT NOT NULL UNIQUE,
    status     TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_hub_key_app ON hub_key(app_code);

CREATE TABLE IF NOT EXISTS hub_quota (
    app_code        TEXT NOT NULL REFERENCES hub_app(code),
    period          TEXT NOT NULL CHECK (period IN ('day', 'month')),
    token_limit     INTEGER NOT NULL DEFAULT 0,
    cost_limit_usd  REAL NOT NULL DEFAULT 0,
    rpm_limit       INTEGER NOT NULL DEFAULT 0,
    tpm_limit       INTEGER NOT NULL DEFAULT 0,
    overage_policy  TEXT NOT NULL DEFAULT 'degrade'
                    CHECK (overage_policy IN ('degrade', 'reject', 'warn')),
    downgrade_model TEXT,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (app_code, period)
);

-- 结算后的持久化副本：用于对账与重建 Redis 计数，不承担每请求的判定。
CREATE TABLE IF NOT EXISTS hub_usage_counter (
    app_code        TEXT NOT NULL,
    period_key      TEXT NOT NULL,
    tokens_in       INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    requests        INTEGER NOT NULL DEFAULT 0,
    cost_usd        REAL NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (app_code, period_key)
);

CREATE TABLE IF NOT EXISTS hub_request (
    request_id     TEXT PRIMARY KEY,
    trace_id       TEXT NOT NULL,
    app_code       TEXT NOT NULL,
    agent          TEXT,
    model_requested TEXT,
    model_used     TEXT,
    provider       TEXT,
    status         TEXT NOT NULL,
    http_status    INTEGER,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0,
    cost_usd       REAL NOT NULL DEFAULT 0,
    token_source   TEXT NOT NULL DEFAULT 'usage',
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    overage        TEXT,
    -- 意图四列：判定结果、依据来源、置信度、证据。
    -- 只存判定结论而不存证据，事后没人能解释"为什么这条算 analysis"，
    -- 也就没人敢动规则——加了等于白加。
    intent            TEXT,
    intent_source     TEXT,
    intent_confidence REAL,
    intent_evidence   TEXT,
    prompt_digest  TEXT,
    prompt_chars   INTEGER NOT NULL DEFAULT 0,
    client_ip      TEXT,
    error_code     TEXT,
    stream         INTEGER NOT NULL DEFAULT 0,
    idem_replay    INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hub_request_trace ON hub_request(trace_id);
CREATE INDEX IF NOT EXISTS idx_hub_request_created ON hub_request(created_at);
CREATE INDEX IF NOT EXISTS idx_hub_request_app ON hub_request(app_code, created_at);

CREATE TABLE IF NOT EXISTS hub_attempt (
    request_id  TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    model       TEXT,
    provider    TEXT,
    status      TEXT,
    http_status INTEGER,
    error_code  TEXT,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    unmetered   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (request_id, seq)
);

CREATE TABLE IF NOT EXISTS hub_pricing (
    model_prefix      TEXT PRIMARY KEY,
    input_usd_per_m   REAL NOT NULL,
    output_usd_per_m  REAL NOT NULL,
    source            TEXT NOT NULL DEFAULT 'table',
    updated_at        TEXT NOT NULL
);

-- 动态模型注册：控制台添加的模型，不重启即可路由。
--
-- 为什么不直接让运维改 .env：env 改动要重启进程，而"加一个模型"是运营动作、
-- 不是发版动作。与 env 声明的关系是**增量**而非覆盖——env 里的模型照旧有效，
-- 这张表只补 env 没声明的那些。
CREATE TABLE IF NOT EXISTS hub_model (
    model_id       TEXT PRIMARY KEY,
    provider       TEXT NOT NULL,
    upstream_model TEXT NOT NULL DEFAULT '',
    display_name   TEXT NOT NULL DEFAULT '',
    context_window INTEGER NOT NULL DEFAULT 0,
    enabled        INTEGER NOT NULL DEFAULT 1,
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hub_idempotency (
    app_code       TEXT NOT NULL,
    idem_key       TEXT NOT NULL,
    request_hash   TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('in_flight', 'done', 'done_no_body', 'failed')),
    lease_until    TEXT,
    hub_request_id TEXT,
    response_json  TEXT,
    expires_at     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (app_code, idem_key)
);
CREATE INDEX IF NOT EXISTS idx_hub_idem_expires ON hub_idempotency(expires_at);

-- 意图策略：把"这次调用在干什么"变成可管控的维度。
-- 三处用途：单请求天花板 / 降档豁免 / 意图日预算（分灶吃饭）。
CREATE TABLE IF NOT EXISTS hub_intent_policy (
    intent             TEXT PRIMARY KEY,
    label              TEXT NOT NULL,
    max_tokens_per_call INTEGER NOT NULL DEFAULT 0,  -- 0 = 不限
    daily_token_budget INTEGER NOT NULL DEFAULT 0,   -- 0 = 不单独限制
    budget_action      TEXT NOT NULL DEFAULT 'warn'
                       CHECK (budget_action IN ('warn', 'reject')),
    allow_downgrade    INTEGER NOT NULL DEFAULT 1,
    enabled            INTEGER NOT NULL DEFAULT 1,
    updated_at         TEXT NOT NULL
);

-- agent 名 → 意图。放在库里而不是代码里，是为了让运维能加映射而不用发版。
CREATE TABLE IF NOT EXISTS hub_intent_map (
    agent      TEXT PRIMARY KEY,
    intent     TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

REQUEST_COLUMNS = (
    "request_id", "trace_id", "app_code", "agent", "model_requested", "model_used",
    "provider", "status", "http_status", "tokens_in", "tokens_out", "cost_usd",
    "token_source", "latency_ms", "overage", "intent", "intent_source",
    "intent_confidence", "intent_evidence", "prompt_digest", "prompt_chars",
    "client_ip", "error_code", "stream", "idem_replay", "created_at",
)

ATTEMPT_COLUMNS = (
    "request_id", "seq", "model", "provider", "status", "http_status",
    "error_code", "latency_ms", "tokens_in", "tokens_out", "unmetered", "created_at",
)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    """线程安全的薄封装。所有方法都是同步的，异步层用 `asyncio.to_thread` 调。

    读写分两条连接：WAL 下读者不会挡住写者，反之亦然。这不是优化，是必需——
    实测本机一批 40 条流水提交要 0.5–1.6 秒，如果认证查询和写事务共用一把锁，
    每个新请求都要排在 fsync 后面，吞吐会掉到个位数。
    """

    def __init__(self, path: Path | str, *, synchronous: str = "NORMAL") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._read_lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._read_conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0, isolation_level=None)
        self._read_conn.row_factory = sqlite3.Row
        sync = synchronous.upper()
        if sync not in {"OFF", "NORMAL", "FULL"}:
            sync = "NORMAL"
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            # NORMAL 而不是 FULL：WAL 下事务仍然原子且不会写坏库，区别只是掉电时
            # 可能丢最后一批（≤200ms 的流水）。FULL 在本机实测 0.5–1.6s/批，
            # 会把网关吞吐压到个位数——用不可接受的可用性换极小的丢数窗口，不划算。
            self._conn.execute(f"PRAGMA synchronous={sync}")
        with self._read_lock:
            self._read_conn.execute("PRAGMA query_only=ON")
            self._read_conn.execute("PRAGMA busy_timeout=5000")
        # 动态模型表很小（几十行），但**每条请求**都要查一次。
        # 用进程内字典顶掉这次 I/O，写操作时整体置空——比给表加索引更有效，
        # 因为省掉的是连接获取与 SQL 解析，而不只是扫描。
        self._model_cache: dict[str, dict] | None = None

    # ---- 基础 -----------------------------------------------------------
    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._ensure_columns()
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._conn.commit()

    def _ensure_columns(self) -> None:
        """给已存在的库补列。

        `CREATE TABLE IF NOT EXISTS` 只保证"表在"，不会给旧表加字段。中台是
        长期跑的，升级时库里已经有几万条流水，不能让运维删库重建——所以用
        `table_info` 判断缺哪列再 ADD。按列判断而不是按版本号判断：
        版本号只能挡一次，重放或并行升级时容易把同一列加两遍。
        """
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(hub_request)")}
        for column, ddl in (
            ("intent", "TEXT"),
            ("intent_source", "TEXT"),
            ("intent_confidence", "REAL"),
            ("intent_evidence", "TEXT"),
        ):
            if column not in existing:
                self._conn.execute(f"ALTER TABLE hub_request ADD COLUMN {column} {ddl}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_hub_request_intent ON hub_request(intent, created_at)")
        self.seed_intents()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        with self._read_lock:
            self._read_conn.close()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur.rowcount

    def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._read_lock:
            rows = self._read_conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def fetchone(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    # ---- 批量写入（单写者） ---------------------------------------------
    def write_batch(self, items: list[tuple[str, dict]]) -> int:
        if not items:
            return 0
        requests = [payload for kind, payload in items if kind == "request"]
        attempts = [payload for kind, payload in items if kind == "attempt"]
        counters = [payload for kind, payload in items if kind == "counter"]
        written = 0
        with self._lock:
            try:
                with self._conn:  # 一个事务，要么全进要么全不进
                    if requests:
                        written += self._insert_many("hub_request", REQUEST_COLUMNS, requests)
                    if attempts:
                        written += self._insert_many("hub_attempt", ATTEMPT_COLUMNS, attempts)
                    if counters:
                        written += self._upsert_counters(counters)
            except sqlite3.Error:
                log.exception("hub 流水批量写入失败，batch=%d", len(items))
                raise
        return written

    def _upsert_counters(self, rows: list[dict]) -> int:
        """计数表是可重建的副本，但必须与流水同事务落库——否则对账永远差一截。"""
        sql = """
            INSERT INTO hub_usage_counter
                (app_code, period_key, tokens_in, tokens_out, requests, cost_usd, reserved_tokens, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(app_code, period_key) DO UPDATE SET
                tokens_in = hub_usage_counter.tokens_in + excluded.tokens_in,
                tokens_out = hub_usage_counter.tokens_out + excluded.tokens_out,
                requests = hub_usage_counter.requests + excluded.requests,
                cost_usd = hub_usage_counter.cost_usd + excluded.cost_usd,
                updated_at = excluded.updated_at
        """
        self._conn.executemany(
            sql,
            [
                (
                    row["app_code"],
                    row["period_key"],
                    int(row.get("tokens_in", 0)),
                    int(row.get("tokens_out", 0)),
                    int(row.get("requests", 1)),
                    float(row.get("cost_usd", 0.0)),
                    row.get("updated_at") or utcnow(),
                )
                for row in rows
            ],
        )
        return len(rows)

    def _insert_many(self, table: str, columns: tuple[str, ...], rows: list[dict]) -> int:
        placeholders = ", ".join("?" for _ in columns)
        sql = f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
        cursor = self._conn.executemany(sql, [tuple(row.get(col) for col in columns) for row in rows])
        if cursor.rowcount != len(rows):
            log.warning("hub %s 有 %d 条重复主键被忽略（预期 %d）", table, len(rows) - cursor.rowcount, len(rows))
        return cursor.rowcount

    # ---- 应用与密钥 -----------------------------------------------------
    # ---- 模型注册（动态） -----------------------------------------------
    def list_models(self, *, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM hub_model"
        if enabled_only:
            sql += " WHERE enabled = 1"
        return self.fetchall(sql + " ORDER BY model_id")

    def model_map(self) -> dict[str, dict]:
        """model_id → 行。带进程内缓存。

        调用点在网关热路径上（每条请求一次），所以缓存重建用「首次读填满、
        写入时整体置空」而不是逐条失效：模型表只有几十行，重建代价可以忽略，
        而逐条失效要维护依赖关系，反而容易漏。
        """
        cache = self._model_cache
        if cache is None:
            cache = {row["model_id"]: row for row in self.list_models()}
            self._model_cache = cache
        return cache

    def get_model(self, model_id: str) -> dict | None:
        return self.model_map().get(model_id)

    def upsert_model(
        self,
        *,
        model_id: str,
        provider: str,
        upstream_model: str = "",
        display_name: str = "",
        context_window: int = 0,
        enabled: bool = True,
        note: str = "",
    ) -> dict:
        now = utcnow()
        self.execute(
            """
            INSERT INTO hub_model
                (model_id, provider, upstream_model, display_name, context_window, enabled, note, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_id) DO UPDATE SET
                provider = excluded.provider,
                upstream_model = excluded.upstream_model,
                display_name = excluded.display_name,
                context_window = excluded.context_window,
                enabled = excluded.enabled,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (
                model_id,
                provider,
                upstream_model or model_id,
                display_name or model_id,
                int(context_window or 0),
                1 if enabled else 0,
                note,
                now,
                now,
            ),
        )
        self._model_cache = None
        return self.get_model(model_id) or {}

    def delete_model(self, model_id: str) -> bool:
        removed = self.execute("DELETE FROM hub_model WHERE model_id = ?", (model_id,))
        self._model_cache = None
        return removed > 0

    def list_apps(self) -> list[dict]:
        return self.fetchall(
            """
            SELECT a.code, a.name, a.status, a.created_at,
                   (SELECT COUNT(*) FROM hub_key k WHERE k.app_code = a.code AND k.status = 'active') AS active_keys
            FROM hub_app a ORDER BY a.created_at
            """
        )

    def get_app(self, code: str) -> dict | None:
        return self.fetchone("SELECT * FROM hub_app WHERE code = ?", (code,))

    def create_app(self, code: str, name: str) -> dict:
        now = utcnow()
        self.execute(
            "INSERT INTO hub_app (code, name, status, created_at) VALUES (?, ?, 'active', ?)",
            (code, name, now),
        )
        return {"code": code, "name": name, "status": "active", "created_at": now}

    def create_key(self, app_code: str, prefix: str, hashed: str, expires_at: str | None = None) -> dict:
        now = utcnow()
        self.execute(
            "INSERT INTO hub_key (app_code, key_prefix, key_hash, status, created_at, expires_at) "
            "VALUES (?, ?, ?, 'active', ?, ?)",
            (app_code, prefix, hashed, now, expires_at),
        )
        return {"app_code": app_code, "key_prefix": prefix, "status": "active", "created_at": now, "expires_at": expires_at}

    def find_key(self, hashed: str) -> dict | None:
        return self.fetchone(
            """
            SELECT k.id, k.app_code, k.key_prefix, k.status, k.expires_at, a.name AS app_name, a.status AS app_status
            FROM hub_key k JOIN hub_app a ON a.code = k.app_code
            WHERE k.key_hash = ?
            """,
            (hashed,),
        )

    def list_keys(self, app_code: str) -> list[dict]:
        return self.fetchall(
            "SELECT id, app_code, key_prefix, status, created_at, expires_at FROM hub_key "
            "WHERE app_code = ? ORDER BY id DESC",
            (app_code,),
        )

    # ---- 配额 -----------------------------------------------------------
    def get_quotas(self, app_code: str) -> dict[str, dict]:
        rows = self.fetchall("SELECT * FROM hub_quota WHERE app_code = ?", (app_code,))
        return {row["period"]: row for row in rows}

    def upsert_quota(
        self,
        app_code: str,
        period: str,
        *,
        token_limit: int,
        cost_limit_usd: float,
        rpm_limit: int,
        tpm_limit: int,
        overage_policy: str,
        downgrade_model: str | None,
    ) -> None:
        self.execute(
            """
            INSERT INTO hub_quota (app_code, period, token_limit, cost_limit_usd, rpm_limit, tpm_limit,
                                   overage_policy, downgrade_model, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(app_code, period) DO UPDATE SET
                token_limit = excluded.token_limit,
                cost_limit_usd = excluded.cost_limit_usd,
                rpm_limit = excluded.rpm_limit,
                tpm_limit = excluded.tpm_limit,
                overage_policy = excluded.overage_policy,
                downgrade_model = excluded.downgrade_model,
                updated_at = excluded.updated_at
            """,
            (app_code, period, token_limit, cost_limit_usd, rpm_limit, tpm_limit, overage_policy, downgrade_model, utcnow()),
        )

    # ---- 意图策略 -------------------------------------------------------
    def seed_intents(self) -> None:
        """首次启动写入默认策略与 agent 映射。

        用 `INSERT OR IGNORE` 而不是覆盖：运维调过的数字，不能因为一次重启
        就回到出厂值。要恢复默认得显式走管理端。
        """
        from apps.hub.intent import DEFAULT_AGENT_MAP, DEFAULT_POLICIES  # 局部导入避免循环依赖

        now = utcnow()
        for intent, spec in DEFAULT_POLICIES.items():
            self._conn.execute(
                "INSERT OR IGNORE INTO hub_intent_policy "
                "(intent, label, max_tokens_per_call, daily_token_budget, budget_action, "
                "allow_downgrade, enabled, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    intent,
                    spec["label"],
                    int(spec["cap"]),
                    int(spec["budget"]),
                    spec["action"],
                    int(spec["downgrade"]),
                    now,
                ),
            )
        for agent, intent in DEFAULT_AGENT_MAP.items():
            self._conn.execute(
                "INSERT OR IGNORE INTO hub_intent_map (agent, intent, updated_at) VALUES (?, ?, ?)",
                (agent, intent, now),
            )

    def get_intent_policies(self) -> dict[str, dict]:
        rows = self.fetchall("SELECT * FROM hub_intent_policy ORDER BY rowid")
        return {row["intent"]: row for row in rows}

    def upsert_intent_policy(
        self,
        intent: str,
        *,
        label: str,
        max_tokens_per_call: int,
        daily_token_budget: int,
        budget_action: str,
        allow_downgrade: int,
        enabled: int,
    ) -> None:
        self.execute(
            """
            INSERT INTO hub_intent_policy (intent, label, max_tokens_per_call, daily_token_budget,
                                           budget_action, allow_downgrade, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(intent) DO UPDATE SET
                label = excluded.label,
                max_tokens_per_call = excluded.max_tokens_per_call,
                daily_token_budget = excluded.daily_token_budget,
                budget_action = excluded.budget_action,
                allow_downgrade = excluded.allow_downgrade,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                intent,
                label,
                max_tokens_per_call,
                daily_token_budget,
                budget_action,
                allow_downgrade,
                enabled,
                utcnow(),
            ),
        )

    def get_intent_map(self) -> dict[str, str]:
        return {row["agent"]: row["intent"] for row in self.fetchall("SELECT agent, intent FROM hub_intent_map")}

    def replace_intent_map(self, mapping: dict[str, str]) -> None:
        """整表替换：映射是个小集合，逐条增删会让"删掉一条"没有接口可用。"""
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM hub_intent_map")
                now = utcnow()
                for agent, intent in mapping.items():
                    self._conn.execute(
                        "INSERT INTO hub_intent_map (agent, intent, updated_at) VALUES (?, ?, ?)",
                        (agent, intent, now),
                    )

    def intent_stats(self, since: str) -> list[dict]:
        """按意图聚合：调用数、token、成本、错误率、平均延迟、来源分布。

        这是意图层唯一"能被验证"的出口——如果 analysis 的成本占比高得离谱，
        要么真是分析贵，要么是判定把别的请求吞进来了，两种都得看数据说话。
        """
        rows = self.fetchall(
            """
            SELECT COALESCE(intent, 'unknown') AS intent,
                   COUNT(*) AS requests,
                   SUM(tokens_in) AS tokens_in,
                   SUM(tokens_out) AS tokens_out,
                   SUM(cost_usd) AS cost_usd,
                   SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
                   SUM(CASE WHEN status NOT IN ('ok', 'cache_hit') THEN 1 ELSE 0 END) AS failed,
                   AVG(latency_ms) AS avg_latency_ms
            FROM hub_request WHERE created_at >= ?
            GROUP BY 1 ORDER BY cost_usd DESC
            """,
            (since,),
        )
        sources = self.fetchall(
            """
            SELECT COALESCE(intent, 'unknown') AS intent, COALESCE(intent_source, 'none') AS source, COUNT(*) AS n
            FROM hub_request WHERE created_at >= ? GROUP BY 1, 2
            """,
            (since,),
        )
        by_intent: dict[str, dict] = {}
        for row in sources:
            by_intent.setdefault(row["intent"], {})[row["source"]] = row["n"]
        for row in rows:
            row["cost_usd"] = round(float(row["cost_usd"] or 0), 6)
            row["avg_latency_ms"] = int(row["avg_latency_ms"] or 0)
            row["sources"] = by_intent.get(row["intent"], {})
        return rows

    # ---- 流水读取 -------------------------------------------------------
    def get_request(self, request_id: str) -> dict | None:
        return self.fetchone("SELECT * FROM hub_request WHERE request_id = ?", (request_id,))

    def get_attempts(self, request_id: str) -> list[dict]:
        return self.fetchall("SELECT * FROM hub_attempt WHERE request_id = ? ORDER BY seq", (request_id,))

    # ---- 幂等 -----------------------------------------------------------
    def begin_idempotent(
        self,
        app_code: str,
        idem_key: str,
        request_hash: str,
        request_id: str,
        lease_until: str,
        expires_at: str,
    ) -> tuple[str, dict | None]:
        """返回 (状态, 记录)。状态：claimed / in_flight / replay / mismatch。

        判定放在一个 `BEGIN IMMEDIATE` 事务里：先读后写如果不在同一事务，
        两个并发请求会同时看到"没有记录"，然后各执行一次。
        """
        now = utcnow()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM hub_idempotency WHERE app_code = ? AND idem_key = ?",
                    (app_code, idem_key),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO hub_idempotency (app_code, idem_key, request_hash, status, lease_until, "
                        "hub_request_id, response_json, expires_at, created_at) "
                        "VALUES (?, ?, ?, 'in_flight', ?, ?, NULL, ?, ?)",
                        (app_code, idem_key, request_hash, lease_until, request_id, expires_at, now),
                    )
                    self._conn.execute("COMMIT")
                    return "claimed", None
                record = dict(row)
                if record["request_hash"] != request_hash:
                    self._conn.execute("COMMIT")
                    return "mismatch", record
                if record["status"] in {"done", "done_no_body"}:
                    self._conn.execute("COMMIT")
                    return "replay", record
                if record["status"] == "in_flight" and (record["lease_until"] or "") > now:
                    self._conn.execute("COMMIT")
                    return "in_flight", record
                # failed 或租约过期：允许接管。租约是幂等键唯一的"自动解锁"手段，
                # 少了它，进程崩溃会让这个 key 永久占位。
                self._conn.execute(
                    "UPDATE hub_idempotency SET status = 'in_flight', lease_until = ?, hub_request_id = ?, "
                    "response_json = NULL, expires_at = ? WHERE app_code = ? AND idem_key = ?",
                    (lease_until, request_id, expires_at, app_code, idem_key),
                )
                self._conn.execute("COMMIT")
                return "claimed", record
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def finish_idempotent(
        self,
        app_code: str,
        idem_key: str,
        request_id: str,
        status: str,
        response_json: str | None,
        expires_at: str,
    ) -> None:
        self.execute(
            "UPDATE hub_idempotency SET status = ?, hub_request_id = ?, response_json = ?, "
            "lease_until = NULL, expires_at = ? WHERE app_code = ? AND idem_key = ?",
            (status, request_id, response_json, expires_at, app_code, idem_key),
        )

    def fail_idempotent(self, app_code: str, idem_key: str, expires_at: str) -> None:
        """失败只改状态，保留原 request_id：这条记录仍然是"发生过什么"的证据。"""
        self.execute(
            "UPDATE hub_idempotency SET status = 'failed', lease_until = NULL, expires_at = ? "
            "WHERE app_code = ? AND idem_key = ?",
            (expires_at, app_code, idem_key),
        )

    def get_idempotency(self, app_code: str, idem_key: str) -> dict | None:
        return self.fetchone(
            "SELECT * FROM hub_idempotency WHERE app_code = ? AND idem_key = ?", (app_code, idem_key)
        )

    # ---- 流水检索与聚合 -------------------------------------------------
    def search_requests(self, filters: dict, *, limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if filters.get("app"):
            clauses.append("app_code = ?")
            params.append(filters["app"])
        if filters.get("status"):
            clauses.append("status = ?")
            params.append(filters["status"])
        if filters.get("overage"):
            clauses.append("overage = ?")
            params.append(filters["overage"])
        if filters.get("model"):
            clauses.append("(model_requested = ? OR model_used = ?)")
            params.extend([filters["model"], filters["model"]])
        if filters.get("provider"):
            clauses.append("provider = ?")
            params.append(filters["provider"])
        if filters.get("trace_id"):
            clauses.append("trace_id = ?")
            params.append(filters["trace_id"])
        if filters.get("agent"):
            clauses.append("agent = ?")
            params.append(filters["agent"])
        if filters.get("intent"):
            clauses.append("COALESCE(intent, 'unknown') = ?")
            params.append(filters["intent"])
        if filters.get("intent_source"):
            clauses.append("COALESCE(intent_source, 'none') = ?")
            params.append(filters["intent_source"])
        if filters.get("q"):
            # 只允许按 request_id 前缀检索：正文与错误信息都不该成为模糊搜索目标
            clauses.append("request_id LIKE ?")
            params.append(f"{filters['q']}%")
        if filters.get("from"):
            clauses.append("created_at >= ?")
            params.append(filters["from"])
        if filters.get("to"):
            clauses.append("created_at <= ?")
            params.append(filters["to"])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total_row = self.fetchone(f"SELECT COUNT(*) AS n FROM hub_request{where}", params)
        items = self.fetchall(
            f"SELECT * FROM hub_request{where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            [*params, min(int(limit), 500), max(int(offset), 0)],
        )
        return items, int((total_row or {}).get("n", 0))

    def usage_summary(self, *, since: str, until: str, group_by: str = "app") -> list[dict]:
        columns = {
            "app": "app_code",
            "model": "COALESCE(model_used, model_requested)",
            "provider": "provider",
            "intent": "COALESCE(intent, 'unknown')",
            "day": "substr(created_at, 1, 10)",
        }
        column = columns.get(group_by)
        if column is None:
            raise ValueError(f"不支持的 group_by：{group_by}")
        return self.fetchall(
            f"""
            SELECT {column} AS key,
                   COUNT(*) AS requests,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out,
                   COALESCE(SUM(cost_usd), 0) AS cost_usd,
                   SUM(CASE WHEN overage IS NOT NULL THEN 1 ELSE 0 END) AS overage_count,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count
            FROM hub_request
            WHERE created_at >= ? AND created_at <= ?
            GROUP BY key ORDER BY requests DESC
            """,
            (since, until),
        )

    def timeseries(self, *, since: str, until: str, bucket: str = "hour") -> list[dict]:
        width = 13 if bucket == "hour" else 10
        return self.fetchall(
            f"""
            SELECT substr(created_at, 1, {width}) AS bucket,
                   COUNT(*) AS requests,
                   COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens,
                   COALESCE(SUM(cost_usd), 0) AS cost_usd,
                   SUM(CASE WHEN overage IS NOT NULL THEN 1 ELSE 0 END) AS overage_count
            FROM hub_request
            WHERE created_at >= ? AND created_at <= ?
            GROUP BY bucket ORDER BY bucket
            """,
            (since, until),
        )

    def attempts_since(self, since: str) -> list[dict]:
        return self.fetchall(
            "SELECT provider, status, http_status, latency_ms FROM hub_attempt WHERE created_at >= ?", (since,)
        )

    def overview(self, *, day_since: str, month_since: str) -> dict:
        def totals(since: str) -> dict:
            row = self.fetchone(
                """
                SELECT COUNT(*) AS requests,
                       COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens,
                       COALESCE(SUM(cost_usd), 0) AS cost_usd,
                       SUM(CASE WHEN overage IS NOT NULL THEN 1 ELSE 0 END) AS overage_count,
                       SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected_count,
                       SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count
                FROM hub_request WHERE created_at >= ?
                """,
                (since,),
            )
            return row or {}

        return {"day": totals(day_since), "month": totals(month_since)}


class FallbackLog:
    """写库失败时的兜底：JSONL 追加，事后再补录。

    不静默吞掉——账目丢了却没人知道，是审计系统最不该犯的错。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, items: list[tuple[str, dict]]) -> None:
        if not items:
            return
        try:
            with self._lock, self.path.open("a", encoding="utf-8") as handle:
                for kind, payload in items:
                    handle.write(json.dumps({"kind": kind, "payload": payload}, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("hub 兜底 JSONL 写入失败，丢失 %d 条", len(items))


class WriteQueue:
    """单写者队列：请求结束不等待落库，消费者按批写。

    `submit()` 在队列满时退化为同步写（走线程，不阻塞事件循环），保证不丢账。
    """

    def __init__(
        self,
        db: Database,
        fallback: FallbackLog,
        *,
        maxsize: int = 2_000,
        batch_size: int = 100,
        interval_ms: int = 200,
    ) -> None:
        self._db = db
        self._fallback = fallback
        self._queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue(maxsize=maxsize)
        self._batch_size = max(batch_size, 1)
        self._interval = max(interval_ms, 1) / 1000
        self._task: asyncio.Task | None = None
        self._closed = False
        self.degraded = 0
        self.written = 0
        self.failed = 0

    @property
    def depth(self) -> int:
        """当前积压条数。暴露成属性而不是让调用方去摸 `_queue`：
        队列实现换成别的（比如有界 deque）时，指标端点不用跟着改。"""
        return self._queue.qsize()

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="hub-writer")

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            first = await self._queue.get()
            if first is None:
                self._queue.task_done()
                return
            batch = [first]
            deadline = loop.time() + self._interval
            while len(batch) < self._batch_size:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    item = await asyncio.wait_for(self._queue.get(), remaining)
                except TimeoutError:
                    break
                if item is None:
                    # 收到停止信号：先把手上的批次写完，再退出。
                    # 注意 batch 里每一条也要 task_done，否则 stop() 的 queue.join() 永远不返回。
                    self._queue.task_done()
                    await self._flush(batch)
                    for _ in batch:
                        self._queue.task_done()
                    return
                batch.append(item)
            await self._flush(batch)
            for _ in batch:
                self._queue.task_done()

    async def _flush(self, batch: list[tuple[str, dict]]) -> None:
        started = time.perf_counter()
        try:
            self.written += await asyncio.to_thread(self._db.write_batch, batch)
            elapsed_ms = (time.perf_counter() - started) * 1000
            if elapsed_ms > 50:
                log.warning("批量落库偏慢：%.0fms / %d 条", elapsed_ms, len(batch))
        except Exception:  # noqa: BLE001 - 落库失败不能让请求失败
            self.failed += len(batch)
            await asyncio.to_thread(self._fallback.append, batch)

    async def submit(self, kind: str, payload: dict) -> None:
        if self._closed:
            await self._flush([(kind, payload)])
            return
        try:
            self._queue.put_nowait((kind, payload))
        except asyncio.QueueFull:
            # 退化路径：宁可这一次请求慢几毫秒，也不丢一条流水。
            self.degraded += 1
            await self._flush([(kind, payload)])

    async def stop(self) -> None:
        """把队列里剩下的全部落库再退出，不丢账。"""
        if self._task is None:
            return
        self._closed = True
        await self._queue.join()
        self._queue.put_nowait(None)
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(self._task, timeout=5)
        self._task = None
