"""ClamAV 扫描：走 clamd 的 INSTREAM 协议，不引第三方库。

协议很短：连上 3310 端口，发 `zINSTREAM\\0`，然后分块送
`<4 字节大端长度><数据>`，以长度 0 收尾；返回 `stream: OK\\0`
或 `stream: <病毒名> FOUND\\0`。

**为什么不用 python-magic / pyclamd**：前者只判类型（本模块的 `sniff` 已经
用确定性规则做了），后者是为一个十行协议引一个依赖。这里直接给 socket。

**没配 `CLAMAV_HOST` 时返回 `skipped`，并且要在响应里可见。**
这是刻意的：附件列表里每一行都带 `scan_status`，用户能一眼看出"这批文件
到底扫没扫过"。把 skipped 说成 passed，等于让上传者误以为有人在把关。
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass

CHUNK = 64 * 1024


@dataclass(frozen=True)
class ScanResult:
    status: str  # passed / infected / skipped / error
    detail: str = ""
    signature: str = ""

    @property
    def blocked(self) -> bool:
        return self.status == "infected"


def scan(content: bytes, host: str, port: int = 3310, timeout_ms: int = 5000) -> ScanResult:
    """扫一段字节。任何连接层问题都归到 `error`，不归到 `passed`。"""
    if not host:
        return ScanResult("skipped", "未配置 ClamAV（CLAMAV_HOST 为空），本文件只做了内容嗅探")
    if not content:
        return ScanResult("passed", "空文件")

    timeout = max(timeout_ms, 1) / 1000
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"zINSTREAM\x00")
            for offset in range(0, len(content), CHUNK):
                block = content[offset : offset + CHUNK]
                sock.sendall(struct.pack("!I", len(block)) + block)
            sock.sendall(struct.pack("!I", 0))
            reply = _read_until_nul(sock)
    except OSError as exc:
        # 连不上就是没扫，不能当成通过——杀毒服务挂了不该让"上传成功"照旧。
        return ScanResult("error", f"ClamAV 不可用：{exc}")

    text = reply.strip("\x00").strip()
    if text.endswith("OK"):
        return ScanResult("passed", "clamd: OK")
    if text.endswith("FOUND"):
        signature = text.split(":", 1)[-1].replace("FOUND", "").strip()
        return ScanResult("infected", f"clamd 命中：{signature}", signature)
    return ScanResult("error", f"clamd 返回了无法识别的内容：{text[:120]}")


def _read_until_nul(sock: socket.socket, limit: int = 4096) -> str:
    buffer = b""
    while b"\x00" not in buffer and len(buffer) < limit:
        chunk = sock.recv(1024)
        if not chunk:
            break
        buffer += chunk
    return buffer.decode("utf-8", errors="replace")
