"""对象存储后端：用假客户端验证语义，不依赖 MinIO / 网络。

要证明的四件事：
1. key 形态与本地卷一致（迁移不用改库里的 storage_path）；
2. `local_path()` 返回 None —— 这是下载接口改走流式的开关；
3. 孤儿扫描在 s3 上也能用（否则切后端后清理就静默失效）；
4. 上传校验两条后端共用（别出现"本地拦、S3 不拦"）。
"""

from __future__ import annotations

import io

import pytest
from sqlalchemy import select

from core.errors import ApiError
from core.storage import LocalFileStore, S3FileStore, build_store
from core.storage.purge import find_orphans


class FakeS3:
    """只实现被测代码用到的四个方法。故意不假装成 boto3。"""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_kw):  # noqa: N803 - 跟随 boto3 参数名
        self.objects[(Bucket, Key)] = bytes(Body)

    def get_object(self, Bucket: str, Key: str, **_kw):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise RuntimeError("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket: str, Key: str, **_kw):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise RuntimeError("404")
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def delete_object(self, Bucket: str, Key: str, **_kw):  # noqa: N803
        self.objects.pop((Bucket, Key), None)

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None, **_kw):  # noqa: N803
        contents = [
            {"Key": key, "Size": len(body)}
            for (bucket, key), body in sorted(self.objects.items())
            if bucket == Bucket and key.startswith(Prefix)
        ]
        return {"Contents": contents}


@pytest.fixture()
def fake():
    client = FakeS3()
    store = S3FileStore("wh-files", prefix="attachments", client=client)
    return client, store


def test_put_keeps_same_key_shape_as_local(fake, tmp_path):
    client, store = fake
    blob = store.put("发票.pdf", b"%PDF-1.4 test")
    # YYYY/MM/DD/ULID.ext —— 与本地卷一致，迁移时库里的值不用改
    parts = blob.storage_path.split("/")
    assert len(parts) == 4 and parts[0].isdigit() and len(parts[0]) == 4
    assert blob.storage_path.endswith(".pdf")
    assert blob.size_bytes == len(b"%PDF-1.4 test")
    assert (("wh-files", f"attachments/{blob.storage_path}") in client.objects)

    local = LocalFileStore(tmp_path)
    local_blob = local.put("发票.pdf", b"%PDF-1.4 test")
    assert len(local_blob.storage_path.split("/")) == len(parts)


def test_open_stream_yields_in_chunks(fake):
    _, store = fake
    payload = b"a" * 10_000
    blob = store.put("装箱单.csv", payload)
    chunks = list(store.open_stream(blob.storage_path, chunk_size=4096))
    assert b"".join(chunks) == payload
    assert len(chunks) >= 3  # 确实是分块，不是一次性读完


def test_local_path_is_none_for_object_storage(fake, tmp_path):
    _, store = fake
    blob = store.put("照片.jpg", b"\xff\xd8\xff")
    assert store.local_path(blob.storage_path) is None
    # 本地后端仍返回真实路径：下载接口据此走 FileResponse，行为不变
    local = LocalFileStore(tmp_path)
    local_blob = local.put("照片.jpg", b"\xff\xd8\xff")
    assert local.local_path(local_blob.storage_path) is not None


def test_delete_and_exists(fake):
    _, store = fake
    blob = store.put("单据.pdf", b"x")
    assert store.exists(blob.storage_path) is True
    store.delete(blob.storage_path)
    assert store.exists(blob.storage_path) is False
    # 重复删除不报错：清理任务重跑不该因为"已经删过"失败
    store.delete(blob.storage_path)


def test_iter_entries_strips_prefix(fake):
    _, store = fake
    first = store.put("a.pdf", b"1")
    second = store.put("b.pdf", b"22")
    entries = dict(store.iter_entries())
    assert entries[first.storage_path] == 1
    assert entries[second.storage_path] == 2


def test_orphan_scan_works_on_object_storage(fake):
    """库里没有这条记录 → 应该被当成孤儿扫出来（否则切 s3 后清理静默失效）。"""
    _, store = fake
    blob = store.put("孤儿.pdf", b"123")

    class _Session:
        def execute(self, *_args, **_kwargs):
            class _Result:
                def scalars(self):
                    return self

                def all(self):
                    return []

            return _Result()

    orphans, stale = find_orphans(_Session(), store)  # type: ignore[arg-type]
    assert [item["path"] for item in orphans] == [blob.storage_path]
    assert orphans[0]["bytes"] == 3
    assert stale == []


def test_upload_validation_is_shared(fake):
    _, store = fake
    with pytest.raises(ApiError) as blocked:
        store.put("payload.exe", b"MZ")
    assert blocked.value.status_code == 400
    with pytest.raises(ApiError):
        store.put("empty.pdf", b"")


def test_missing_bucket_is_rejected():
    with pytest.raises(ApiError):
        S3FileStore("", client=FakeS3())


def test_build_store_defaults_to_local(tmp_path):
    class _Settings:
        storage_backend = "local"
        files_dir = tmp_path
        upload_max_bytes = 1024

    assert isinstance(build_store(_Settings()), LocalFileStore)


def test_build_store_switches_to_s3(monkeypatch):
    class _Settings:
        storage_backend = "s3"
        storage_s3_bucket = "wh-files"
        storage_s3_prefix = "attachments"
        storage_s3_region = "ap-east-1"
        storage_s3_endpoint = ""
        files_dir = None
        upload_max_bytes = 1024

    monkeypatch.setattr(S3FileStore, "_build_client", staticmethod(lambda region, endpoint: FakeS3()))
    store = build_store(_Settings())
    assert isinstance(store, S3FileStore)
    assert store.prefix == "attachments"


def test_download_streams_from_object_storage(client, monkeypatch):
    """下载接口在 s3 后端下必须走流式，而不是继续找本地路径。

    这是切对象存储最容易漏的一处：只换了 `put`、没换 `path`，
    本机测试全绿，多副本一上线就 404。
    """
    from apps.api.routers import files as files_router
    from core.db.models import AppFile
    from core.db.session import get_session
    from core.storage.store import S3FileStore

    uploaded = client.post(
        "/api/v1/files",
        files={"file": ("测试发票.pdf", b"%PDF-1.4 hello", "application/pdf")},
        data={"biz_type": "invoice", "biz_ref": "S3-001"},
    )
    assert uploaded.status_code == 200, uploaded.text
    file_no = uploaded.json()["data"]["file_no"]

    with get_session() as session:
        storage_path = session.execute(
            select(AppFile.storage_path).where(AppFile.file_no == file_no)
        ).scalar_one()

    fake = FakeS3()
    store = S3FileStore("wh-files", prefix="attachments", client=fake)
    # 直接按库里记录的那条路径塞进假桶，模拟文件已在对象存储里的状态
    fake.objects[("wh-files", f"attachments/{storage_path}")] = b"%PDF-1.4 hello"

    monkeypatch.setattr(files_router, "_store", lambda _ctx: store)
    response = client.get(f"/api/v1/files/{file_no}/download")
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 hello"
    # 中文文件名必须用 RFC 5987 的 filename*，否则会变成一串问号
    assert "filename*=utf-8''" in response.headers["content-disposition"]
