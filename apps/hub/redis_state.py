"""Redis 连接与启动自检。

自检不是"锦上添花"，它是配额能不能成立的前提：`maxmemory-policy=allkeys-lru`
会让配额键在内存压力下被淘汰，表现是"配额静默重置"，页面上一切正常，只有账单
月底突然翻倍。所以在启动时把这类配置错误挡住，比事后对账便宜得多。
"""

from __future__ import annotations

import logging

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError, ResponseError

log = logging.getLogger("hub.redis")


class RedisConfigError(RuntimeError):
    """配置不合规：必须拒绝启动，不能带着错误的参数跑。"""


class RedisState:
    def __init__(
        self,
        url: str,
        *,
        require: bool = True,
        max_connections: int = 512,
        pool_timeout: float = 5.0,
    ) -> None:
        self.url = url
        self.require = require
        self.max_connections = max_connections
        self.pool_timeout = pool_timeout
        self._client: Redis | None = None
        self.warnings: list[str] = []

    @property
    def client(self) -> Redis:
        if self._client is None:
            raise RuntimeError("Redis 尚未连接")
        return self._client

    async def connect(self) -> None:
        # 用 BlockingConnectionPool 而不是默认池：默认池在连接用尽时立刻抛
        # MaxConnectionsError，等于"并发一高就 503"；阻塞池会让请求排队等一个
        # 连接（最多 pool_timeout 秒），这才是背压该有的样子。
        pool = BlockingConnectionPool.from_url(
            self.url,
            encoding="utf-8",
            decode_responses=True,
            # 5s 而不是 3s：高并发下事件循环调度会推迟协程唤醒，3s 容易把
            # "这一瞬间很忙"误判成"Redis 挂了"，进而 fail-closed 误伤正常请求。
            socket_connect_timeout=5,
            socket_timeout=5,
            health_check_interval=30,
            max_connections=max(1, self.max_connections),
            timeout=self.pool_timeout,
        )
        self._client = Redis(connection_pool=pool)
        await self.client.ping()

    async def selfcheck(self) -> dict:
        """逐项检查，返回检查结果；不合规抛 `RedisConfigError`。

        每一项都写清"违反了会怎样"，让看日志的人不用回来看方案。
        """
        checks: dict[str, object] = {"ok": True}
        try:
            await self.client.ping()
        except RedisError as exc:
            raise RedisConfigError(f"Redis 连接失败（{_mask(self.url)}）：{exc}") from exc

        version = "unknown"
        try:
            version = str((await self.client.info("server")).get("redis_version", "unknown"))
        except RedisError:
            pass
        checks["version"] = version

        policy = await self._read_policy(checks)
        if policy and policy != "noeviction":
            checks["ok"] = False
            raise RedisConfigError(
                f"maxmemory-policy={policy}，必须为 noeviction：淘汰键会静默重置配额，"
                "等于没有配额。修改方式见 deploy/docker-compose.hub.yml"
            )

        try:
            evicted = int((await self.client.info("stats")).get("evicted_keys", 0) or 0)
        except RedisError as exc:
            evicted = -1
            self.warnings.append(f"无法读取 evicted_keys：{exc}")
        checks["evicted_keys"] = evicted
        if evicted > 0:
            checks["ok"] = False
            raise RedisConfigError(
                f"evicted_keys={evicted}：已经发生过键淘汰，配额计数可能已失真。"
                "请扩容内存或改为 noeviction 后重启，再按流水重建计数"
            )

        aof_enabled = None
        try:
            persistence = await self.client.info("persistence")
            aof_enabled = int(persistence.get("aof_enabled", 0) or 0)
        except RedisError as exc:
            self.warnings.append(f"无法读取持久化状态：{exc}")
        checks["aof_enabled"] = aof_enabled
        if aof_enabled == 0:
            checks["ok"] = False
            raise RedisConfigError(
                "appendonly 未开启：重启会丢幂等键，同一请求可能被重复执行。"
                "请在 compose 中设置 --appendonly yes"
            )

        checks["warnings"] = list(self.warnings)
        return checks

    async def _read_policy(self, checks: dict) -> str | None:
        try:
            result = await self.client.config_get("maxmemory-policy")
        except ResponseError as exc:
            # 托管 Redis（如部分云厂商）禁用 CONFIG；无法读取不等于配置正确，
            # 但要因此拒绝启动会把合法部署挡在门外——记录警告，交给运维确认。
            self.warnings.append(f"无法读取 maxmemory-policy（{exc}），请人工确认其为 noeviction")
            checks["maxmemory_policy"] = "unreadable"
            return None
        except RedisError as exc:
            raise RedisConfigError(f"Redis 自检失败：{exc}") from exc
        policy = str((result or {}).get("maxmemory-policy", "")) or None
        checks["maxmemory_policy"] = policy
        return policy

    async def health(self) -> dict:
        if self._client is None:
            return {"ok": False, "error": "not_connected"}
        try:
            await self.client.ping()
            policy = str((await self.client.config_get("maxmemory-policy") or {}).get("maxmemory-policy", ""))
            evicted = int((await self.client.info("stats")).get("evicted_keys", 0) or 0)
            return {
                "ok": policy in {"noeviction", ""} and evicted == 0,
                "policy": policy,
                "evicted_keys": evicted,
                "pool_max": self.max_connections,
            }
        except RedisError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _mask(url: str) -> str:
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    _, _, host = rest.partition("@")
    return f"{scheme}://***@{host}"
