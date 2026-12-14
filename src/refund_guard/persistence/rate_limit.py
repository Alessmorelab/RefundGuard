"""每个桶使用一个 Redis 键。取时、补充、消费和过期在一次脚本执行中完成。"""

import math

from redis.asyncio import Redis

_BUCKET = """
local now = redis.call('TIME')
local ms = now[1] * 1000 + math.floor(now[2] / 1000)
local capacity, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local state = redis.call('HMGET', KEYS[1], 'balance', 'at')
local at = tonumber(state[2]) or ms
local balance = tonumber(state[1]) or capacity
ms = math.max(ms, at)
balance = math.min(capacity, balance + (ms - at) * rate / 1000)
local allowed = 0
if balance >= 1 then
    balance = balance - 1
    allowed = 1
end
redis.call('HSET', KEYS[1], 'balance', balance, 'at', ms)
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity * 1000 / rate))
return allowed
"""


async def take_token(redis: Redis, key: str, *, capacity: int, per_second: float) -> bool:
    if capacity < 1 or not math.isfinite(per_second) or per_second <= 0:
        raise ValueError("容量和补充速率必须为正")
    return bool(await redis.eval(_BUCKET, 1, key, capacity, per_second))
