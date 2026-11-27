"""四个 Lua 脚本：预扣、结算、限流、幂等抢占。

为什么必须用脚本而不是"读-判断-写"：Redis 单条命令原子，但三次往返不是。
20 个并发请求各自读到"还剩额度"，然后一起写，必然超发。脚本在 Redis 内部
串行执行，"判定 + 占位"是一次操作。

三个刻意的设计：
1. 预扣与结算分开两个脚本（调用要 3–8 秒，不能把上游调用包在脚本里）；
2. 结算用 `hub:stl:{request_id}:{period}` 守卫，防止网络重试重复累加；
3. 配额上限不存 Redis，作为参数传入——低频配置放 Redis 只会多一处不一致。
"""

from __future__ import annotations

from redis.asyncio import Redis

# KEYS[1]=配额键；ARGV=[预扣量, token 上限(0=不限), 成本上限(0=不限), TTL 秒]
RESERVE = """
local key = KEYS[1]
local est = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local cost_limit = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])

local tin = tonumber(redis.call('HGET', key, 'in') or '0')
local tout = tonumber(redis.call('HGET', key, 'out') or '0')
local res = tonumber(redis.call('HGET', key, 'reserved') or '0')
local cost = tonumber(redis.call('HGET', key, 'cost') or '0')

if limit > 0 and (tin + tout + res + est) > limit then return 0 end
if cost_limit > 0 and cost >= cost_limit then return 0 end

redis.call('HINCRBY', key, 'reserved', est)
if redis.call('TTL', key) < 0 then redis.call('EXPIRE', key, ttl) end
return 1
"""

# KEYS[1]=结算守卫；KEYS[2]=配额键
# ARGV=[本次预扣量, 实际输入, 实际输出, 成本, TTL, 请求号]
SETTLE = """
local guard = KEYS[1]
local key = KEYS[2]
local est = tonumber(ARGV[1])
local tin = tonumber(ARGV[2])
local tout = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

if redis.call('SET', guard, '1', 'NX', 'EX', 3600) == false then return 0 end

local res = tonumber(redis.call('HGET', key, 'reserved') or '0')
local dec = est
if dec > res then dec = res end
if dec > 0 then redis.call('HINCRBY', key, 'reserved', -dec) end

redis.call('HINCRBY', key, 'in', tin)
redis.call('HINCRBY', key, 'out', tout)
if cost > 0 then redis.call('HINCRBYFLOAT', key, 'cost', cost) end
redis.call('HINCRBY', key, 'requests', 1)
if redis.call('TTL', key) < 0 then redis.call('EXPIRE', key, ttl) end
return 1
"""

# 撤销未使用的预扣（预扣成功但调用被中断，且还没走到结算）
RELEASE = """
local key = KEYS[1]
local est = tonumber(ARGV[1])
local res = tonumber(redis.call('HGET', key, 'reserved') or '0')
local dec = est
if dec > res then dec = res end
if dec > 0 then redis.call('HINCRBY', key, 'reserved', -dec) end
return 1
"""

# KEYS[1]=窗口键；ARGV=[增量, 上限(0=不限), 窗口毫秒]
RATELIMIT = """
local key = KEYS[1]
local inc = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local window = tonumber(ARGV[3])

local count = redis.call('INCRBY', key, inc)
if count == inc then redis.call('PEXPIRE', key, window) end
if limit > 0 and count > limit then return 0 end
return 1
"""

# KEYS[1]=幂等锁；ARGV=[request_id, 租约毫秒]
CLAIM = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', tonumber(ARGV[2])) then return 1 end
return 0
"""


class Scripts:
    """脚本在启动时注册，请求路径上只发 `EVALSHA`（`NOSCRIPT` 时 redis-py 自动回退 `EVAL`）。"""

    def __init__(self, client: Redis) -> None:
        self.reserve = client.register_script(RESERVE)
        self.settle = client.register_script(SETTLE)
        self.release = client.register_script(RELEASE)
        self.ratelimit = client.register_script(RATELIMIT)
        self.claim = client.register_script(CLAIM)
