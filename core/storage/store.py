"""附件存储：默认本地卷，可选对象存储。

**默认仍是本地卷**：部署形态是单机 + 单容器时，引 MinIO/S3 等于多一个必须运维、
必须备份、必须配凭据的组件；而附件量在「单据附件」这个量级（每单几张发票、装箱单、
退货照片），本地卷完全够用。prod 的多副本场景由 RWX PVC 解决"丢"和"跨副本读不到"。

什么时候才值得换对象存储：附件超过 50 GiB、或者跨区域部署。换的时候只改这个文件
与两个调用点（下载、清理），因为接口是 `put / open / open_stream / delete / exists / stat`。

**四条必须写死的约束**：

1. **文件名不可信。** 原始名只作为展示字段进库，落盘名用 `ULID + 扩展名`。
   否则一个叫 `../../../core/config.py` 的上传就是一次任意写覆盖。
2. **扩展名白名单，不是黑名单。** 黑名单永远漏，而且 `.svg`、`.html` 这类
   在同源托管下会变成可执行内容（本系统前端就是 FastAPI 托管的静态目录）。
3. **大小上限在写入前判断。** 先收完再检查，等于允许别人用一个 10GB 的请求
   把磁盘打满——那时候检查已经晚了。
4. **两种后端的 key 形态一致**（`YYYY/MM/DD/ULID.ext`）。迁移时库里的
   `storage_path` 语义不变，出问题可以直接回滚，不用改数据。

按日期分目录（`YYYY/MM/DD`）是为了避免单目录堆几万个文件：
Linux 的 ext4 在单目录超过约 10 万项后 `readdir` 明显变慢，
而备份脚本按目录打包也会因此变笨；对象存储里这个前缀同样让生命周期规则好写。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.errors import invalid_argument, not_found, tool_unavailable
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


def _validate_upload(filename: str, content: bytes, max_bytes: int) -> str:
    """上传前的三道校验，两种后端共用。返回小写扩展名。

    抽出来是为了别让"本地能传、对象存储能传 200MB"这种事发生：
    校验跟着调用方走，早晚会有一边忘了改。
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise invalid_argument(
            "不支持的附件类型",
            extension=ext or "(无扩展名)",
            allowed=sorted(ALLOWED_EXTENSIONS),
        )
    if not content:
        raise invalid_argument("文件内容为空")
    if len(content) > max_bytes:
        raise invalid_argument("文件超出大小上限", size=len(content), max_bytes=max_bytes)
    return ext


