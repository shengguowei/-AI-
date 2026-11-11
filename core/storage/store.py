"""附件存储：本地卷实现。

**为什么不上对象存储**：部署形态是单机 + 单容器，引 MinIO/S3 等于多一个必须运维、
必须备份、必须配凭据的组件；而附件量在「单据附件」这个量级（每单几张发票、装箱单、
退货照片），本地卷完全够用。接口按 `put / open / delete / path` 抽象，
将来换 S3 只改这一个文件，调用方不用动。

**三条必须写死的约束**：

1. **文件名不可信。** 原始名只作为展示字段进库，落盘名用 `ULID + 扩展名`。
   否则一个叫 `../../../core/config.py` 的上传就是一次任意写覆盖。
2. **扩展名白名单，不是黑名单。** 黑名单永远漏，而且 `.svg`、`.html` 这类
   在同源托管下会变成可执行内容（本系统前端就是 FastAPI 托管的静态目录）。
3. **大小上限在写入前判断。** 先收完再检查，等于允许别人用一个 10GB 的请求
   把磁盘打满——那时候检查已经晚了。

按日期分目录（`YYYY/MM/DD`）是为了避免单目录堆几万个文件：
Linux 的 ext4 在单目录超过约 10 万项后 `readdir` 明显变慢，
而备份脚本按目录打包也会因此变笨。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from core.errors import invalid_argument, not_found
from core.ids import ulid

# 单据附件实际会用到的类型。刻意不含 .html / .svg / .js：
# 这些在"同源静态托管"的部署下不是文档，而是可执行内容。
ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".csv", ".xlsx", ".xls", ".docx", ".txt", ".zip"}
)

MAX_FILE_BYTES = 20 * 1024 * 1024  # 单文件 20MB：发票扫描件与装箱单够用，视频不在此列

_SAFE_NAME = re.compile(r"[^\w\u4e00-\u9fa5.\- ]+")


@dataclass(frozen=True)
class StoredBlob:
    storage_path: str  # 相对 root 的路径，入库的就是这个
    size_bytes: int
    sha256: str
    extension: str


def safe_display_name(raw: str, limit: int = 120) -> str:
    """原始文件名的展示版：只保留字全字符，截断，不参与任何路径拼接。"""
    name = Path(raw or "unnamed").name  # Path.name 已经剥掉了目录部分
    cleaned = _SAFE_NAME.sub("_", name).strip(" .") or "unnamed"
    return cleaned[:limit]


class LocalFileStore:
    def __init__(self, root: Path, max_bytes: int = MAX_FILE_BYTES) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, storage_path: str) -> Path:
        """把相对路径解析成绝对路径，并再次确认它没有跑出 root。

        落盘名是自己生成的，理论上不会穿越；但库里这一列是可写的，
        一旦有人手工改库或从旧备份恢复，这里就是最后一道闸。
        """
        candidate = (self.root / storage_path).resolve()
        root = self.root.resolve()
        if not candidate.is_relative_to(root):
            raise invalid_argument("非法的存储路径", storage_path=storage_path)
        return candidate

    def put(self, filename: str, content: bytes) -> StoredBlob:
        ext = Path(filename or "").suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise invalid_argument(
                "不支持的附件类型",
                extension=ext or "(无扩展名)",
                allowed=sorted(ALLOWED_EXTENSIONS),
            )
        if not content:
            raise invalid_argument("文件内容为空")
        if len(content) > self.max_bytes:
            raise invalid_argument("文件超出大小上限", size=len(content), max_bytes=self.max_bytes)

        digest = hashlib.sha256(content).hexdigest()
        day = datetime.now(UTC).strftime("%Y/%m/%d")
        relative = f"{day}/{ulid()}{ext}"
        target = self._resolve(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        # 先写同目录临时文件再原子替换：中途失败不会留下半截文件被当成正常附件
        temp = target.with_suffix(target.suffix + ".part")
        temp.write_bytes(content)
        temp.replace(target)
        return StoredBlob(storage_path=relative, size_bytes=len(content), sha256=digest, extension=ext)

    def path(self, storage_path: str) -> Path:
        target = self._resolve(storage_path)
        if not target.is_file():
            raise not_found("附件文件", storage_path)
        return target

    def open(self, storage_path: str) -> bytes:
        return self.path(storage_path).read_bytes()

    def delete(self, storage_path: str) -> None:
        """物理删除。业务侧应优先软删（库里留行），这里只在确认无引用时调用。"""
        target = self._resolve(storage_path)
        if target.is_file():
            target.unlink()

    def stat(self) -> dict:
        files = 0
        total = 0
        for item in self.root.rglob("*"):
            if item.is_file():
                files += 1
                total += item.stat().st_size
        return {"files": files, "bytes": total, "root": str(self.root)}
