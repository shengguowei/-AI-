"""入库管线与状态机：pending → parsing → chunking → embedding → ready。

P0 的执行模型是**请求内联**（没有独立 worker 队列）：上传请求里把整条
管线跑完再返回。这是有意的取舍——P0 的验收口径是"上传后 60 秒内 ready、
检索立刻可用"，引入队列等于先解决部署问题再解决功能问题；代价是超大
文件会占住请求（上限由附件体系 MAX_FILE_BYTES 管着），独立 worker 与
断点续跑在 P2 做。`kb_ingest_job` 的 stage 推进完全按状态机记录，将来
把"内联执行"换成"入队执行"时，管线代码一行不用动——worker 只是换了个
调用 `run_ingest` 的地方。

幂等：`(tenant_id, content_hash)` 唯一键。同租户传同一份内容：
- 已有 ready 文档 → 不建新行，job 记 `superseded`，不重复计费；
- 已有软删行 → 原位恢复（deleted_at 清空、version+1）重跑管线，
  因为唯一键在，"重传"必须复用那一行。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import KbChunk, KbDocument, KbIngestJob, KbTenant
from core.ids import ulid
from core.knowledge import chunker, index
from core.knowledge.embedding import Embedder, serialize_vector
from core.knowledge.repo import TenantScope

# 状态机里的"进行中"状态，与 KbIngestJob 的 CheckConstraint 保持同一集合。
_ACTIVE_STAGES = ("pending", "parsing", "chunking", "embedding")


@dataclass
class IngestResult:
    document: KbDocument
    job: KbIngestJob
    deduplicated: bool  # True = 命中同 content_hash，未重复入库


def ensure_default_tenant(session: Session, clock: Any, actor: str = "system") -> KbTenant:
    """单租户模式的落点：所有 kb_* 行的 tenant_id 都是它。

    懒创建而不是种子数据：存量部署升级后第一次用到知识库才落这一行，
    "没启用知识库的部署库里多了一张默认租户"这种事不该发生。
    """
    existing = session.query(KbTenant).filter(KbTenant.code == "default").one_or_none()
    if existing is not None:
        return existing
    row = KbTenant(id=ulid(), code="default", name="默认租户", isolation="logical", status="active",
                   created_by=actor, created_at=clock.now())
    session.add(row)
    session.flush()
    return row


def normalize_tenant_code(code: str) -> str:
    """租户编码归一化：缺 TN- 前缀补上，统一大写。

    查重与落库必须用**同一个函数**——router 若拿原始输入查重、service
    再归一化，"TN-ABC 已存在时传 abc"就查不到重复，最后撞唯一键变 500。
    """
    stripped = code.strip().upper()
    return stripped if stripped.startswith("TN-") else f"TN-{stripped}"


def create_tenant(session: Session, clock: Any, *, code: str, name: str,
                  actor: str, isolation: str = "logical") -> KbTenant:
    row = KbTenant(id=ulid(), code=normalize_tenant_code(code), name=name,
                   isolation=isolation, status="active",
                   created_by=actor, created_at=clock.now())
    session.add(row)
    session.flush()
    return row


def run_ingest(
    session: Session,
    scope: TenantScope,
    *,
    title: str,
    source: str,
    ext: str,
    content: bytes,
    settings: Settings,
    embedder: Embedder,
    clock: Any,
    actor: str,
    store_key: str | None = None,
    storage: Any | None = None,
) -> IngestResult:
    """完整入库管线。失败不抛给 HTTP 层——失败是文档的一种状态（方案 §10）。

    唯一会被抛出去的是 ApiError 类的**请求级**错误（内容为空、格式不支持
    上传等），这些发生在创建任何行之前。
    """
    content_hash = hashlib.sha256(content).hexdigest()

    existing = scope.find_by_hash(session, content_hash)
    if existing is not None and existing.status == "ready" and existing.deleted_at is None:
        job = _new_job(session, scope.tenant_id, existing.id, clock, stage="superseded", finished=True)
        return IngestResult(document=existing, job=job, deduplicated=True)

    if existing is not None:
        # 软删恢复或失败重试：复用行，版本 +1。存储路径可能变（重新上传），
        # 旧 chunk 必须先清干净，否则 unique(document_id, seq) 会撞。
        document = existing
        document.deleted_at = None
        document.version += 1
        document.status = "pending"
        document.error_code = None
        document.title = title
        document.store_key = store_key
        document.updated_at = clock.now()
        _drop_chunks(session, scope, document.id)
    else:
        document = KbDocument(
            id=ulid(),
            tenant_id=scope.tenant_id,
            title=title,
            source=source,
            store_key=store_key,
            content_hash=content_hash,
            status="pending",
            version=1,
            created_by=actor,
            created_at=clock.now(),
            updated_at=clock.now(),
            ext=ext,
            byte_size=len(content),
        )
        session.add(document)
        session.flush()

    if storage is not None:
        # 附件存储只认白名单扩展名（.md/.markdown 不在表里），统一按 .txt 落盘；
        # 重解析读的是 document.ext（原格式），存什么扩展名不影响管线。
        storage_ext = ext if ext in (".pdf", ".docx") else ".txt"
        blob = storage.put(f"kb{storage_ext}", content)
        document.storage_path = blob.storage_path

    job = _new_job(session, scope.tenant_id, document.id, clock)
    _run_pipeline(session, scope, document, job, content=content, settings=settings,
                  embedder=embedder, clock=clock)
    return IngestResult(document=document, job=job, deduplicated=False)


def _run_pipeline(session: Session, scope: TenantScope, document: KbDocument, job: KbIngestJob, *,
                  content: bytes, settings: Settings, embedder: Embedder, clock: Any) -> KbDocument:
    """状态机推进。每一步都先把 doc.status 与 job.stage 落到库里再干活，
    将来换 worker 执行时，"死在哪一步"从库里就能读出来。"""
    job.attempts += 1
    try:
        _transition(session, document, job, "parsing", clock)
        assert document.ext is not None  # noqa: S101 - 上传入口必写 ext
        raw = chunker.parse_document(document.ext, content)
        text = chunker.normalize(raw)

        _transition(session, document, job, "chunking", clock)
        segments = chunker.chunk(
            text,
            max_chars=settings.rag_chunk_chars,
            overlap=settings.rag_chunk_overlap,
        )
        if not segments:
            raise chunker.ParseError("parse_empty", "文档没有可切的内容")

        _transition(session, document, job, "embedding", clock)
        # 规模上限在写入**前**判定：入库撞上限要在落第一行 chunk 之前拒绝，
        # 否则半篇文档进了索引，检索路径"看起来正常"，召回却永远缺一半。
        limit = settings.rag_max_chunks if _has_numpy() else settings.rag_max_chunks_no_numpy
        existing_chunks = scope.chunk_count(session)
        if existing_chunks + len(segments) > limit:

            raise chunker.ParseError("scale_exceeded", f"租户 chunk 总量将超出上限（{limit}）")

        vectors = embedder.embed_texts([seg.text for seg in segments])
        for segment, vector in zip(segments, vectors, strict=False):
            session.add(
                KbChunk(
                    id=ulid(),
                    tenant_id=scope.tenant_id,
                    document_id=document.id,
                    seq=segment.seq,
                    text=segment.text,
                    heading_path=segment.heading_path,
                    token_count=index.estimate_tokens(segment.text),
                    embedding=serialize_vector(vector),
                    embedding_model=embedder.model_name,
                    created_at=clock.now(),
                )
            )

        document.status = "ready"
        document.chunk_count = len(segments)
        document.error_code = None
        job.stage = "ready"
        job.finished_at = clock.now()
        document.updated_at = clock.now()
        session.flush()
        return document
    except chunker.ParseError as exc:
        return _fail(session, document, job, exc.code, exc.message, clock)
    except Exception as exc:  # noqa: BLE001 - 任何未知异常都收进 failed 状态，HTTP 层不报错
        return _fail(session, document, job, "ingest_failed", str(exc)[:300], clock)


def _fail(session: Session, document: KbDocument, job: KbIngestJob,
          code: str, message: str, clock: Any) -> KbDocument:
    document.status = "failed"
    document.error_code = code
    document.chunk_count = 0
    document.updated_at = clock.now()
    job.stage = "failed"
    job.error_code = code
    job.error_message = message[:500]
    job.finished_at = clock.now()
    session.flush()
    return document


def _transition(session: Session, document: KbDocument, job: KbIngestJob,
                stage: str, clock: Any) -> None:
    document.status = stage
    job.stage = stage
    document.updated_at = clock.now()
    session.flush()


def _new_job(session: Session, tenant_id: str, document_id: str, clock: Any, *,
             stage: str = "pending", finished: bool = False) -> KbIngestJob:
    now = clock.now()
    job = KbIngestJob(
        id=ulid(),
        tenant_id=tenant_id,
        document_id=document_id,
        stage=stage,
        attempts=0,
        started_at=now,
        finished_at=now if finished else None,
        created_at=now,
    )
    session.add(job)
    session.flush()
    return job


def _drop_chunks(session: Session, scope: TenantScope, document_id: str) -> None:
    for row in scope.chunks_of(session, document_id):
        session.delete(row)
    session.flush()


def _has_numpy() -> bool:
    from core.knowledge.index import _np

    return _np is not None


def delete_document(session: Session, scope: TenantScope, document: KbDocument, clock: Any) -> int:
    """软删 + 物理清 chunk。软删行挡住列表与详情；chunk 删掉才真正离开
    检索——"检索不再返回已删文档的片段"要两条都成立（方案 §11 P0 验收 5）。"""
    document.deleted_at = clock.now()
    document.updated_at = clock.now()
    removed = len(scope.chunks_of(session, document.id))
    _drop_chunks(session, scope, document.id)
    document.chunk_count = 0
    session.flush()
    return removed


def reindex_document(session: Session, scope: TenantScope, document: KbDocument, *,
                     settings: Settings, embedder: Embedder, clock: Any,
                     storage: Any) -> KbIngestJob:
    """重建：整文档 chunk 清掉重跑管线。换模型 / 改切块参数后用。

    原文从附件存储重读——重建的输入必须与首次入库同一份字节，
    用库里缓存的文本重切会与 content_hash 对不上。
    """
    if scope.running_job(session, document.id) is not None:
        from core.errors import state_conflict

        raise state_conflict("该文档已有进行中的入库任务")
    if not document.storage_path or not storage.exists(document.storage_path):
        from core.errors import invalid_argument

        raise invalid_argument("原文缺失，无法重建（source=text 的文档请重新上传）")
    _drop_chunks(session, scope, document.id)
    document.status = "pending"
    document.version += 1
    document.error_code = None
    document.updated_at = clock.now()
    job = _new_job(session, scope.tenant_id, document.id, clock)
    content = storage.open(document.storage_path)
    _run_pipeline(session, scope, document, job, content=content, settings=settings,
                  embedder=embedder, clock=clock)
    return job
