"""ID 生成：26 位 ULID 风格（时间有序），保证排序友好且无需外部依赖。"""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


_counter = {"last_ms": 0, "seq": 0}
_counter_lock_owner = None


def ulid(prefix: str = "") -> str:
    now_ms = int(time.time() * 1000)
    if now_ms == _counter["last_ms"]:
        _counter["seq"] = (_counter["seq"] + 1) % 4096
    else:
        _counter["last_ms"] = now_ms
        _counter["seq"] = 0
    randomness = int.from_bytes(os.urandom(10), "big") >> 30
    value = f"{_encode(now_ms, 10)}{_encode(_counter['seq'], 3)}{_encode(randomness, 13)}"
    return f"{prefix}{value}"


def run_id() -> str:
    return ulid()


def short_id(prefix: str) -> str:
    return ulid(prefix)


def new_no(prefix: str, seq: int, width: int = 4) -> str:
    return f"{prefix}-{seq:0{width}d}"


def idempotency_key(agent: str, action: str, business_key: str, snapshot_version: str) -> str:
    """与接口文档一致：sha256(agent + action + business_key + snapshot_version)。"""
    import hashlib

    raw = f"{agent}|{action}|{business_key}|{snapshot_version}".encode()
    return hashlib.sha256(raw).hexdigest()


def digest(payload: object) -> str:
    """工具结果摘要，用于回放比对（C12）。"""
    import hashlib
    import json

    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
