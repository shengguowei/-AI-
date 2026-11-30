"""不可逆主体标识。

用户名是低熵值（姓名拼音、工号），直接 sha256 一张彩虹表就能还原。
所以所有需要长期保存的主体 hash 都用 `STORE_TOKEN_KEY` 作 HMAC pepper——
这把母钥本来就是店铺凭证的加密根，生产档位强制显式配置，丢了它整个库都解不开，
正好适合承担"不可逆"这个要求。

注意这里**不**用 `core.stores.crypto` 的加解密函数：那些函数是为可逆的店铺
OAuth 凭据设计的，拿来做主体标识会把"匿名化"做成"加密"，误以为能解开。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os

from core.stores.crypto import KEY_BYTES, KEY_ENV

ERASED_PREFIX = "erased-"
ERASED_DISPLAY = "已注销用户"


def _pepper() -> bytes:
    raw = os.getenv(KEY_ENV, "").strip()
    if not raw:
        raise RuntimeError(f"{KEY_ENV} 未配置：无法生成不可逆主体标识，删除请求必须拒绝")
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(f"{KEY_ENV} 不是合法的 base64") from exc
    if len(key) != KEY_BYTES:
        raise RuntimeError(f"{KEY_ENV} 必须是 {KEY_BYTES} 字节")
    return key


def subject_hash(value: str) -> str:
    """主体标识的不可逆 hash。输入统一小写去空白，和登录用户名的口径一致。"""
    normalized = (value or "").strip().lower()
    if not normalized:
        raise ValueError("主体标识不能为空")
    return hmac.new(_pepper(), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def erased_username(value: str) -> str:
    """匿名化后的用户名。截 12 位只为可读性，碰撞空间仍是 48 bit。"""
    return ERASED_PREFIX + subject_hash(value)[:12]


def is_erased(value: str | None) -> bool:
    return bool(value and value.startswith(ERASED_PREFIX))
