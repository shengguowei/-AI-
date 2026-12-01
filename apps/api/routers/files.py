"""附件：上传、列表、下载、删除。

四个端点都要求指明 `biz_type + biz_ref`（挂在哪张单上），因为"没有归属的文件"
在业务上不存在：它不会被任何页面引用，也不会被清理策略覆盖，只会在磁盘上慢慢堆积。
上传时就要求写清归属，比事后让人去磁盘上认领靠谱。

三个刻意的实现选择：

1. **下载不套 `{data, meta, error}` 封套。** 浏览器要的是字节流与
   `Content-Disposition`，套一层 JSON 就变成"点下载得到一个 json 文件"。
   这是封套规范的唯一例外，故在此显式说明。
2. **删除是软删，且不删磁盘文件。** 附件是审计链的一部分：日志说"这张发票传过"，
   点开却 404，比没有这个功能更糟。物理清理走运维脚本（按 `deleted_at` 批量），
   不放在请求里——删文件不可逆，而请求可能被重放。
3. **类型与大小在写盘前校验。** 见 `core/storage/store.py` 的三条约束。
4. **内容嗅探在写盘前做。** 扩展名白名单只挡后缀，挡不住 `invoice.exe.pdf`；
   真正认识文件的是它头几个字节（`core/storage/sniff.py`）。
5. **扫描结论入库且必须在响应里可见。** 没配 ClamAV 时是 `skipped`，
   不能显示成"已检查"——假装扫过比不扫更危险。
"""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import AppFile
from core.db.sequence import format_code, next_value
from core.errors import gone, invalid_argument, not_found
from core.ids import ulid
from core.paging import paginate_keyset, paginate_stmt
from core.storage import (
    LocalFileStore,
    PurgeReport,
    S3FileStore,
    build_store,
    purge_expired,
    safe_display_name,
    scan,
    verify,
)

router = APIRouter(prefix="/files", tags=["files"])

# 归属类型白名单。做成枚举而不是自由文本，是为了让"按单查附件"能真的查到：
# 自由文本下会出现 order / Order / 订单 三种写法，同一个订单的附件被分成三堆。
BIZ_TYPES = ("order", "invoice", "ticket", "return", "fba", "import", "general")


def _store(ctx: Ctx) -> LocalFileStore | S3FileStore:
    """按配置选后端。默认 local，行为与以前一致；切对象存储只改这一个工厂。"""
    return build_store(ctx.settings)


def _view(row: AppFile) -> dict:
    purged = row.purged_at is not None
    return {
        "file_no": row.file_no,
        "filename": row.filename,
        "content_type": row.content_type,
        "size_bytes": int(row.size_bytes or 0),
        "sha256": row.sha256,
        "biz_type": row.biz_type,
        "biz_ref": row.biz_ref,
        "uploaded_by": row.uploaded_by,
        "note": row.note,
        "scan_status": row.scan_status or "skipped",
        "scan_detail": row.scan_detail,
        "created_at": (row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)).isoformat(),
        "deleted_at": (
            (row.deleted_at if row.deleted_at.tzinfo else row.deleted_at.replace(tzinfo=UTC)).isoformat()
            if row.deleted_at
            else None
        ),
        "purged_at": (
            (row.purged_at if row.purged_at.tzinfo else row.purged_at.replace(tzinfo=UTC)).isoformat()
            if row.purged_at
            else None
        ),
        # 前端据此决定"下载"按钮是否可点：已清理的附件点下去只会得到 410
        "downloadable": row.deleted_at is None and not purged,
        "download_url": f"/api/v1/files/{row.file_no}/download",
    }


