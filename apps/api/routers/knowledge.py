"""知识库端点：文档上传/列表/详情/删除/重建、检索问答、租户管理。

隔离四道闸门在本文件的落点是 G4（序列化）：出参一律走 `to_public()`
字段白名单。多余字段被测试抓（test_knowledge_rag.py 里有"响应键必须
等于白名单"的断言），少字段静默缺——引用里因此**没有** store_key 与
content_hash：前者是内部标识，后者等于给出"这句话是否在库里"的探针
（方案 §5.3）。

权限矩阵：read 看列表/详情，write 管上传/删除/重建，query 走问答，
admin 管租户。路由级 `require_any` 挂四个权限点只是让"完全没有知识库
权限的人"早点被拒；每个端点内的 `require_perm` 才是真正的闸门，两层
缺一不可（同 `require_any` 的设计说明，见 deps.py）。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func

from apps.api import audit
from apps.api.deps import Ctx, TenantQ, require_any
from apps.api.envelope import respond
from core.db.models import KbDocument, KbIngestJob, KbTenantUser
from core.errors import invalid_argument, not_found, state_conflict
from core.ids import ulid
from core.knowledge import service
from core.knowledge.embedding import build_embedder
from core.knowledge.repo import TenantScope
from core.knowledge.search import query as run_query
from core.storage import build_store

router = APIRouter(
    prefix="/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(require_any("knowledge:read", "knowledge:write", "knowledge:query", "knowledge:admin"))],
)
# 租户管理：运行期按 RAG_MULTI_TENANT 判定（关着就 404），
# 而不是 import 时决定是否注册——测试要在同一进程里切换开关。
tenants_router = APIRouter(prefix="/knowledge/tenants", tags=["knowledge"])


def _require_multi_tenant(ctx: Ctx) -> None:
    if not ctx.settings.rag_multi_tenant:
        # 404 而不是 403：单租户部署里"租户管理"这个资源根本不存在，
        # 权限对不对是它存在之后才谈的事。
        raise not_found("租户管理", "knowledge/tenants")
    # 租户管理会写 kb_tenant / kb_tenant_user，必须能落到真实 user_id。
    # dev admin 与 G1 一样按平台管理员豁免；token 静态身份即便角色是 admin
    # 也没有用户主键，不能靠 actor 字符串冒充。
    if not (ctx.settings.auth_mode == "dev" and ctx.is_admin):
        ctx.require_real_user()

# 上传接受的范围是"解析器能吃"的格式（chunker.PARSABLE_EXTS），
# 与附件体系的 ALLOWED_EXTENSIONS 有意不同：这里收的是知识语料，
# 图片/压缩包即使附件体系收得了也没有解析路径，直接拒绝比"入库即失败"清楚。
_UPLOAD_EXTS = frozenset({".txt", ".md", ".markdown", ".pdf", ".docx"})


# ---------------------------------------------------------------------------
# G4：出参白名单。字段多一个都不许——测试里有"响应键 == 白名单"的断言。
# ---------------------------------------------------------------------------

def _doc_public(doc: KbDocument) -> dict[str, Any]:
    return {
        "id": doc.id,
        "tenant_id": doc.tenant_id,
        "title": doc.title,
        "source": doc.source,
        "store_key": doc.store_key,
        "status": doc.status,
        "version": doc.version,
        "chunk_count": doc.chunk_count,
        "error_code": doc.error_code,
        "byte_size": doc.byte_size,
        "ext": doc.ext,
        "created_by": doc.created_by,
        "created_at": doc.created_at.isoformat(),
        "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
        "deleted_at": doc.deleted_at.isoformat() if doc.deleted_at else None,
    }


def _job_public(job: KbIngestJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "document_id": job.document_id,
        "stage": job.stage,
        "attempts": job.attempts,
        "error_code": job.error_code,
        "error_message": job.error_message,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000, description="问题")
    top_k: int | None = Field(default=None, ge=1, le=20, description="返回片段数上限")
    generate: bool = Field(default=False, description="是否调用 LLM 生成回答")


def _get_document_or_404(scope: TenantQ, ctx: Ctx, document_id: str) -> KbDocument:
    """跨租户与不存在共用 404（防存在性探测，方案 §10）。"""
    doc = scope.document(ctx.session, document_id)
    if doc is None:
        raise not_found("知识库文档", document_id)
    return doc


# ---------------------------------------------------------------------------
# 端点 1：上传 / 登记
# ---------------------------------------------------------------------------

@router.post("/documents")
def upload_document(
    ctx: Ctx,
    scope: TenantQ,
    response: Response,
    file: Annotated[UploadFile | None, File(description="语料文件：txt / md / pdf / docx")] = None,
    text: Annotated[str | None, Form(description="直接粘贴文本（source=text）")] = None,
    title: Annotated[str | None, Form(description="标题；缺省取文件名")] = None,
    store_key: Annotated[str | None, Form(description="店铺归属标注（可选，仅记录不过滤）")] = None,
) -> dict:
    """上传文档并入库。

    P0 内联执行：请求返回时管线已跑完，状态是终态（ready / failed）。
    解析失败**不是 HTTP 错误**——失败体现在 status=failed + error_code，
    HTTP 用 202 表达"已受理、但没成为可用知识"。
    """
    ctx.require_perm("knowledge:write")
    if file is None and not (text or "").strip():
        raise invalid_argument("需要提供 file（multipart 文件）或 text（粘贴文本）二者之一")
    if file is not None and (text or "").strip():
        raise invalid_argument("file 与 text 只能二选一")

    if file is not None:
        filename = file.filename or ""
        ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        if ext not in _UPLOAD_EXTS:
            raise invalid_argument(
                "不支持的语料格式",
                ext=ext or "(无扩展名)",
                allowed=sorted(_UPLOAD_EXTS),
            )
        content = file.file.read()
        doc_title = (title or filename.rsplit(".", 1)[0]).strip() or "未命名文档"
        source = "upload"
    else:
        assert text is not None  # noqa: S101 - 上面已判空
        content = text.encode("utf-8")
        ext = ".txt"
        doc_title = (title or "").strip() or "粘贴文本"
        source = "text"

    if not content:
        raise invalid_argument("文件内容为空")
    if len(doc_title) > 256:
        raise invalid_argument("标题过长（上限 256 字符）")

    embedder = build_embedder(ctx.settings)
    storage = build_store(ctx.settings)
    result = service.run_ingest(
        ctx.session,
        scope,
        title=doc_title,
        source=source,
        ext=ext,
        content=content,
        settings=ctx.settings,
        embedder=embedder,
        clock=ctx.clock,
        actor=ctx.actor,
        store_key=(store_key or "").strip() or None,
        storage=storage,
    )
    status_code = 201 if result.document.status == "ready" else 202
    response.status_code = status_code
    return respond(
        ctx,
        {
            "document": _doc_public(result.document),
            "job": _job_public(result.job),
            "deduplicated": result.deduplicated,
        },
    )


# ---------------------------------------------------------------------------
# 端点 2 / 3：列表与详情
# ---------------------------------------------------------------------------

@router.get("/documents")
def list_documents(
    ctx: Ctx,
    scope: TenantQ,
    status: Annotated[str | None, Query(description="按状态过滤")] = None,
    q: Annotated[str | None, Query(description="标题关键词", max_length=100)] = None,
    include_deleted: Annotated[bool, Query(description="包含已软删文档")] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    ctx.require_perm("knowledge:read")
    stmt = scope.documents_stmt(status=status, keyword=q, include_deleted=include_deleted)
    total = int(
        ctx.session.execute(
            stmt.with_only_columns(func.count()).order_by(None)
        ).scalar_one()
    )
    rows = list(ctx.session.execute(stmt.limit(limit).offset(offset)).scalars())
    return respond(
        ctx,
        {
            "items": [_doc_public(row) for row in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/documents/{document_id}")
def get_document(ctx: Ctx, scope: TenantQ, document_id: str) -> dict:
    ctx.require_perm("knowledge:read")
    doc = _get_document_or_404(scope, ctx, document_id)
    jobs = scope.jobs_of(ctx.session, document_id)
    # 切块预览只给前 20 块的正文与标题路径，**不含向量与 content_hash**（G4）
    chunks = [
        {"seq": c.seq, "heading_path": c.heading_path, "token_count": c.token_count, "text": c.text[:500]}
        for c in scope.chunks_of(ctx.session, document_id)[:20]
    ]
    return respond(
        ctx,
        {
            "document": _doc_public(doc),
            "jobs": [_job_public(j) for j in jobs[:10]],
            "chunk_preview": chunks,
        },
    )


# ---------------------------------------------------------------------------
# 端点 4 / 5：删除与重建
# ---------------------------------------------------------------------------

@router.delete("/documents/{document_id}")
def delete_document(ctx: Ctx, scope: TenantQ, document_id: str) -> dict:
    ctx.require_perm("knowledge:write")
    doc = _get_document_or_404(scope, ctx, document_id)
    if doc.deleted_at is not None:
        raise state_conflict("文档已删除")
    removed = service.delete_document(ctx.session, scope, doc, ctx.clock)
    audit.record(ctx, "kb_document_deleted", {"document_id": doc.id, "chunks_removed": removed})
    return respond(ctx, {"document_id": doc.id, "chunks_removed": removed, "deleted": True})


@router.post("/documents/{document_id}/reindex")
def reindex_document(ctx: Ctx, scope: TenantQ, document_id: str) -> dict:
    ctx.require_perm("knowledge:write")
    doc = scope.document(ctx.session, document_id, include_deleted=True)
    if doc is None:
        raise not_found("知识库文档", document_id)
    if doc.deleted_at is not None:
        raise state_conflict("文档已删除，无法重建")
    embedder = build_embedder(ctx.settings)
    job = service.reindex_document(
        ctx.session,
        scope,
        doc,
        settings=ctx.settings,
        embedder=embedder,
        clock=ctx.clock,
        storage=build_store(ctx.settings),
    )
    audit.record(ctx, "kb_document_reindexed", {"document_id": doc.id, "version": doc.version})
    return respond(ctx, {"document": _doc_public(doc), "job": _job_public(job)})


# ---------------------------------------------------------------------------
# 端点 6：检索问答
# ---------------------------------------------------------------------------

@router.post("/query")
def knowledge_query(ctx: Ctx, scope: TenantQ, body: QueryRequest) -> dict:
    ctx.require_perm("knowledge:query")
    embedder = build_embedder(ctx.settings)
    outcome = run_query(
        ctx.session,
        scope,
        question=body.question,
        settings=ctx.settings,
        embedder=embedder,
        actor=ctx.actor,
        clock=ctx.clock,
        top_k=body.top_k,
        generate=body.generate,
    )
    payload: dict[str, Any] = {
        "question": outcome.question,
        "insufficient_context": outcome.insufficient_context,
        "citations": outcome.citations,
        "answer": outcome.answer,
        "answer_model": outcome.answer_model,
        "generated": outcome.generated,
        "truncated": outcome.truncated,
        "latency_ms": outcome.latency_ms,
    }
    return respond(ctx, payload)


# ---------------------------------------------------------------------------
# 端点 7 / 8：租户管理（仅多租户模式注册）
# ---------------------------------------------------------------------------

class TenantCreate(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    code: str | None = Field(default=None, max_length=16, description="租户编码；缺省自动分配 TN-xxxx")
    member_user_id: str | None = Field(default=None, max_length=64, description="初始成员（owner）")


@tenants_router.get("")
def list_tenants(ctx: Ctx) -> dict:
    _require_multi_tenant(ctx)
    ctx.require_perm("knowledge:admin")
    rows = TenantScope.list_tenants(ctx.session)
    return respond(
        ctx,
        {
            "items": [
                {"code": t.code, "name": t.name, "isolation": t.isolation, "status": t.status,
                 "created_at": t.created_at.isoformat()}
                for t in rows
            ]
        },
    )


@tenants_router.post("", status_code=201)
def create_tenant(ctx: Ctx, body: TenantCreate) -> dict:
    _require_multi_tenant(ctx)
    ctx.require_perm("knowledge:admin")
    if body.code:
        code = body.code.strip()
        if not code.replace("-", "").isalnum():
            raise invalid_argument("租户编码只允许字母、数字与连字符")
        code = service.normalize_tenant_code(code)
        if TenantScope.tenant_by_code(ctx.session, code) is not None:
            from core.errors import duplicate

            raise duplicate("租户编码已存在", code=code)
    else:
        # 编码自动分配：从 1 起找第一个空位，租户量级是个位数到十位数，够用
        seq = 1
        while TenantScope.tenant_by_code(ctx.session, f"TN-{seq:04d}") is not None:
            seq += 1
        code = f"TN-{seq:04d}"
    tenant = service.create_tenant(
        ctx.session, ctx.clock, code=code, name=body.name.strip(), actor=ctx.actor
    )
    if body.member_user_id:
        ctx.session.add(
            KbTenantUser(
                id=ulid(), tenant_id=tenant.code, user_id=body.member_user_id,
                role="owner", created_at=ctx.clock.now(),
            )
        )
    ctx.session.flush()
    audit.record(ctx, "kb_tenant_created", {"code": tenant.code, "name": tenant.name})
    return respond(
        ctx,
        {"code": tenant.code, "name": tenant.name, "isolation": tenant.isolation, "status": tenant.status},
    )
