"""幂等键：Redis 抢占 + SQLite 兜底。

两层不是重复，而是各有分工：
- Redis `SET NX PX` 负责"同一瞬间只放一个进来"，它比任何数据库都快；
- SQLite 唯一主键负责"进程重启、Redis 被清空之后，仍然不会产生第二条完成记录"。

失败不缓存（一次瞬时超时不能变成这个 key 永远失败），`in_flight` 必须带租约
（进程崩溃后靠租约自动解锁），这两条比"实现得优雅"重要得多。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from apps.hub.config import Settings
from apps.hub.db import Database
from apps.hub.redis_state import RedisState
from apps.hub.scripts import Scripts

MAX_REPLAY_BYTES = 256 * 1024


@dataclass
class BeginResult:
    status: str  # claimed / in_flight / replay / mismatch
    record: dict | None = None


def request_hash(payload: dict) -> str:
    """同 key 换 body 必须能被发现：拿旧响应冒充新请求，比不幂等更危险。"""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _lease(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class IdempotencyService:
    def __init__(self, redis_state: RedisState, db: Database, scripts: Scripts | None, settings: Settings) -> None:
        self.redis = redis_state
        self.db = db
        self.scripts = scripts
        self.settings = settings

    def _lock_key(self, app_code: str, key: str) -> str:
        return f"hub:idem:{app_code}:{key}"

    async def begin(self, app_code: str, key: str, body_hash: str, request_id: str) -> BeginResult:
        lock = self._lock_key(app_code, key)
        if self.scripts is None:
            # 显式降级：只靠数据库事务。并发保护仍然成立（BEGIN IMMEDIATE 串行化），
            # 只是少了"不进数据库就挡住"的那一步。
            claimed = 1
        else:
            claimed = await self.scripts.claim(
                keys=[lock], args=[request_id, max(self.settings.idem_lease_seconds, 1) * 1000]
            )
        if not claimed:
            # 锁被占：可能正在跑，也可能已经完成但没来得及删锁——读一次库再决定。
            existing = self.db.get_idempotency(app_code, key)
            if existing and existing["status"] in {"done", "done_no_body"}:
                return BeginResult("replay", existing)
            return BeginResult("in_flight")

        status, record = self.db.begin_idempotent(
            app_code,
            key,
            body_hash,
            request_id,
            _lease(self.settings.idem_lease_seconds),
            _expire_at(self.settings.idem_ttl_hours),
        )
        if status in {"replay", "in_flight", "mismatch"}:
            # 我们刚抢到的锁不该挡住回放/别人，立刻释放。
            await self._release_lock(lock)
        return BeginResult(status, record)

    async def finish(self, app_code: str, key: str, request_id: str, body: dict | None) -> None:
        serialized: str | None = None
        status = "done"
        if body is not None:
            serialized = json.dumps(body, ensure_ascii=False)
            if len(serialized.encode()) > MAX_REPLAY_BYTES:
                # 大响应不存快照：撑库、且回放价值低。明确标成"回放不可用"，别假装能回。
                serialized, status = None, "done_no_body"
        self.db.finish_idempotent(
            app_code, key, request_id, status, serialized, _expire_at(self.settings.idem_ttl_hours)
        )
        await self._release_lock(self._lock_key(app_code, key))

    async def fail(self, app_code: str, key: str) -> None:
        self.db.fail_idempotent(app_code, key, _expire_at(self.settings.idem_ttl_hours))
        await self._release_lock(self._lock_key(app_code, key))

    async def _release_lock(self, lock: str) -> None:
        if self.scripts is None or self.redis._client is None:
            return
        try:
            await self.redis.client.delete(lock)
        except Exception:  # noqa: BLE001 - 锁会自己过期，删不掉不影响正确性
            pass


def _expire_at(hours: int) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="milliseconds")
