"""限流：进程内令牌桶（单实例）与 Redis 共享令牌桶（多副本）。

为什么两种都要有：本地/单副本时引入 Redis 只为一个计数器不值当；但生产是
HPA 3–8 副本，进程内计数的真实上限 = 配置值 × 副本数——限流本来是防爆破与
防误刷的，按副本数打折之后这个保护就名不副实了。两种实现共用同一套语义
（令牌桶 + 突发容量），调用方不需要知道背后是哪一个。

限流维度刻意分成读/写两条：读接口（看板轮询）远比写接口（改库存、改结论）
密集，合成一个上限会让看板把写操作挤掉。

Redis 不可达时的策略是**降级到进程内**并计入 `degraded`：限流是保护措施，
让它因为"计数后端挂了"而拒绝全部请求，等于把监控组件的故障放大成业务全停。
降级期间上限退回单副本口径（比正常更松），这一点在 `/observability/health/ready`
里会如实报出来，不假装一切正常。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

# 令牌桶的 Lua 实现。要点：
# 1. 用 Redis 的 TIME 而不是客户端时间——多副本的机器时钟会有毫秒到秒级偏差，
#    用客户端时间会让同一秒内的两次请求算出不同的补充量，桶就不再是同一个桶。
# 2. 读-算-写在一段脚本里完成，天然原子；分成 GET 再 SET 会让并发请求读到同一个
#    旧值，突发容量被放大成"并发数"。
# 3. 键过期时间按"从空桶补满所需时间 + 60 秒"设置：长期不再出现的 actor
#    不该永久占一个键，但也不能在桶还有令牌时提前过期（那等于偷偷重置配额）。
_SCRIPT = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local override = tonumber(ARGV[3])
local now
if override and override > 0 then
  now = override
else
  local t = redis.call('TIME')
  now = tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil or ts == nil then
  tokens = burst
  ts = now
end
local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(burst, tokens + elapsed * rate)
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = math.ceil((1 - tokens) / rate)
  if retry < 1 then retry = 1 end
end
redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', key, math.ceil(burst / rate) + 60)
return {allowed, retry}
"""


class Limiter(Protocol):
    """调用方只依赖这个协议。"""

    backend: str

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int]: ...

    def stats(self) -> dict[str, Any]: ...


@dataclass
class Bucket:
    tokens: float
    updated_at: float


@dataclass
class RateLimiter:
    """进程内令牌桶。单实例部署的默认实现，也是 Redis 不可用时的降级路径。"""

    per_minute: int
    # 突发容量：允许短时间打满，但不能持续
    burst: int = field(default=0)
    backend: str = field(default="memory", init=False)

    def __post_init__(self) -> None:
        # 突发容量按 20 秒的量估算：//5（12 秒）对批量调用太紧，
        # 一次冒烟/场景回放就会被自己的限流挡住。
        self.burst = self.burst or max(self.per_minute // 3, 5)
        self._buckets: dict[str, Bucket] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        """返回 (是否放行, 建议的 Retry-After 秒数)。"""
        # 不能写 `now or monotonic()`：now=0 是合法时间戳，会被当成 None
        moment = now if now is not None else time.monotonic()
        rate_per_second = self.per_minute / 60.0
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = Bucket(tokens=float(self.burst), updated_at=moment)
                self._buckets[key] = bucket
            else:
                elapsed = max(moment - bucket.updated_at, 0)
                bucket.tokens = min(self.burst, bucket.tokens + elapsed * rate_per_second)
                bucket.updated_at = moment

            if bucket.tokens >= 1:
                bucket.tokens -= 1
                return True, 0
            missing = 1 - bucket.tokens
            retry_after = max(int(missing / rate_per_second) + 1, 1)
            return False, retry_after

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def stats(self) -> dict[str, Any]:
        return {"backend": "memory", "buckets": len(self._buckets), "degraded": False}


class RedisRateLimiter:
    """多副本共享的令牌桶。计数放 Redis，Lua 保证读改写原子。

    `client` 参数只为测试注入：生产走 `redis.Redis.from_url`。
    连接是惰性的——Redis 没起时应用仍应能启动（降级为进程内），
    而不是在 import 阶段就抛异常。
    """

    backend = "redis"

    def __init__(
        self,
        per_minute: int,
        url: str,
        *,
        burst: int = 0,
        prefix: str = "wh:rl",
        socket_timeout: float = 0.5,
        client: Any | None = None,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute 必须为正数")
        self.per_minute = per_minute
        self.burst = burst or max(per_minute // 3, 5)
        self.prefix = prefix
        self.url = url
        self.socket_timeout = socket_timeout
        self._client = client
        self._script = None
        self._lock = threading.Lock()
        self._fallback = RateLimiter(per_minute, burst=self.burst)
        # 计数用普通字段而不是每次读 Redis：stats() 会被 /metrics 高频调用，
        # 每次加锁读远端只会让指标抓取自己变成负载。
        self.errors = 0
        self.degraded_calls = 0
        self._degraded = False

    # ---- 连接 ----
    def _redis(self) -> Any:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                import redis  # 延迟导入：不用 Redis 的部署不该被它拖慢启动

                self._client = redis.Redis.from_url(
                    self.url,
                    socket_timeout=self.socket_timeout,
                    socket_connect_timeout=self.socket_timeout,
                    health_check_interval=30,
                )
        return self._client

    def _registered_script(self) -> Any:
        if self._script is None:
            # register_script 只做本地登记，首次调用才发 EVALSHA，NOSCRIPT 时自动回退 EVAL。
            # 不用裸 EVALSHA：Redis 重启后脚本缓存会丢，裸命令会持续失败。
            self._script = self._redis().register_script(_SCRIPT)
        return self._script

    # ---- 对外 ----
    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        rate_per_second = self.per_minute / 60.0
        try:
            result = self._registered_script()(
                keys=[f"{self.prefix}:{key}"],
                args=[rate_per_second, self.burst, now if now is not None else 0],
            )
        except Exception:  # noqa: BLE001 - 任何 Redis 故障都走降级，不让限流后端拖垮业务
            self.errors += 1
            self._degraded = True
            self.degraded_calls += 1
            return self._fallback.allow(key, now=now)
        self._degraded = False
        return bool(int(result[0])), max(int(result[1]), 0)

    def ping(self) -> bool:
        """就绪检查用。不抛异常：调用方要的是"通不通"，不是异常栈。"""
        try:
            self._redis().ping()
            return True
        except Exception:  # noqa: BLE001
            self.errors += 1
            return False

    def reset(self) -> None:
        """测试专用。生产不要调：它只清降级桶，不清 Redis 里的真实计数。"""
        self._fallback.reset()

    def stats(self) -> dict[str, Any]:
        return {
            "backend": "redis",
            "degraded": self._degraded,
            "errors": self.errors,
            "degraded_calls": self.degraded_calls,
        }


def build_limiter(per_minute: int, *, backend: str, url: str = "") -> Limiter:
    """按配置造限流器。

    backend=redis 但没给 URL 时退回内存实现，而不是抛异常——启动期抛异常会把
    "限流后端没配对"升级成"整个服务起不来"；这种组合由配置校验在 prod 拦下。
    """
    if backend == "redis" and url:
        return RedisRateLimiter(per_minute, url)
    return RateLimiter(per_minute)