@router.post("", dependencies=[Depends(require_any("file:write"))])
def upload(
    ctx: Ctx,
    file: Annotated[UploadFile, File(description="附件本体")],
    biz_type: Annotated[str, Form(description="归属类型：order / invoice / ticket / return / fba / import / general")] = "general",
    biz_ref: Annotated[str, Form(description="归属单号，如订单号、发票号")] = "",
    note: Annotated[str | None, Form()] = None,
) -> dict:
    """上传附件。同步路由：读文件与写库都在线程池里跑，不占事件循环。"""
    # 这里只走资源权限（file:write），不再叠一层能力闸门：
    # 能力表里的 draft/execute 描述的是“对业务单据的动作”，附件上传不属于其中任何一类。
    if biz_type not in BIZ_TYPES:
        raise invalid_argument("未知的归属类型", biz_type=biz_type, allowed=list(BIZ_TYPES))

    limit = ctx.settings.upload_max_bytes
    # 多读 1 字节就能判定"超限"，不必把整个超大文件读进内存再拒绝
    content = file.file.read(limit + 1)
    store = _store(ctx)

    # 顺序是刻意的：先嗅探、再扫描、最后才写盘。
    # 反过来（先写再查）意味着一份不合格的文件已经在磁盘上躺过一会儿，
    # 而拒绝路径里补一句 delete，恰好是最容易在异常分支里漏掉的那种代码。
    sniffed = verify(Path(file.filename or "").suffix, content)
    scanned = scan(
        content,
        host=ctx.settings.clamav_host,
        port=ctx.settings.clamav_port,
        timeout_ms=ctx.settings.clamav_timeout_ms,
    )
    if scanned.blocked:
        raise invalid_argument(
            "文件未通过病毒扫描，已拒绝",
            signature=scanned.signature,
            hint="请确认文件来源；如为误报，请让管理员查看 clamd 日志",
        )

    blob = store.put(file.filename or "unnamed", content)

    now = ctx.clock.now()
    row = AppFile(
        id=ulid(),
        file_no=format_code("FILE", next_value(ctx.session, "file"), width=6),
        filename=safe_display_name(file.filename or "unnamed"),
        content_type=(file.content_type or "")[:96],
        size_bytes=blob.size_bytes,
        sha256=blob.sha256,
        storage_path=blob.storage_path,
        biz_type=biz_type,
        biz_ref=(biz_ref or "").strip()[:64],
        uploaded_by=ctx.username or ctx.actor,
        note=note,
        scan_status=scanned.status,
        scan_detail=(f"{scanned.detail}；内容类型 {sniffed.kind}" if scanned.detail else f"内容类型 {sniffed.kind}")[:200],
        created_at=now,
    )
    ctx.session.add(row)
    ctx.session.flush()
    audit.record(
        ctx,
        "file_uploaded",
        {
            "file_no": row.file_no,
            "filename": row.filename,
            "size_bytes": row.size_bytes,
            "sha256": row.sha256,
            "biz_type": row.biz_type,
            "biz_ref": row.biz_ref,
        },
    )
    return respond(ctx, _view(row))


@router.get("", dependencies=[Depends(require_any("file:read"))])
def list_files(
    ctx: Ctx,
    pg: PageQ,
    biz_type: str | None = Query(None, description="按归属类型筛选"),
    biz_ref: str | None = Query(None, description="按归属单号筛选"),
    include_deleted: bool = Query(False, description="是否包含已删除（审计查证时用）"),
    after: str | None = Query(
        None,
        description="游标：传上一页返回的 next_cursor 即为深翻页模式（附件只增不减，适合游标）",
    ),
    mode: str = Query("offset", description="offset / keyset；keyset 不返回总数，但深翻页不减速"),
) -> dict:
    stmt = select(AppFile)
    if biz_type:
        stmt = stmt.where(AppFile.biz_type == biz_type)
    if biz_ref:
        stmt = stmt.where(AppFile.biz_ref == biz_ref)
    if not include_deleted:
        stmt = stmt.where(AppFile.deleted_at.is_(None))
    if after or mode == "keyset":
        rows, pagination = paginate_keyset(ctx.session, stmt, AppFile.created_at, pg, cursor=after)
    else:
        rows, pagination = paginate_stmt(ctx.session, stmt.order_by(AppFile.created_at.desc(), AppFile.id.desc()), pg)
    items = [_view(row) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                # 游标模式下没有总数（数总数要扫全表，与深翻页的目的相反），
                # 这里如实给 None，前端显示"本页 N 条"而不是编一个数。
                "total": pagination["total"],
                "count": len(items),
                "bytes": sum(item["size_bytes"] for item in items),
                "unscanned": sum(1 for item in items if item["scan_status"] == "skipped"),
            },
        },
        extra={"pagination": pagination},
    )


