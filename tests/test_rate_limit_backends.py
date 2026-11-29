"""Redis 共享限流后端。

为什么需要它：生产是 HPA 3–8 副本，进程内令牌桶的真实上限 = 配置值 × 副本数，
限流本来是防爆破的，按副本数打折之后这层保护就名不副实了。

这里用假客户端验证三件事，不连真 Redis：
1. 键前缀与参数透传正确（Lua 脚本拿到的是"每秒速率"而不是"每分钟"，
   这个换算错了不会报错，只会让限流宽 60 倍——必须有用例盯着）；
2. 脚本返回 [1, 0] / [0, n] 能被正确翻译成 (bool, retry_after)；
3. Redis 抛任何异常时降级为进程内并标记 degraded，**不拒绝请求**。

第 3 条是刻意的取舍：限流是保护措施，让它因为"计数后端挂了"而全站 429，
等于把监控组件的故障放大成业务全停。
"""

from __future__ import annotations

import pytest

from core.obs.ratelimit import RateLimiter, RedisRateLimiter, build_limiter


class FakeScript:
    """记录调用参数的假脚本。返回什么由用例注入。"""

    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.result = result if result is not None else [1, 0]
        self.error = error

    def __call__(self, *, keys, args):
        self.calls.append({"keys": keys, "args": args})
        if self.error is not None:
            raise self.error
        return self.result


class FakeRedis:
    def __init__(self, script: FakeScript) -> None:
        self.script = script
        self.pings = 0
        self.ping_ok = True

    def register_script(self, _source: str) -> FakeScript:
        return self.script

    def ping(self) -> bool:
        self.pings += 1
        if not self.ping_ok:
            raise ConnectionError("redis down")
        return True


def _limiter(script: FakeScript, *, per_minute: int = 600) -> tuple[RedisRateLimiter, FakeRedis]:
    client = FakeRedis(script)
    return RedisRateLimiter(per_minute, "redis://fake/0", client=client), client


def test_uses_per_second_rate_and_burst():
    script = FakeScript()
    limiter, _ = _limiter(script, per_minute=600)
    limiter.allow("u1")
    keys, args = script.calls[0]["keys"], script.calls[0]["args"]
    assert keys == ["wh:rl:u1"]
    # 600/min → 10/s。写成 600 不会报错，只会让限流宽 60 倍。
    assert args[0] == pytest.approx(10.0)
    assert args[1] == limiter.burst
    # 第三个参数是时间覆盖；不给 now 时必须是 0，让 Lua 用 Redis 的 TIME
    assert args[2] == 0


def test_now_override_is_passed_through():
    script = FakeScript()
    limiter, _ = _limiter(script)
    limiter.allow("u1", now=1234.5)
    assert script.calls[0]["args"][2] == 1234.5


def test_allowed_and_retry_are_translated():
    script = FakeScript(result=[0, 7])
    limiter, _ = _limiter(script)
    allowed, retry = limiter.allow("u1")
    assert allowed is False
    assert retry == 7


def test_custom_prefix_isolates_environments():
    script = FakeScript()
    client = FakeRedis(script)
    limiter = RedisRateLimiter(60, "redis://fake/0", prefix="wh:rl:staging", client=client)
    limiter.allow("u1")
    assert script.calls[0]["keys"] == ["wh:rl:staging:u1"]


def test_redis_failure_degrades_to_memory_instead_of_failing():
    script = FakeScript(error=ConnectionError("connection refused"))
    limiter, _ = _limiter(script, per_minute=60)
    # 后端挂了，请求必须照常放行（降级），不能 429
    allowed, _ = limiter.allow("u1", now=0)
    assert allowed is True
    stats = limiter.stats()
    assert stats["degraded"] is True
    assert stats["errors"] == 1
    assert stats["degraded_calls"] == 1


def test_degraded_bucket_still_limits_within_process():
    """降级不等于关闭：同一进程内仍然按令牌桶封顶，只是口径变成单副本。"""
    script = FakeScript(error=RuntimeError("boom"))
    limiter, _ = _limiter(script, per_minute=60)
    burst = limiter.burst
    assert sum(1 for _ in range(burst) if limiter.allow("u1", now=0)[0]) == burst
    assert limiter.allow("u1", now=0)[0] is False


def test_ping_reports_backend_health_without_raising():
    script = FakeScript()
    limiter, client = _limiter(script)
    assert limiter.ping() is True
    client.ping_ok = False
    assert limiter.ping() is False
    assert limiter.stats()["errors"] == 1


def test_build_limiter_picks_backend_by_config():
    redis_backed = build_limiter(60, backend="redis", url="redis://x/0")
    assert isinstance(redis_backed, RedisRateLimiter)
    memory = build_limiter(60, backend="memory")
    assert isinstance(memory, RateLimiter)
    # 配了 redis 但没给 URL：退回内存实现而不是启动即崩（prod 档位由配置校验负责拦）
    assert isinstance(build_limiter(60, backend="redis", url=""), RateLimiter)
