"""单据导出：CSV，Excel 能直接打开。

三个刻意的细节：

1. **带 UTF-8 BOM。** 不带 BOM 的 CSV 在中文 Windows 的 Excel 里会显示成乱码，
   而导出文件的第一用户是财务——他们不会去改编码设置。带 BOM 是唯一"双击就对"的做法。
2. **导出的是明细，不是报表。** 汇总口径各有各的算法（存货口径 / 单据口径），
   导出层只负责把行原样摊开，让财务自己在 Excel 里做他们需要的透视。
   在导出里预先算一个"合计"，迟早会和页面上的数字对不上。
3. **有行数上限。** 一次导十万行会让浏览器拿到一个几百 MB 的文件，
   也会把单机 SQLite 拖住。需要全量应当走备份或运维脚本。
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select

from apps.api.deps import Ctx, require_any
from core.db.models import FinPartner, FinPaymentRequest, FinSettlement

router = APIRouter(prefix="/exports", tags=["exports"], dependencies=[Depends(require_any("finance:read"))])

MAX_EXPORT_ROWS = 5000


def _csv(headers: Sequence[str], rows: Sequence[Sequence[Any]], filename: str) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def _money(value: Any) -> str:
    """金额按字符串导出，保留 4 位小数。转 float 会在 18,4 的精度上丢尾差。"""
    if value is None:
        return ""
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    return f"{amount:.4f}"


@router.get("/payments.csv")
def export_payments(
    ctx: Ctx,
    status: str | None = Query(None, description="draft / pending / approved / paid / rejected / withdrawn"),
    limit: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
) -> Response:
    """请款单导出。`invoice_status` 单列一列：付了款票没到正是要盯的那批。"""
    stmt = select(FinPaymentRequest).order_by(FinPaymentRequest.apply_date.desc(), FinPaymentRequest.id.desc())
    if status:
        stmt = stmt.where(FinPaymentRequest.status == status)
    rows = list(ctx.session.execute(stmt.limit(limit)).scalars())

    partner_ids = {row.partner_id for row in rows if row.partner_id}
    partners: dict[str, FinPartner] = {}
    if partner_ids:
        for partner in ctx.session.execute(select(FinPartner).where(FinPartner.id.in_(partner_ids))).scalars():
            partners[partner.id] = partner

    body = [
        [
            row.req_no,
            row.title,
            row.category,
            partners[row.partner_id].code if row.partner_id in partners else "",
            partners[row.partner_id].name if row.partner_id in partners else "",
            _money(row.amount),
            row.currency,
            row.status,
            row.invoice_status,
            row.apply_date.isoformat() if row.apply_date else "",
            row.due_date.isoformat() if row.due_date else "",
            row.linked_no or "",
            row.applicant,
        ]
        for row in rows
    ]
    headers = [
        "请款单号",
        "标题",
        "类别",
        "往来单位编码",
        "往来单位",
        "金额",
        "币种",
        "单据状态",
        "发票状态",
        "申请日",
        "到期日",
        "关联单号",
        "申请人",
    ]
    return _csv(headers, body, f"payments_{_stamp()}.csv")


@router.get("/settlements.csv")
def export_settlements(
    ctx: Ctx,
    status: str | None = Query(None, description="pending / confirmed / closed"),
    limit: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
) -> Response:
    """结算单导出。差额 `diff` 现算：应结 − 实收，非零就是待解释项。"""
    stmt = select(FinSettlement).order_by(FinSettlement.period_end.desc(), FinSettlement.id.desc())
    if status:
        stmt = stmt.where(FinSettlement.status == status)
    rows = list(ctx.session.execute(stmt.limit(limit)).scalars())

    body = []
    for row in rows:
        net = row.net_amount or Decimal("0")
        matched = row.matched_payment or Decimal("0")
        body.append(
            [
                row.settle_no,
                row.channel,
                row.store_name,
                row.period_start.isoformat() if row.period_start else "",
                row.period_end.isoformat() if row.period_end else "",
                row.currency,
                _money(row.gross_sales),
                _money(row.platform_fee),
                _money(row.ad_fee),
                _money(row.refund_amount),
                _money(row.other_fee),
                _money(net),
                _money(matched),
                _money(net - matched),
                row.status,
                row.diff_reason or "",
            ]
        )
    headers = [
        "结算单号",
        "渠道",
        "店铺",
        "账期起",
        "账期止",
        "币种",
        "销售额",
        "平台费",
        "广告费",
        "退款",
        "其他费用",
        "应结",
        "实收",
        "差额",
        "状态",
        "差额原因",
    ]
    return _csv(headers, body, f"settlements_{_stamp()}.csv")


@router.get("/partners.csv")
def export_partners(ctx: Ctx, limit: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS)) -> Response:
    """往来单位导出。列名与导入模板一致，可以"导出 → 批量改 → 再导入"。"""
    rows = list(ctx.session.execute(select(FinPartner).order_by(FinPartner.code).limit(limit)).scalars())
    body = [
        [
            row.code,
            row.name,
            row.partner_type,
            row.country or "",
            row.currency,
            row.settlement_days,
            row.tax_no or "",
            row.contact or "",
            row.status,
        ]
        for row in rows
    ]
    headers = ["code", "name", "partner_type", "country", "currency", "settlement_days", "tax_no", "contact", "status"]
    return _csv(headers, body, f"partners_{_stamp()}.csv")