@router.get("/{file_no}/download", dependencies=[Depends(require_any("file:read"))])
def download(ctx: Ctx, file_no: str) -> FileResponse:
    """下载附件。这里是唯一不套封套的接口——见模块头第 1 条。"""
    row = ctx.session.execute(select(AppFile).where(AppFile.file_no == file_no)).scalar_one_or_none()
    if row is None:
        raise not_found("附件", file_no)
    if row.purged_at is not None:
        # 410 而不是 404：行还在，说明这份附件确实存在过，只是字节被按保留策略销毁了。
        raise gone(
            "附件内容已清理",
            f"该附件已按保留策略（{ctx.settings.file_retention_days} 天）物理销毁，台账与 sha256 仍可查",
            file_no=row.file_no,
            purged_at=(row.purged_at if row.purged_at.tzinfo else row.purged_at.replace(tzinfo=UTC)).isoformat(),
            sha256=row.sha256,
        )
    if row.deleted_at is not None:
        raise not_found("附件", file_no)
    store = _store(ctx)
    media_type = row.content_type or "application/octet-stream"
    local = store.local_path(row.storage_path)
    if local is not None:
        return FileResponse(local, media_type=media_type, filename=row.filename)
    # 对象存储没有本地路径：流式转发，内存占用与文件大小无关（20MB 附件不会整个读进内存）。
    # Content-Disposition 自己拼：FileResponse 会做 RFC 5987 编码，StreamingResponse 不会，
    # 中文文件名不显式写 filename* 就会变成一串问号。
    disposition = f"attachment; filename*=utf-8''{quote(row.filename)}"
    return StreamingResponse(
        store.open_stream(row.storage_path),
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


@router.delete("/{file_no}", dependencies=[Depends(require_any("file:write"))])
def remove(ctx: Ctx, file_no: str) -> dict:
    """软删附件：库里留行、磁盘留文件，只是从此不再出现在列表里。"""
    # 这里只走资源权限（file:write），不再叠一层能力闸门：
    # 能力表里的 draft/execute 描述的是“对业务单据的动作”，附件上传不属于其中任何一类。
    row = ctx.session.execute(select(AppFile).where(AppFile.file_no == file_no)).scalar_one_or_none()
    if row is None or row.deleted_at is not None:
        raise not_found("附件", file_no)
    row.deleted_at = ctx.clock.now()
    row.deleted_by = ctx.username or ctx.actor
    ctx.session.flush()
    audit.record(
        ctx,
        "file_deleted",
        {"file_no": row.file_no, "filename": row.filename, "biz_type": row.biz_type, "biz_ref": row.biz_ref},
    )
    return respond(ctx, {"file_no": row.file_no, "deleted": True})


@router.get("/stats/storage", dependencies=[Depends(require_any("file:read"))])
def storage_stats(ctx: Ctx) -> dict:
    """磁盘用量。上传配额、备份体积评估都要看这个数。"""
    return respond(ctx, _store(ctx).stat())


@router.get("/stats/orphans", dependencies=[Depends(require_any("file:purge"))])
def orphan_files(ctx: Ctx) -> dict:
    """磁盘上有、库里没有的文件。默认只报告——"库里没记录"也可能是恢复顺序不对。

    `orphans` 只回前 50 条（孤儿多到几千条时整包返回会把接口拖死），
    `orphan_count` 始终是全量计数。前 50 条按路径升序，也就是最旧的一批
    ——`find_orphans()` 已经排好序，这里直接切，别在接口层再换顺序。
    """
    report = purge_expired(ctx.session, _store(ctx), ctx.settings.file_retention_days, now=ctx.clock.now(), dry_run=True)
    return respond(
        ctx,
        {
            "orphan_count": len(report.orphans),
            "orphans": report.orphans[:50],
            "orphan_bytes": sum(item["bytes"] for item in report.orphans),
            "stale_temp": report.stale_temp[:50],
        },
    )


@router.post("/purge", dependencies=[Depends(require_any("file:purge"))])
def purge(
    ctx: Ctx,
    dry_run: bool = Query(True, description="默认只报告不删；真删必须显式传 false"),
    retention_days: int | None = Query(None, ge=0, le=3650, description="覆盖保留期（默认取配置）"),
    include_orphans: bool = Query(False, description="是否连同孤儿文件一起删"),
) -> dict:
    """按保留策略物理销毁已软删的附件。

    默认 `dry_run=true`：这个动作不可逆，接口默认值写反一次的代价是数据永久丢失。
    真正无人值守的清理走 `scripts/purge_files.py`（cron），不靠人点按钮。
    """
    days = ctx.settings.file_retention_days if retention_days is None else retention_days
    report: PurgeReport = purge_expired(
        ctx.session,
        _store(ctx),
        retention_days=days,
        now=ctx.clock.now(),
        dry_run=dry_run,
        include_orphans=include_orphans,
    )
    if not dry_run:
        audit.record(
            ctx,
            "files_purged",
            {
                "purged": report.purged,
                "freed_bytes": report.freed_bytes,
                "retention_days": days,
                "orphans_removed": include_orphans,
            },
        )
    return respond(ctx, report.summary())
