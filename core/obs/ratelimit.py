"""进程内令牌桶限流。

为什么不用 Redis：单实例部署时引入 Redis 只为一个计数器不值当；接口抽象成
`RateLimiter`，将来多实例换成 Redis 实现即可，调用方不用改。

限流维度刻意分成读/写两条：读接口（看板轮询）远比写接口（改库存、改结论）
密集，合成一个上限会让看板把写操作挤掉。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class Bucket:
    tokens: float
    updated_at: float


@dataclass
class RateLimiter:
    per_minute: int
    # 突发容量：允许短时间打满，但不能持续
    burst: int = field(default=0)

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