def _new_key(ext: str) -> str:
    """两种后端共用的存储 key：`YYYY/MM/DD/ULID.ext`。"""
    day = datetime.now(UTC).strftime("%Y/%m/%d")
    return f"{day}/{ulid()}{ext}"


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
        ext = _validate_upload(filename, content, self.max_bytes)
        digest = hashlib.sha256(content).hexdigest()
        relative = _new_key(ext)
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

    def open_stream(self, storage_path: str, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        """分块读。下载接口用它，避免把 20MB 附件整个读进内存再发出去。"""
        with self.path(storage_path).open("rb") as handle:
            while chunk := handle.read(chunk_size):
                yield chunk

    def exists(self, storage_path: str) -> bool:
        try:
            return self._resolve(storage_path).is_file()
        except Exception:  # noqa: BLE001 - 非法路径在"是否存在"这个问题上等价于不存在
            return False

    def local_path(self, storage_path: str) -> Path | None:
        """本地后端能直接给 FileResponse 一个路径；对象存储返回 None，调用方改走流式。"""
        return self.path(storage_path)

    def iter_entries(self) -> Iterator[tuple[str, int]]:
        """遍历全部对象（相对 key、字节数）。孤儿扫描与容量统计共用这一套。"""
        for item in self.root.rglob("*"):
            if item.is_file():
                yield item.relative_to(self.root).as_posix(), item.stat().st_size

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


class S3FileStore:
    """对象存储实现（S3 协议：AWS S3 / MinIO / 阿里云 OSS / 腾讯云 COS 都兼容）。

    与本地实现的差别只有一处会咬人：**没有本地路径**。所以 `local_path()` 返回 None，
    下载接口必须改走 `open_stream()`。其余方法语义完全一致，调用方只认这套接口。

    库里存的是**相对 key**（`YYYY/MM/DD/ULID.ext`），不带 bucket 前缀：
    前缀是可换的（换桶、换目录），换一次不该让全表的 `storage_path` 一起失效。
    """

    def __init__(
        self,
        bucket: str,
        *,
        prefix: str = "",
        region: str | None = None,
        endpoint: str | None = None,
        max_bytes: int = MAX_FILE_BYTES,
        client: Any | None = None,
    ) -> None:
        if not bucket:
            raise invalid_argument("对象存储缺少 bucket（STORAGE_S3_BUCKET 未配置）")
        self.bucket = bucket
        self.prefix = (prefix or "").strip("/")
        self.max_bytes = max_bytes
        self._client = client if client is not None else self._build_client(region, endpoint)

    @staticmethod
    def _build_client(region: str | None, endpoint: str | None) -> Any:
        try:
            import boto3
        except ModuleNotFoundError as exc:  # pragma: no cover - 缺包时整条链路不可用
            raise tool_unavailable(
                "file_storage",
                "对象存储需要 boto3：uv sync --extra s3（或 pip install 'wh-agent[s3]'）",
            ) from exc
        kwargs: dict[str, Any] = {}
        if region:
            kwargs["region_name"] = region
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        # 凭据不在这里读：S3 客户端默认走环境变量 / 实例角色 / IRSA，
        # 把 key/secret 塞进配置会让它们顺手出现在日志和 crash dump 里。
        return boto3.client("s3", **kwargs)

    def _key(self, storage_path: str) -> str:
        return f"{self.prefix}/{storage_path}" if self.prefix else storage_path

    def put(self, filename: str, content: bytes) -> StoredBlob:
        ext = _validate_upload(filename, content, self.max_bytes)
        digest = hashlib.sha256(content).hexdigest()
        relative = _new_key(ext)
        self._client.put_object(Bucket=self.bucket, Key=self._key(relative), Body=content)
        return StoredBlob(storage_path=relative, size_bytes=len(content), sha256=digest, extension=ext)

    def open(self, storage_path: str) -> bytes:
        try:
            body = self._client.get_object(Bucket=self.bucket, Key=self._key(storage_path))["Body"]
        except Exception as exc:  # noqa: BLE001 - 404 与网络错误都要变成"附件读不到"
            raise not_found("附件文件", storage_path) from exc
        return body.read()

    def open_stream(self, storage_path: str, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        body = self.open(storage_path)
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]

    def exists(self, storage_path: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=self._key(storage_path))
            return True
        except Exception:  # noqa: BLE001 - 不存在与不可达都按"取不到"处理
            return False

    def local_path(self, storage_path: str) -> Path | None:
        # 对象存储没有本地路径：调用方拿到 None 就必须走 open_stream()。
        # 这里返回 None 而不是抛异常，是为了让"两种后端都能跑"成为默认路径。
        return None

    def iter_entries(self) -> Iterator[tuple[str, int]]:
        prefix = self.prefix
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": f"{prefix}/" if prefix else ""}
            if token:
                kwargs["ContinuationToken"] = token
            page = self._client.list_objects_v2(**kwargs)
            for item in page.get("Contents", []) or []:
                key = str(item.get("Key") or "")
                relative = key[len(prefix) + 1 :] if prefix and key.startswith(prefix + "/") else key
                yield relative, int(item.get("Size") or 0)
            token = page.get("NextContinuationToken")
            if not token:
                break

    def delete(self, storage_path: str) -> None:
        try:
            self._client.delete_object(Bucket=self.bucket, Key=self._key(storage_path))
        except Exception as exc:  # noqa: BLE001
            raise tool_unavailable("file_storage", f"对象存储删除失败：{exc}") from exc

    def stat(self) -> dict:
        files = 0
        total = 0
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.prefix or ""}
            if token:
                kwargs["ContinuationToken"] = token
            page = self._client.list_objects_v2(**kwargs)
            for item in page.get("Contents", []) or []:
                files += 1
                total += int(item.get("Size") or 0)
            token = page.get("NextContinuationToken")
            if not token:
                break
        return {"files": files, "bytes": total, "root": f"s3://{self.bucket}/{self.prefix}".rstrip("/")}


def build_store(settings: Any) -> LocalFileStore | S3FileStore:
    """按配置选后端。默认本地——没配 `STORAGE_BACKEND` 的部署行为完全不变。"""
    backend = (getattr(settings, "storage_backend", "local") or "local").lower()
    max_bytes = int(getattr(settings, "upload_max_bytes", MAX_FILE_BYTES) or MAX_FILE_BYTES)
    if backend == "s3":
        return S3FileStore(
            getattr(settings, "storage_s3_bucket", ""),
            prefix=getattr(settings, "storage_s3_prefix", "") or "",
            region=getattr(settings, "storage_s3_region", "") or None,
            endpoint=getattr(settings, "storage_s3_endpoint", "") or None,
            max_bytes=max_bytes,
        )
    return LocalFileStore(settings.files_dir, max_bytes=max_bytes)
