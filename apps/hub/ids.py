"""ID 生成。

`request_id` 用 ULID 而不是 uuid4：ULID 前 48 位是毫秒时间戳，字典序即时间序。
流水表按 `request_id` 排序就等于按时间排序，翻页与排查都不用额外索引。
"""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid() -> str:
    """26 字符 Crockford Base32：48bit 毫秒时间戳 + 80bit 随机数。"""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_trace_id() -> str:
    """调用方没传 trace 时的缺省值：与 request_id 同构，便于按前缀检索。"""
    return ulid()
