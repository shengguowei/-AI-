"""密钥与管理员令牌。

三条纪律：
1. 明文只在签发那一刻返回一次，库里只有 `sha256(key + pepper)`；
2. 比较用 `hmac.compare_digest`，不用 `==`；
3. 密钥前缀（`hk_ab12…`）单独存，用于在流水与页面里识别人，不泄露完整密钥。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

KEY_PREFIX = "hk_"


def new_key() -> tuple[str, str, str]:
    """返回 (明文, 前缀, 哈希)。明文只应出现在签发响应里。"""
    raw = KEY_PREFIX + secrets.token_hex(20)
    return raw, raw[:11], ""


def key_hash(raw: str, pepper: str) -> str:
    return hashlib.sha256(f"{raw}{pepper}".encode()).hexdigest()


def generate_key(pepper: str) -> tuple[str, str, str]:
    raw, prefix, _ = new_key()
    return raw, prefix, key_hash(raw, pepper)


def verify_admin(token: str | None, expected: str) -> bool:
    if not token or not expected:
        return False
    return hmac.compare_digest(token, expected)
