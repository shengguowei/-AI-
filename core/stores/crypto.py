"""店铺凭证的加解密。

母钥从 `STORE_TOKEN_KEY` 读：32 字节随机值的 base64（44 字符，结尾一个 `=`）。
算法是 AES-256-GCM，每次加密取新的 12 字节 nonce，密文格式 `v1:<nonce>:<ciphertext>`，
两段都是 base64url。

**前缀 `v1` 不是装饰**：它回答"用的是什么算法"，而 `key_version` 只回答"哪把母钥"。
两件事得能分别分派——否则将来换算法（加 AAD、换 ChaCha20）时，旧密文就没法按版本
区分，只能全库重加密。

**不做 KDF**：母钥是随机值，不是口令。PBKDF2 / scrypt 在这里只会把每次启动拖慢
约 100ms，却不增加任何强度。要支持口令型输入，应该另加一个 `STORE_TOKEN_PASSPHRASE`
走 scrypt——那是另一个变量，不是把两种语义塞进一个。

缺 `cryptography` 包或母钥没配时一律 503 并说明缺什么，**不回落明文**：
列名写着 `_enc` 而实际存明文，比"功能没开"危险得多。
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets

from core.errors import internal, tool_unavailable

KEY_ENV = "STORE_TOKEN_KEY"
KEY_BYTES = 32
NONCE_BYTES = 12
VERSION = "v1"


def _b64e(raw: bytes) -> str:
    """base64url 无填充。密文要进 URL 时不必再转义，也不会出现 `+` `/` 被转义的问题。"""
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def master_key() -> bytes:
    """读取并校验母钥。返回 32 字节原始密钥。

    校验写在这里而不是配置文件里：`Settings.load` 只负责把字符串搬进内存，
    它不该知道哪一列是密钥。也**不做"没配就随便生成一把"**——那样重启一次，
    全库密文就再也解不开，而页面上一片正常。
    """
    raw = os.getenv(KEY_ENV, "").strip()
    if not raw:
        raise tool_unavailable(
            "store_credential",
            f"{KEY_ENV} 未配置。生成：python -c \"import os,base64;"
            "print(base64.b64encode(os.urandom(32)).decode())\"",
        )
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as exc:  # noqa: BLE001 - 任何解码失败都是"配置错了"，不需要细分
        raise tool_unavailable("store_credential", f"{KEY_ENV} 不是合法的 base64：{exc}") from exc
    if len(key) != KEY_BYTES:
        raise tool_unavailable(
            "store_credential", f"{KEY_ENV} 必须是 {KEY_BYTES} 字节（当前 {len(key)} 字节）"
        )
    return key


def key_configured() -> bool:
    """只回答"配了没有"，不抛异常。列表页要用它显示"母钥缺失"的提示条。"""
    try:
        master_key()
    except Exception:  # noqa: BLE001
        return False
    return True


def _aesgcm():  # type: ignore[no-untyped-def]
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ModuleNotFoundError as exc:  # pragma: no cover - 环境问题，不靠分支覆盖
        raise tool_unavailable(
            "store_credential", "缺少 cryptography 依赖：pip install -e '.[stores]'"
        ) from exc
    return AESGCM(master_key())


def encrypt(plaintext: str) -> str:
    if not plaintext:
        raise internal("拒绝加密空值：空字符串进库后，无法区分「没填」和「加密失败」")
    nonce = secrets.token_bytes(NONCE_BYTES)
    ciphertext = _aesgcm().encrypt(nonce, plaintext.encode(), None)
    return f"{VERSION}:{_b64e(nonce)}:{_b64e(ciphertext)}"


def decrypt(token: str) -> str:
    parts = (token or "").split(":")
    if len(parts) != 3 or parts[0] != VERSION:
        raise internal(f"凭证密文格式不认识（期望 {VERSION}:<nonce>:<ct>），可能来自更早的版本")
    nonce, payload = _b64d(parts[1]), _b64d(parts[2])
    if len(nonce) != NONCE_BYTES:
        raise internal("凭证密文的 nonce 长度不对")
    try:
        return _aesgcm().decrypt(nonce, payload, None).decode()
    except Exception as exc:  # noqa: BLE001 - InvalidTag 就是"母钥不匹配或密文被改过"
        raise internal(
            "凭证解密失败：母钥与密文不匹配（换过 STORE_TOKEN_KEY？）或密文被改动"
        ) from exc


def fingerprint(*parts: str) -> str:
    """指纹：进审计日志用。记 `sha256(client_id)[:8]` 而不是 client_id 本身，
    是因为审计日志的读者通常不需要知道应用 ID，但需要能把"两次操作是不是同一个应用"
    对起来。"""
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()
    return digest[:8]


def tail(value: str, size: int = 4) -> str:
    """末四位。页面回显 secret 只给这个，够核对"我填的是不是这条"，不够复原。"""
    text = (value or "").strip()
    return text[-size:] if len(text) >= size else ""
