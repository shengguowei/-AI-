"""批量导入：模板下载、预览、提交。

三个端点对应三个真实动作：
- **模板**：客户不知道我们期望哪几列，让他猜列名等于让他试错；
- **预览**：几百行里一定有脏数据，先告诉他第几行第几列错了，不要写了库才发现；
- **提交**：全对才写。默认不跳过错误行——"导了一半"比"一条没导"更难收拾。

预览与提交都要求目标域的写权限（往来单位要 `finance:draft`，刊登要 `listing:write`），
而不是给一个笼统的 `import` 权限：能导供应商档案的人不该顺带获得改商品定价的能力。
"""

from __future__ import annotations

import csv
import hashlib
import io
from typing import Annotated

from fastapi import APIRouter, File, Query, UploadFile
from fastapi.responses import Response

from apps.api import audit
from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.competitors import service as competitor_service
from core.competitors.collect import ingest as competitor_collect
from core.db.models import AppFile
from core.db.sequence import format_code, next_value
from core.errors import invalid_argument, rule_violation
from core.ids import ulid
from core.imports import SPEC_BY_KIND, SPECS, RowError, opening, parse
from core.imports import service as import_service
from core.storage import LocalFileStore, safe_display_name, scan, verify

router = APIRouter(prefix="/imports", tags=["imports"])

# 期初库存走单独的权限点：它能直接改写批次与四量，和"改供应商电话"不是一个量级的事。
IMPORT_PERMISSIONS = {
    "partners": "finance:draft",
    "listings": "listing:write",
    "opening_stock": "inventory:opening",
    # 竞品快照能影响调价判断，所以给独立的 draft，而不是借用 listing:write：
    # 能改自家售价的人，不一定要能看到"我们正在盯谁"。
    "competitor_snapshots": "competitor:draft",
}


def _spec(kind: str):
    spec = SPEC_BY_KIND.get(kind)
    if spec is None:
        raise invalid_argument("未知的导入类型", kind=kind, allowed=sorted(SPEC_BY_KIND))
    return spec


@router.get("/specs")
def specs(ctx: Ctx) -> dict:
    """导入规格：列名、必填、取值约束、示例。前端据此生成表头与填写说明。"""
    return respond(
        ctx,
        {
            "items": [
                {
                    "kind": spec.kind,
                    "label": spec.label,
                    "key": list(spec.key),
                    "note": spec.note,
                    "columns": [
                        {
                            "name": col.name,
                            "label": col.label,
                            "required": col.required,
                            "kind": col.kind,
                            "choices": list(col.choices),
                            "example": col.example,
                        }
                        for col in spec.columns
                    ],
                }
                for spec in SPECS
            ]
        },
    )


@router.get("/template/{kind}")
def template(ctx: Ctx, kind: str) -> Response:
    """下载 CSV 模板：表头 + 一行示例。编码带 BOM，Excel 打开不乱码。"""
    spec = _spec(kind)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([col.name for col in spec.columns])
    writer.writerow([col.example for col in spec.columns])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="import_{spec.kind}_template.csv"'},
    )


def _read_upload(file: UploadFile, limit: int) -> tuple[bytes, str]:
    # 多读 1 字节判超限：CSV 导入同样不该允许一个 1GB 的文件把进程内存打满
    content = file.file.read(limit + 1)
    if len(content) > limit:
        raise invalid_argument("导入文件超出大小上限", max_bytes=limit)
    return content, safe_display_name(file.filename or f"import_{ulid()}.csv")


def _preflight(ctx: Ctx, spec, result) -> tuple[list[dict], list[dict], list[dict]]:
    """格式校验通过后的第二轮：这批数据在**当前库里**能不能成立。

    只有期初库存需要查库（SKU 是否存在、批次号是否撞车）；竞品快照只需要
    "口径层面"的校验（币种、价格、未来日期），不查库——它允许出现新的 ASIN。
    供应商与刊登是主数据，格式对就能写。
    """
    if spec.kind == "opening_stock":
        ok_rows, db_errors, warnings = opening.preflight(ctx.session, result.rows)
        return ok_rows, [*result.errors, *db_errors], warnings
    if spec.kind == "competitor_snapshots":
        ok_rows, db_errors = competitor_service.preflight_rows(result.rows, ctx.clock.today())
        return ok_rows, [*result.errors, *db_errors], []
    return result.rows, result.errors, []


@router.post("/preview")
def preview(
    ctx: Ctx,
    kind: Annotated[str, Query(description="partners / listings / opening_stock / competitor_snapshots")],
    file: Annotated[UploadFile, File()],
) -> dict:
    """只解析与校验，一行不写库。返回逐行错误，前端可直接标红。"""
    spec = _spec(kind)
    ctx.require_perm(IMPORT_PERMISSIONS[spec.kind])
    content, _ = _read_upload(file, ctx.settings.upload_max_bytes)
    try:
        result = parse(spec, content)
    except RowError as exc:
        raise rule_violation(str(exc), column=exc.column) from None
    ok_rows, errors, warnings = _preflight(ctx, spec, result)
    return respond(
        ctx,
        {
            **result.summary(),
            "valid": len(ok_rows),
            "invalid": result.total - len(ok_rows),
            "errors": errors[:50],
            "warnings": warnings[:20],
            "preview": ok_rows[:5],
            "ready": bool(ok_rows) and not errors,
            "requires_snapshot_rebuild": spec.kind == "opening_stock",
        },
    )


@router.post("/commit")
def commit(
    ctx: Ctx,
    kind: Annotated[str, Query(description="partners / listings / opening_stock / competitor_snapshots")],
    file: Annotated[UploadFile, File()],
    skip_invalid: Annotated[bool, Query(description="是否跳过错误行只导有效行；默认 False（全对才导）")] = False,
) -> dict:
    spec = _spec(kind)
    ctx.require_perm(IMPORT_PERMISSIONS[spec.kind])
    content, filename = _read_upload(file, ctx.settings.upload_max_bytes)
    try:
        result = parse(spec, content)
    except RowError as exc:
        raise rule_violation(str(exc), column=exc.column) from None
    ok_rows, errors, warnings = _preflight(ctx, spec, result)
    result.rows = ok_rows
    result.errors = errors

    if result.invalid and not skip_invalid:
        # 预校验给了具体 rule 时透传：前端要按规则提示"改币种"还是"改日期"，
        # 只回一句"有错误行"等于把定位工作又推回给人。没给 rule 的类型保持原样。
        rule = next((item.get("rule") for item in result.errors if item.get("rule")), None)
        details = {
            "total": result.total,
            "invalid": result.invalid,
            "errors": result.errors[:20],
            "hint": "修正后重新提交，或传 skip_invalid=true 只导入有效行",
        }
        raise rule_violation(
            "文件中有错误行，未写入任何数据",
            **({"rule": rule} if rule else {}),
            **details,
        )
    if not result.rows:
        raise rule_violation("没有可导入的有效行", total=result.total, invalid=result.invalid)

    if spec.kind == "opening_stock":
        # 期初不是 upsert：它建批次、拆分段、记台账并重建快照，四件事在同一个事务里
        counts = opening.apply(ctx.session, ctx.clock, result.rows, generated_by=f"import:{ctx.actor}")
        counts["created"] = counts["created_batches"]
        counts["updated"] = 0
    elif spec.kind == "competitor_snapshots":
        # 走采集端口（core/competitors/collect/）：manual_csv 适配器负责把行包装成
        # RawCapture，桥接层按竞品分组取数、校验契约、再整批提交。
        # 端口在这里的直接收益不是"能抓网"（那还早），而是把"数据从哪来"与"怎么落库"
        # 拆成了两件事——将来接官方 API 时，这一段与下面的留档一行都不用改。
        # 幂等键取文件内容摘要：同一份文件重跑得到同一个键，适配器不得掺时间戳。
        counts = competitor_collect.commit_rows(
            ctx.session,
            ctx.clock,
            result.rows,
            actor=ctx.username or ctx.actor,
            idempotency_key=hashlib.sha256(content).hexdigest()[:16],
        )
    else:
        counts = import_service.apply_rows(ctx.session, ctx.clock, spec, result.rows)

    # 把源文件留档：三个月后有人问"这批供应商是哪次导进来的"，答案在这里。
    # 走和附件上传同一套嗅探：归档文件同样是外部输入，不能因为"是自己人上传的"跳过校验。
    sniffed = verify(".csv", content)
    scanned = scan(
        content,
        host=ctx.settings.clamav_host,
        port=ctx.settings.clamav_port,
        timeout_ms=ctx.settings.clamav_timeout_ms,
    )
    if scanned.blocked:
        raise rule_violation("导入文件未通过病毒扫描，已中止", signature=scanned.signature)
    store = LocalFileStore(ctx.settings.files_dir, max_bytes=ctx.settings.upload_max_bytes)
    blob = store.put(f"{spec.kind}.csv", content)
    now = ctx.clock.now()
    archive = AppFile(
        id=ulid(),
        file_no=format_code("FILE", next_value(ctx.session, "file"), width=6),
        filename=filename,
        content_type="text/csv",
        size_bytes=blob.size_bytes,
        sha256=blob.sha256,
        storage_path=blob.storage_path,
        biz_type="import",
        biz_ref=spec.kind,
        uploaded_by=ctx.username or ctx.actor,
        note=f"批量导入源文件：{spec.label}",
        scan_status=scanned.status,
        scan_detail=(f"{scanned.detail}；内容类型 {sniffed.kind}" if scanned.detail else f"内容类型 {sniffed.kind}")[:200],
        created_at=now,
    )
    ctx.session.add(archive)
    ctx.session.flush()

    audit.record(
        ctx,
        "data_imported",
        {
            "kind": spec.kind,
            "total": result.total,
            "created": counts["created"],
            "updated": counts["updated"],
            "skipped": result.invalid,
            "source_file": archive.file_no,
            **(counts if spec.kind == "opening_stock" else {}),
        },
    )
    return respond(
        ctx,
        {
            **result.summary(),
            **counts,
            "skipped": result.invalid,
            "source_file": archive.file_no,
            "errors": result.errors[:20],
            "warnings": warnings[:20],
        },
    )
