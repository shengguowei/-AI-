"""财务数据的人工补录与修正：把「录错了怎么办」做成一条有痕迹的路。

**为什么单独一个文件，而不并进 `finance_ops.py`。**

`finance_ops.py` 里的写操作全是**状态推进**：提交、批准、付款、确认到账、关账。
它们的共同点是「数据本身是对的，只是往前走一步」。而这里要解决的是另一类问题——
**数据本身就是错的**：金额录成 9,100 实际 19,100、供应商选错、发票号填成上一张、
整张单据压根没录。这两类操作的风险差一个量级：走错一步状态可以撤回，
改错一个历史数字会让上个月的利润悄悄变掉，而且没人知道变过。

所以这里单独成文件、单独一个权限点（`finance:fix`），并且**不给 `finance:draft` 的人**
——录单的人和改单的人必须是两个人。这不是流程洁癖：如果同一个人能改自己录错的历史单据，
那么报表出错时，没有任何一道痕迹能指向「谁在什么时候把哪个数字改成了什么」，
再完善的审计日志也只是一堆没有对照物的记录。

**三条不许越过的线，每一条对应一类真实事故：**

1. **已关账的月份不许写。** 关了账的期间，利润已经是一个"数过的话"。
   事后改它，等于让「上月净利 30 万」这句话永远说不清是哪一版。
   要调就调到当前开放期间（作为期后调整），不许改历史。
2. **已经付出去的金额不许改。** 钱从银行出去了，改单据金额只会让单据和流水对不上。
   正确做法是作废这张、补一张差额单。
3. **每笔必须写原因，且原因进审计。** 原因不是给人看的备注，是给三个月后
   被问到「这笔为什么改了」时的唯一答案。低于 8 个字不收。

**补录（create）与修正（patch）分开，因为它们的判断依据不同：**
补录只校验"这张单能不能存在"（必填、编号唯一、期间开放）；
修正还要校验"改完这条等式还成不成立"（请款不能超过采购承诺、结算差额必须有原因）。
"""

from __future__ import annotations

from datetime import UTC, date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.routers.finance_ops import (
    CATEGORY_LABEL,
    EXPENSE_LABEL,
    INVOICE_STATUS,
    PAY_STATUS,
    RECEIPT_STATUS,
    SETTLE_STATUS,
    d,
)
from core.db.models import (
    ActionLog,
    Approval,
    Batch,
    FinExpense,
    FinFixRequest,
    FinInvoice,
    FinLedgerEntry,
    FinPartner,
    FinPaymentRequest,
    FinPeriod,
    FinReceipt,
    FinSettlement,
    InboundOrder,
    InboundOrderLine,
)
from core.db.sequence import next_code
from core.domain import snapshot as snapshot_service
from core.errors import duplicate, invalid_argument, not_found, state_conflict
from core.gate import approval as approval_gate
from core.ids import ulid

router = APIRouter(prefix="/finance", tags=["finance"], dependencies=[Depends(require_any("finance:read"))])

Z = Decimal("0")
Q2 = Decimal("0.01")
USD = "USD"

# 原因的最短长度。8 个字是「金额录错」这种话的下限，再短就退化成"修改"两个字，
# 而"修改"这两个字在半年后无法回答任何问题。
MIN_REASON = 8

CURRENCIES = ["USD", "CNY", "EUR", "GBP", "JPY"]
PAY_METHODS = {"bank": "银行转账", "card": "信用卡", "alipay": "支付宝", "offset": "冲抵应收"}
RECEIPT_SOURCES = {"platform": "平台结算", "logistics": "物流赔款", "refund": "客户退款", "other": "其他"}
INVOICE_KINDS = {"ad": "广告费", "expense": "费用", "purchase": "采购"}
SETTLE_FEE_FIELDS = ("gross_sales", "platform_fee", "ad_fee", "refund_amount", "other_fee")

# 修正动作与补录动作在审计里的 decision。放在 `audit.DECISIONS` 里集中登记，
# 这里只引用，避免某一个 router 里手写字符串写错一个字就产生一类查不到的日志。
DECISION_PATCH = "finance_data_corrected"
DECISION_CREATE = "finance_data_backfilled"
# 修正的"前半程"：提交申请 / 被驳回。不记这两条的话，审计里只看得见通过的，
# 看不见"某天有人试图改一笔、被驳回了"——而那恰恰是最该被看见的部分。
DECISION_REQUESTED = "finance_fix_requested"
DECISION_REJECTED = "finance_fix_rejected"


# ---------------------------------------------------------------------------
# 字段白名单：前端据此渲染表单，后端据此校验，**同一份定义**
#
# 为什么不各写一份：如果前端能提交一个后端不认识的字段，最轻的结果是静默丢弃
# （用户以为改了、其实没改），最重的是真的写进去了（比如改 created_at 伪造单据时间）。
# 一份定义两头用，就不存在"两边不一致"这种状态。
#
# 每个字段的四要素：能改成什么类型（kind）、什么状态下能改（editable_in）、
# 改成什么算合法（options / min_value / max_length）、以及给人看的标签。
# ---------------------------------------------------------------------------


def _f(
    name: str,
    label: str,
    kind: str,
    *,
    required: bool = False,
    editable_in: list[str] | None = None,
    options: dict[str, str] | list[str] | None = None,
    ref: str | None = None,
    max_length: int | None = None,
    min_value: str | None = None,
    default: str | None = None,
    hint: str | None = None,
) -> dict[str, Any]:
    """构造一个字段描述。

    `editable_in=None` 表示任何状态都可改。
    `default` 只对**补录**生效：有默认值的字段不该在补录时逼人再填一遍
    「付款方式：银行」——那种必填只会让人随手选一个，反而降低数据质量。
    """
    return {
        "name": name,
        "label": label,
        "kind": kind,
        "required": required,
        "editable_in": editable_in,
        "options": options,
        "ref": ref,
        "max_length": max_length,
        "min_value": min_value,
        "default": default,
        "hint": hint,
    }


_ANY_STATUS = None  # 语义标记：editable_in=None 表示不限状态

ENTITIES: dict[str, dict[str, Any]] = {
    "payment_request": {
        "key": "req_no",
        "label": "请款单",
        "model": FinPaymentRequest,
        "code": ("fin_payment_request", "PR"),
        "creatable": True,
        # 这张单"属于哪个会计期"由这个字段决定。关账锁与跨期校验都靠它，
        # 所以不能靠猜字段名，每个实体必须显式声明。
        "period_field": "apply_date",
        "status_field": "status",
        "status_map": PAY_STATUS,
        "fields": [
            _f("title", "事由", "text", required=True, max_length=128),
            _f("category", "类别", "enum", required=True, options=CATEGORY_LABEL, default="purchase", editable_in=["draft", "pending", "withdrawn"]),
            _f("partner_id", "往来单位", "ref", required=True, ref="partner", editable_in=["draft", "pending"]),
            # 已付款（paid）时金额锁定：钱已经出去了，改单据只会让单据与流水对不上。
            # 已驳回（rejected）也锁：那张单是废的，要么重开要么撤回后改。
            _f("amount", "金额", "decimal", required=True, min_value="0", editable_in=["draft", "pending", "approved", "withdrawn"]),
            _f("currency", "币种", "enum", required=True, options=CURRENCIES, default="USD", editable_in=["draft"]),
            _f("applicant", "申请人", "text", required=True, max_length=64),
            _f("apply_date", "申请日期", "date", required=True, editable_in=["draft", "pending"]),
            _f("due_date", "到期日", "date", required=True, editable_in=["draft", "pending", "approved"]),
            _f("pay_method", "付款方式", "enum", required=True, options=PAY_METHODS, default="bank", editable_in=["draft", "pending", "approved"]),
            # 发票状态与付款状态正交：付了款票没到是常态，所以 paid 状态下恰恰最需要改它。
            _f("invoice_status", "发票状态", "enum", required=True, options=INVOICE_STATUS, default="none"),
            _f("linked_no", "关联单号", "text", max_length=48, editable_in=["draft", "pending", "approved"], hint="采购单 / 结算单号，指错了请款就挂不到货上"),
            # 标签刻意不叫「原因」：这张单业务上的说明，与下方「修正原因」（为什么要改这张单）
            # 是两件事。两个都叫"原因"，填的人会不知道该往哪个框里写。
            _f("reason", "单据说明", "text", max_length=500, hint="这张单业务上的说明；与下方「修正原因」不是一回事"),
        ],
    },
    "receipt": {
        "key": "receipt_no",
        "label": "收款单",
        "model": FinReceipt,
        "code": ("fin_receipt", "RC"),
        "creatable": True,
        "period_field": "received_date",
        "status_field": "status",
        "status_map": RECEIPT_STATUS,
        "fields": [
            _f("title", "事由", "text", required=True, max_length=128, editable_in=["pending"]),
            _f("source", "来源", "enum", required=True, options=RECEIPT_SOURCES, default="platform", editable_in=["pending"]),
            _f("partner_id", "往来单位", "ref", required=True, ref="partner", editable_in=["pending"]),
            _f("amount", "金额", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("currency", "币种", "enum", required=True, options=CURRENCIES, editable_in=["pending"]),
            _f("received_date", "到账日期", "date", required=True, editable_in=["pending"]),
            _f("bank_account", "收款账户", "text", max_length=64),
            # 这一条**刻意不在确认后锁定**：「已到账未匹配」的收款，恰恰是要在
            # 确认之后回来补关联单号的。锁掉它，这类钱就永远挂在应收里。
            _f("linked_no", "关联单号", "text", max_length=48, hint="对应结算单号；补上它才能核销应收"),
            _f("remark", "备注", "text", max_length=200),
        ],
    },
    "expense": {
        "key": "expense_no",
        "label": "费用单",
        "model": FinExpense,
        "code": ("fin_expense", "EX"),
        "creatable": True,
        "period_field": "period",
        "status_field": "status",
        "status_map": {"pending": "待审批", "approved": "已批准", "paid": "已支付", "rejected": "已驳回"},
        "fields": [
            _f("category", "费用类别", "enum", required=True, options=EXPENSE_LABEL, editable_in=["pending"]),
            _f("dept_code", "承担部门", "text", required=True, max_length=16, default="FIN", editable_in=["pending"]),
            _f("partner_id", "往来单位", "ref", required=True, ref="partner", editable_in=["pending"]),
            _f("title", "事由", "text", required=True, max_length=128, editable_in=["pending"]),
            _f("amount", "金额", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("currency", "币种", "enum", required=True, options=CURRENCIES, editable_in=["pending"]),
            _f("period", "归属期间", "period", required=True, editable_in=["pending"], hint="格式 YYYY-MM"),
            _f("applicant", "申请人", "text", required=True, max_length=64, editable_in=["pending"]),
            _f("remark", "备注", "text", max_length=200),
        ],
    },
    "invoice": {
        "key": "invoice_no",
        "label": "发票",
        "model": FinInvoice,
        "code": ("fin_invoice", "INV"),
        "creatable": True,
        "period_field": "invoice_date",
        "status_field": "status",
        "status_map": INVOICE_STATUS,
        "fields": [
            # 发票号是外部给的，录错了必须能改——但改了要给理由，因为它已经被核销过。
            _f("invoice_no", "发票号", "text", required=True, max_length=48),
            _f("kind", "类型", "enum", required=True, options=INVOICE_KINDS, default="expense", editable_in=["received", "missing"]),
            _f("partner_id", "开票方", "ref", required=True, ref="partner", editable_in=["received", "missing"]),
            _f("title", "事由", "text", required=True, max_length=128),
            _f("amount", "不含税金额", "decimal", required=True, min_value="0", editable_in=["received", "missing"]),
            _f("tax_rate", "税率", "decimal", required=True, min_value="0", default="0", editable_in=["received", "missing"]),
            _f("invoice_date", "开票日期", "date", required=True),
            # 状态可改：这是「票收到了」的唯一动作入口，改它等于核销。
            # 补录时默认「已收票」——人拿着一张票来补录，票就在手上。
            _f("status", "状态", "enum", required=True, options=INVOICE_STATUS, default="received"),
            _f("linked_no", "关联单号", "text", max_length=48),
            _f("remark", "备注", "text", max_length=200),
        ],
    },
    "settlement": {
        "key": "settle_no",
        "label": "结算单",
        "model": FinSettlement,
        "code": None,
        # 结算单来自平台账单，**不允许人工新建**：凭空建一张结算单等于伪造平台打款。
        # 但平台账单本身会算错（少扣一笔广告费、多扣一笔退款），必须能改。
        "creatable": False,
        "period_field": "period_end",
        "status_field": "status",
        "status_map": SETTLE_STATUS,
        "fields": [
            _f("gross_sales", "毛销售额", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("platform_fee", "平台佣金", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("ad_fee", "广告费", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("refund_amount", "退款", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("other_fee", "其他费用", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("currency", "币种", "enum", required=True, options=CURRENCIES, editable_in=["pending"]),
            _f("matched_payment", "实收金额", "decimal", required=True, min_value="0", editable_in=["pending"]),
            _f("diff_reason", "差额原因", "text", max_length=200, editable_in=["pending", "confirmed"], hint="净额与实收不一致时必须写"),
        ],
    },
}

# 补录时不给用户填的字段：单号、状态、创建时间、申请人（取当前登录人）。
# 显式列出来而不是"白名单之外全忽略"，是因为后者会让前端多传一个 status
# 就悄悄生效——补录一张 status=paid 的单据，等于凭空造一笔已付款。
_SYSTEM_FIELDS = ("id", "created_at", "updated_at", "approved_at", "paid_at", "confirmed_at", "applied_at")


# ---------------------------------------------------------------------------
# 取值与校验
# ---------------------------------------------------------------------------


def _spec(entity: str) -> dict[str, Any]:
    spec = ENTITIES.get(entity)
    if spec is None:
        raise invalid_argument(
            f"不支持的实体「{entity}」，可选：{' / '.join(ENTITIES)}",
            entity=entity,
            allowed=list(ENTITIES),
        )
    return spec


def _field(spec: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((f for f in spec["fields"] if f["name"] == name), None)


def _as_decimal(field: dict[str, Any], raw: Any) -> Decimal:
    if raw is None or raw == "":
        raise invalid_argument(f"「{field['label']}」不能为空", field=field["name"])
    try:
        value = Decimal(str(raw)).quantize(Q2)
    except (InvalidOperation, ValueError) as exc:
        raise invalid_argument(f"「{field['label']}」不是合法数字：{raw}", field=field["name"]) from exc
    # 财务单据的金额不允许为负。要冲减就开红字单/冲抵单，而不是把金额填成 -500：
    # 负数金额会让所有"按金额汇总"的报表悄悄变小，且没人能从单据本身看出是冲减。
    if field["min_value"] is not None and value < d(field["min_value"]):
        raise invalid_argument(f"「{field['label']}」不能小于 {field['min_value']}", field=field["name"])
    return value


def _as_date(field: dict[str, Any], raw: Any) -> date:
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError as exc:
        raise invalid_argument(f"「{field['label']}」日期格式应为 YYYY-MM-DD：{raw}", field=field["name"]) from exc


def _as_period(field: dict[str, Any], raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) != 7 or text[4] != "-":
        raise invalid_argument(f"「{field['label']}」应按 YYYY-MM 填写：{raw}", field=field["name"])
    return text


def _as_enum(field: dict[str, Any], raw: Any) -> str:
    value = str(raw or "").strip()
    options = field["options"] or {}
    allowed = list(options) if isinstance(options, dict) else list(options)
    if value not in allowed:
        raise invalid_argument(f"「{field['label']}」必须是 {' / '.join(allowed)} 之一，收到「{value}」", field=field["name"])
    return value


def _partner_exists(session, partner_id: str) -> bool:
    return session.execute(select(FinPartner.id).where(FinPartner.id == partner_id)).first() is not None


def _coerce(session, spec: dict[str, Any], field: dict[str, Any], raw: Any) -> Any:
    """把请求里的原始值转成入库类型，顺带校验。所有字段都从这一个口进来。"""
    kind = field["kind"]
    if kind == "decimal":
        return _as_decimal(field, raw)
    if kind == "date":
        return _as_date(field, raw)
    if kind == "period":
        return _as_period(field, raw)
    if kind == "enum":
        return _as_enum(field, raw)
    if kind == "ref":
        value = str(raw or "").strip()
        if not value:
            raise invalid_argument(f"「{field['label']}」不能为空", field=field["name"])
        if field["ref"] == "partner" and not _partner_exists(session, value):
            raise invalid_argument(f"往来单位不存在：{value}", field=field["name"])
        return value
    value = ("" if raw is None else str(raw)).strip()
    if field["required"] and not value:
        raise invalid_argument(f"「{field['label']}」不能为空", field=field["name"])
    if field["max_length"] and len(value) > field["max_length"]:
        raise invalid_argument(f"「{field['label']}」最长 {field['max_length']} 个字符", field=field["name"])
    return value or None


def _same(a: Any, b: Any) -> bool:
    """判断"值有没有变"。Decimal 与 date 都要按值比，不能按字符串比——

    10.00 和 10 字符串不同但金额相同；写成 `str(old) != str(new)` 会让
    "把 10.00 改成 10"这种无效修改也产生一条审计日志，日志里还写着改过。
    """
    if a is None and b is None:
        return True
    if isinstance(a, Decimal) or isinstance(b, Decimal):
        return d(a) == d(b)
    if isinstance(a, date) and isinstance(b, date):
        return a == b
    if isinstance(a, date) or isinstance(b, date):
        return False
    return str("" if a is None else a) == str("" if b is None else b)


def _json_safe(value: Any) -> Any:
    """evidence 里只能放 JSON 可序列化的值。Decimal 和 date 直接塞进 JSON 列，
    flush 时才抛 TypeError，而且只在真有数据时炸——演示现场最难查的那种。"""
    if isinstance(value, Decimal):
        return f"{value.quantize(Q2)}"
    if isinstance(value, date):
        return value.isoformat()
    return value


# ---------------------------------------------------------------------------
# 会计期间：读的锁与写的锁
# ---------------------------------------------------------------------------


def _closed_periods(session) -> set[str]:
    rows = session.execute(select(FinPeriod.period).where(FinPeriod.status == "closed")).scalars()
    return set(rows)


def _period_of(spec: dict[str, Any], row: Any) -> str:
    value = getattr(row, spec["period_field"])
    return value if isinstance(value, str) else value.strftime("%Y-%m")


def _guard_period(spec: dict[str, Any], period: str, closed: set[str], *, verb: str) -> None:
    if period in closed:
        raise state_conflict(
            f"{period} 已经关账，不能再{verb}。"
            "关账期间的利润是一个「数过的话」，事后改它会让上个月的报表说不清是哪一版；"
            "请把调整做到当前开放期间，或先取消关账。",
            period=period,
            closed=sorted(closed),
        )


# ---------------------------------------------------------------------------
# 派生重算：改完主字段，跟着变的口径要一起变
# ---------------------------------------------------------------------------


def _recalc_settlement(row: FinSettlement) -> dict[str, Any]:
    """结算单的净额永远由五项费用推出来，不单独存一个"手填的净额"。

    如果允许手填，就会出现「毛销售 100、各项扣费 30、净额写着 90」这种内部矛盾，
    而这种矛盾在页面上看不出来——所有派生的报表都会按那个手填的 90 走。
    """
    before = d(row.net_amount)
    net = (
        d(row.gross_sales)
        - d(row.platform_fee)
        - d(row.ad_fee)
        - d(row.refund_amount)
        - d(row.other_fee)
    )
    row.net_amount = net.quantize(Q2)
    return {"field": "net_amount", "before": f"{before.quantize(Q2)}", "after": f"{row.net_amount}"}


def _resync_ledger(session, partner_id: str) -> int:
    """按时间重算某个往来单位的滚动余额。

    改一张已入账单据的金额后，`balance_after` 这一列会与事实脱节。
    它不像金额那样会算错总和，但会让「这笔付完还剩多少」这个页面上的数字
    与下一笔的期初对不上——而这恰恰是往来对账最常被追问的一句。
    """
    rows = list(
        session.execute(
            select(FinLedgerEntry)
            .where(FinLedgerEntry.partner_id == partner_id)
            .order_by(FinLedgerEntry.occurred_at, FinLedgerEntry.entry_no, FinLedgerEntry.id)
        ).scalars()
    )
    balance = Z
    for row in rows:
        balance += d(row.amount) if row.direction == "in" else -d(row.amount)
        row.balance_after = balance.quantize(Q2)
    return len(rows)


# ---------------------------------------------------------------------------
# 缺口巡检：系统自己说"哪里缺、哪里对不上"
#
# 这一节是整个页面的入口。没有它，人工修正就只是一个"高级编辑框"——
# 没人知道该去改哪一张单。有了它，修正是**被缺口驱动的**：
# 每一条都指向一个具体单号、一句人话说明、和一个已经预填好的补录表单。
# ---------------------------------------------------------------------------


def _po_amounts(session) -> dict[str, Decimal]:
    """采购单金额 = Σ(下单数量 × 单价)。采购单头没有金额列，必须从行上算。"""
    rows = session.execute(
        select(InboundOrderLine.inbound_order_id, InboundOrderLine.qty_ordered, InboundOrderLine.unit_cost)
    ).all()
    ids = {row[0] for row in rows}
    orders = {
        row.id: row.po_no
        for row in session.execute(select(InboundOrder).where(InboundOrder.id.in_(ids))).scalars()
    }
    totals: dict[str, Decimal] = {}
    for order_id, qty, cost in rows:
        po_no = orders.get(order_id)
        if po_no is None:
            continue
        totals[po_no] = totals.get(po_no, Z) + d(qty) * d(cost)
    return {key: value.quantize(Q2) for key, value in totals.items()}


def _gap(
    code: str,
    severity: str,
    entity: str,
    target: str,
    title: str,
    detail: str,
    fix_hint: str,
    *,
    action: str = "patch",
    prefill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "entity": entity,
        "target": target,
        "title": title,
        "detail": detail,
        "fix_hint": fix_hint,
        "action": action,
        "prefill": prefill or {},
    }


def collect_gaps(session) -> list[dict[str, Any]]:
    """九类缺口。每一类都能在库里被验证，不是"建议关注"这种空话。"""
    gaps: list[dict[str, Any]] = []
    closed = _closed_periods(session)
    po_amount = _po_amounts(session)

    requests = list(session.execute(select(FinPaymentRequest)).scalars())
    by_po: dict[str, list[FinPaymentRequest]] = {}
    for row in requests:
        # 已驳回 / 已撤回的单不构成应付，不能算进"这张采购单请了多少钱"。
        # 不排掉它们，一张被驳回的单会让对账页永远报「请款超过采购承诺」——
        # 而那个数字其实是一张废单，人去看会以为自己付超了。
        if row.status in ("rejected", "withdrawn"):
            continue
        if row.linked_no:
            by_po.setdefault(row.linked_no, []).append(row)

    orders = list(session.execute(select(InboundOrder)).scalars())
    order_nos = {row.po_no for row in orders}
    suppliers = {row.id: row.name for row in session.execute(select(FinPartner)).scalars()}

    # ① 采购单没有任何请款单 —— 货定了、钱没记，应付是漏的
    for order in orders:
        if order.status == "draft" or order.po_no in by_po:
            continue
        amount = po_amount.get(order.po_no, Z)
        if amount <= 0:
            continue
        gaps.append(
            _gap(
                "PO_WITHOUT_REQUEST",
                "medium",
                "payment_request",
                order.po_no,
                f"采购单 {order.po_no} 没有任何请款单",
                f"下单金额 {amount:,.2f} {order.currency}，账上没有对应的应付记录",
                "补录一张请款单",
                action="create",
                prefill={"category": "purchase", "amount": f"{amount}", "currency": order.currency, "linked_no": order.po_no},
            )
        )

    # ② 请款单指向的采购单不存在 —— 挂错了单，钱追不到货上
    for row in requests:
        if not row.linked_no or not row.linked_no.startswith("PO-"):
            continue
        if row.linked_no not in order_nos:
            gaps.append(
                _gap(
                    "REQUEST_WITHOUT_PO",
                    "high",
                    "payment_request",
                    row.req_no,
                    f"请款单 {row.req_no} 关联的采购单 {row.linked_no} 不存在",
                    f"金额 {d(row.amount):,.2f} {row.currency}，这笔付出去的钱追不到任何一批货",
                    "改关联单号或改为非采购类请款",
                    prefill={"linked_no": row.linked_no},
                )
            )

    # ③ 请款合计超过采购承诺 —— 付的比买的还多
    for po_no, rows in by_po.items():
        if po_no not in po_amount:
            continue
        total = sum((d(row.amount) for row in rows), Z)
        if total > po_amount[po_no] + Q2:
            gaps.append(
                _gap(
                    "REQUEST_OVER_PO",
                    "high",
                    "payment_request",
                    po_no,
                    f"采购单 {po_no} 的请款合计超过采购金额",
                    f"请款 {total:,.2f} vs 采购 {po_amount[po_no]:,.2f}，超出 {total - po_amount[po_no]:,.2f}",
                    "修正金额或补一张差额说明",
                    prefill={"linked_no": po_no},
                )
            )

    # ④ 已付款却没有往来流水 —— 账上付了钱，流水里没有这笔
    paid_refs = {row.ref_no for row in session.execute(select(FinLedgerEntry)).scalars() if row.ref_no}
    for row in requests:
        if row.status == "paid" and row.req_no not in paid_refs:
            gaps.append(
                _gap(
                    "PAID_WITHOUT_LEDGER",
                    "medium",
                    "payment_request",
                    row.req_no,
                    f"请款单 {row.req_no} 已付款但没有往来流水",
                    f"金额 {d(row.amount):,.2f} {row.currency}，供应商往来余额里看不到这笔支出",
                    "补录一条付款流水",
                    prefill={"linked_no": row.req_no},
                )
            )

    # ⑤ 已到账但没匹配结算单 —— 钱到了，不知道是哪笔
    for row in session.execute(select(FinReceipt)).scalars():
        if row.status in ("confirmed", "unmatched") and not row.linked_no:
            gaps.append(
                _gap(
                    "RECEIPT_UNMATCHED",
                    "low",
                    "receipt",
                    row.receipt_no,
                    f"收款单 {row.receipt_no} 到账但未匹配单据",
                    f"金额 {d(row.amount):,.2f} {row.currency}，应收核销不掉",
                    "补上关联的结算单号",
                    prefill={"linked_no": row.linked_no or ""},
                )
            )

    # ⑥ 结算差额没写原因
    for row in session.execute(select(FinSettlement)).scalars():
        diff = d(row.net_amount) - d(row.matched_payment)
        if abs(diff) > Q2 and not (row.diff_reason or "").strip():
            gaps.append(
                _gap(
                    "SETTLEMENT_DIFF_NO_REASON",
                    "high",
                    "settlement",
                    row.settle_no,
                    f"结算单 {row.settle_no} 有 {diff:,.2f} 差额却没有原因",
                    f"净额 {d(row.net_amount):,.2f} vs 实收 {d(row.matched_payment):,.2f}（{row.channel} / {row.store_name}）",
                    "填写差额原因",
                    prefill={"diff_reason": ""},
                )
            )

    # ⑦ 已付款但发票未到 —— 钱付出去了，票没回来，税前不能扣
    for row in requests:
        if row.status == "paid" and row.invoice_status == "missing":
            gaps.append(
                _gap(
                    "INVOICE_MISSING",
                    "low",
                    "invoice",
                    row.req_no,
                    f"请款单 {row.req_no} 已付款但发票未到",
                    f"金额 {d(row.amount):,.2f} {row.currency}，税前无法列支",
                    "补录发票并核销",
                    action="create",
                    prefill={"kind": "purchase", "amount": f"{d(row.amount).quantize(Q2)}", "currency": row.currency, "linked_no": row.req_no},
                )
            )

    # ⑧ 批次没挂采购单 —— 货在库里，来源追不到
    orphan = list(session.execute(select(Batch).where(Batch.inbound_order_id.is_(None))).scalars())
    for row in orphan[:20]:
        gaps.append(
            _gap(
                "BATCH_WITHOUT_PO",
                "low",
                "batch",
                row.batch_no,
                f"批次 {row.batch_no} 没有挂采购单",
                f"{row.sku} 共 {row.qty_received} 件，这批货是从哪张单来的查不到",
                "在货源链路里重新回填",
            )
        )

    # ⑨ 已关账期间还挂着未决单据
    for row in requests:
        period = row.apply_date.strftime("%Y-%m")
        if period in closed and row.status in ("draft", "pending"):
            gaps.append(
                _gap(
                    "CLOSED_PERIOD_PENDING",
                    "high",
                    "payment_request",
                    row.req_no,
                    f"{period} 已关账，请款单 {row.req_no} 仍是「{PAY_STATUS.get(row.status, row.status)}」",
                    f"金额 {d(row.amount):,.2f} {row.currency}，这笔钱既没进上个月的账，也没进这个月",
                    "在当前开放期间重开一张",
                )
            )

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    gaps.sort(key=lambda item: (severity_rank[item["severity"]], item["code"], item["target"]))
    for item in gaps:
        item["supplier"] = suppliers.get(item["target"], None)
    return gaps


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@router.get("/fix/schema")
def fix_schema(ctx: Ctx) -> dict:
    """可补录 / 可修正的实体与字段白名单。

    前端拿它渲染表单，后端拿它做校验——**同一份定义**。这样"前端能填、后端不认"
    或者反过来"后端能改、界面上没有入口"这两种情况都不会出现。
    """
    can_fix = ctx.has_perm("finance:fix")
    partners = [
        {"value": row.id, "label": row.name, "type": row.partner_type}
        for row in ctx.session.execute(select(FinPartner).order_by(FinPartner.name)).scalars()
    ]
    return respond(
        ctx,
        {
            "can_fix": can_fix,
            "min_reason": MIN_REASON,
            "partners": partners,
            "entities": [
                {
                    "entity": entity,
                    "label": spec["label"],
                    "key": spec["key"],
                    "creatable": spec["creatable"],
                    "status_map": spec["status_map"],
                    "fields": [
                        {**field, "editable_in": field["editable_in"] or list(spec["status_map"])}
                        for field in spec["fields"]
                    ],
                }
                for entity, spec in ENTITIES.items()
            ],
            "locked_notes": [
                "已关账期间的单据不能补录也不能修正，调整请做到当前开放期间",
                "已付款的请款单、已到账的收款单金额锁定，只能作废后补一张差额单",
                "结算单只能修正，不能新建——凭空建一张等于伪造平台打款",
                "每一笔补录与修正都必须写原因，原因会进审计日志",
            ],
        },
    )


@router.get("/fix/gaps")
def fix_gaps(ctx: Ctx, severity: str | None = None, entity: str | None = None) -> dict:
    """缺口巡检：数据没录入的、录错的、对不上的，一次列全。"""
    rows = collect_gaps(ctx.session)
    filtered = [
        row
        for row in rows
        if (not severity or row["severity"] == severity) and (not entity or row["entity"] == entity)
    ]
    by_severity: dict[str, int] = {}
    for row in rows:
        by_severity[row["severity"]] = by_severity.get(row["severity"], 0) + 1
    by_code: dict[str, int] = {}
    for row in rows:
        by_code[row["code"]] = by_code.get(row["code"], 0) + 1
    return respond(
        ctx,
        {
            "items": filtered,
            "totals": {"count": len(rows), "shown": len(filtered), "by_severity": by_severity, "by_code": by_code},
            "can_fix": ctx.has_perm("finance:fix"),
            "note": (
                "缺口不是「告警」，是「待办」：每一条都指向一个具体单号，点进去就是预填好的补录或修正表单。"
                "高危三类（请款超采购承诺 / 结算差额无原因 / 关账后仍有未决）会直接影响报表可信度，先处理它们。"
            ),
        },
    )


@router.get("/fix/history")
def fix_history(ctx: Ctx, limit: int = Query(50, ge=1, le=200)) -> dict:
    """修正留痕。读的是 action_log，与审计页同一份数据，不另建一张"修改记录表"。"""
    session = ctx.session
    rows = list(
        session.execute(
            select(ActionLog)
            .where(ActionLog.decision.in_([DECISION_PATCH, DECISION_CREATE]))
            .order_by(ActionLog.created_at.desc(), ActionLog.id.desc())
            .limit(limit)
        ).scalars()
    )
    items = []
    for row in rows:
        evidence = row.evidence if isinstance(row.evidence, dict) else {}
        items.append(
            {
                "log_no": row.log_no,
                "decision": row.decision,
                "decision_label": audit.DECISIONS.get(row.decision, row.decision),
                "by": row.decision_by,
                "at": row.decision_at.isoformat() if row.decision_at else None,
                "entity": evidence.get("entity"),
                "entity_label": ENTITIES.get(evidence.get("entity", ""), {}).get("label", evidence.get("entity")),
                "target": evidence.get("target"),
                "reason": evidence.get("reason"),
                # 补录没有"改前"，但补进去的内容必须能一眼看到——
                # 否则留痕页只能看到一句原因，看不出到底补了多少钱、补给了谁。
                "values": evidence.get("values") or {},
                "changes": evidence.get("changes") or [],
                "verify": evidence.get("verify") or [],
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "totals": {"count": len(items), "patch": sum(1 for i in items if i["decision"] == DECISION_PATCH), "create": sum(1 for i in items if i["decision"] == DECISION_CREATE)},
            "note": "补录与修正共用一条时间线。改前改后都留在这里，审计页（P6）按 decision 也能筛到同一批记录。",
        },
    )


REQUEST_STATUS = {
    "pending": "待审批",
    "applied": "已生效",
    "rejected": "已驳回",
    "expired": "已过期",
}


def _expire_stale_requests(session, now) -> int:
    """把审批单已经过期/驳回的申请单同步成对应状态。

    不这么做的话，那些申请会永远停在「待审批」：审批单 24 小时自动过期，
    而申请单没人去动它。页面上就会出现一张"三天前提交、还在等审批"的单，
    实际上它早就批不了了——这种"看起来还能等"的假象比直接标过期更费人。
    """
    rows = (
        session.execute(select(FinFixRequest).where(FinFixRequest.status == "pending")).scalars().all()
    )
    changed = 0
    for request in rows:
        approval = session.get(Approval, request.approval_id) if request.approval_id else None
        if approval is None:
            request.status = "expired"
            request.result_note = "审批单不存在"
            changed += 1
            continue
        if approval.status == "rejected":
            request.status = "rejected"
            request.result_note = (approval.reject_reason or "")[:200]
            request.applied_at = now
            changed += 1
            continue
        expires_at = (
            approval.expires_at if approval.expires_at.tzinfo else approval.expires_at.replace(tzinfo=UTC)
        )
        if approval.status == "expired" or expires_at <= now:
            request.status = "expired"
            request.result_note = "审批超时未处理（默认 24 小时），需要重新提交"
            request.applied_at = now
            changed += 1
    if changed:
        session.flush()
    return changed


@router.get("/fix/requests")
def fix_requests(ctx: Ctx, status: str | None = None, limit: int = Query(50, ge=1, le=200)) -> dict:
    """修正申请列表：谁提的、要改什么、现在卡在谁那里、最后有没有生效。

    只有留痕表（`/fix/history`）的时候，一笔修正从提交到生效之间的等待是看不见的
    ——页面上只有"没变"和"变了"两个状态，而审批恰恰是中间那段。
    """
    session = ctx.session
    _expire_stale_requests(session, ctx.clock.now())
    stmt = select(FinFixRequest).order_by(FinFixRequest.requested_at.desc(), FinFixRequest.id.desc()).limit(limit)
    if status:
        stmt = stmt.where(FinFixRequest.status == status)
    rows = list(session.execute(stmt).scalars())
    items = []
    for row in rows:
        spec = ENTITIES.get(row.entity, {})
        items.append(
            {
                "request_no": row.request_no,
                "entity": row.entity,
                "entity_label": spec.get("label", row.entity),
                "key": row.entity_key,
                "status": row.status,
                "status_label": REQUEST_STATUS.get(row.status, row.status),
                "reason": row.reason,
                "changes": row.changes or [],
                "warning": row.warning,
                "approval_no": row.approval_no,
                "approval_id": row.approval_id,
                "requested_by": row.requested_by,
                "requested_at": row.requested_at.isoformat() if row.requested_at else None,
                "applied_by": row.applied_by,
                "applied_at": row.applied_at.isoformat() if row.applied_at else None,
                "result_note": row.result_note,
            }
        )
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return respond(
        ctx,
        {
            "items": items,
            "totals": {"count": len(items), "by_status": counts},
            "approver_role": "exec",
            "note": (
                "修正必须先审批：提交后数据不会立刻变，管理层批准的那一刻才写库并留痕。"
                "审批期间单据保持原值——这是「先看清楚再改」与「改完再说」的区别。"
            ),
        },
    )


def _next_free_code(session, spec: dict[str, Any], sequence: str, prefix: str) -> str:
    """分配一个真正没被占用的单号。

    不能直接用 `next_code` 的结果，因为**序列计数器并不知道库里已经有哪些号**：
    演示种子的单号是手写的（PR-0001…PR-0023），而 `sequence_counter` 是空的，
    第一次分配必然返回 PR-0001 —— 撞唯一键，抛 IntegrityError，接口 500。

    这不是"重置数据忘了清计数器"的一次性问题：任何从外部系统导入过单据的库，
    序列都会落后于实际单号。所以这里试到不冲突为止，而不是假定序列可信。
    """
    key_field = spec["key"]
    for _ in range(200):
        candidate = next_code(session, sequence, prefix=prefix, width=4)
        taken = session.execute(
            select(spec["model"]).where(getattr(spec["model"], key_field) == candidate)
        ).first()
        if taken is None:
            return candidate
    raise duplicate(
        f"{spec['label']}的号段已被占满，无法自动分配单号；请手工指定一个未被占用的单号",
        entity=spec["key"],
    )


@router.post("/fix/{entity}")
def backfill_entity(ctx: Ctx, entity: str, payload: dict) -> dict:
    """补录一张缺失的单据。

    校验比修正轻，只回答"这张单能不能存在"：必填是否齐、编号是否撞、
    归属期间是否已关账。不校验"改完等式成不成立"——那是修正才需要担心的事，
    因为补录的是原本就不存在的东西，不存在"改前"这个对照物。
    """
    ctx.require_perm("finance:fix")
    spec = _spec(entity)
    if not spec["creatable"]:
        raise invalid_argument(
            f"{spec['label']}不支持补录：{spec['label']}由平台或业务系统产生，人工新建等于伪造原始凭证。"
            "如果确实少了一张，请从源头重导，或补一张调整单。",
            entity=entity,
        )

    session = ctx.session
    reason = str(payload.get("reason") or "").strip()
    if len(reason) < MIN_REASON:
        raise invalid_argument(
            f"补录原因至少 {MIN_REASON} 个字：这句话要能回答半年后「这张单为什么是补的」",
            min_reason=MIN_REASON,
            got=len(reason),
        )

    raw_values = payload.get("values") or {}
    if not isinstance(raw_values, dict) or not raw_values:
        raise invalid_argument("values 不能为空")
    # 拷一份再补默认值，不动调用方传进来的对象。
    raw_values = dict(raw_values)
    field_names = {field["name"] for field in spec["fields"]}
    # 申请人不由外部指定：补录的单据如果申请人是别人，等于替别人签字。
    if "applicant" in field_names and not raw_values.get("applicant"):
        raw_values["applicant"] = ctx.actor
    # 补录发票默认是「已收票」而不是「已付未收票」：人拿着一张票来补录，
    # 票就在手上。默认成 missing 会让"票没到"的统计凭空多一笔。
    if entity == "invoice" and not raw_values.get("status"):
        raw_values["status"] = "received"
    # 请款单的到期日按供应商账期推算，不让人手填。
    # `supplier.settlement_days` 这一列存在的意义就是这个：手填的到期日
    # 永远会被填成"今天"，而"今天"不是账期。
    if entity == "payment_request" and not raw_values.get("due_date"):
        apply_raw = str(raw_values.get("apply_date") or ctx.clock.now().date().isoformat())[:10]
        raw_values["apply_date"] = raw_values.get("apply_date") or apply_raw
        partner_id = str(raw_values.get("partner_id") or "")
        partner = session.get(FinPartner, partner_id) if partner_id else None
        days = int(partner.settlement_days) if partner is not None else 30
        raw_values["due_date"] = (date.fromisoformat(apply_raw) + timedelta(days=days)).isoformat()

    # 系统字段一律拒绝，而不是静默忽略：静默忽略会让"我明明传了 paid"变成一个
    # 查不出原因的"怎么没生效"。
    blocked = [name for name in raw_values if name in _SYSTEM_FIELDS]
    if blocked:
        raise invalid_argument(f"这些字段由系统生成，不能人工填写：{blocked}", blocked=blocked)

    allowed = {field["name"] for field in spec["fields"]} | {spec["key"]}
    unknown = sorted(set(raw_values) - allowed)
    if unknown:
        raise invalid_argument(f"这些字段不在可补录范围内：{unknown}", allowed=sorted(allowed))

    values: dict[str, Any] = {}
    key_field = spec["key"]
    for field in spec["fields"]:
        # 单号单独处理（可能是外部凭证号，也可能由序列生成），不参与"必填字段"这条路径，
        # 否则补录发票会要求人先编一个发票号——而发票号本来就在票上。
        if field["name"] == key_field:
            continue
        if field["name"] not in raw_values:
            # 有默认值的先落默认值，再谈必填。顺序很重要：先判必填的话，
            # 一张只要"事由 + 伙伴 + 金额 + 日期"就能补的收款单，会被
            # 「付款方式必填」这种毫无信息量的字段挡住。
            if field["default"] is not None:
                values[field["name"]] = _coerce(session, spec, field, field["default"])
                continue
            if field["required"]:
                raise invalid_argument(f"「{field['label']}」必填", field=field["name"])
            continue
        values[field["name"]] = _coerce(session, spec, field, raw_values[field["name"]])

    # 单号：允许指定（外部凭证号），否则按序列生成。指定时必须查重——
    # 撞唯一键会抛 IntegrityError 变成 500，而这里应该是一句人话。
    provided_key = str(raw_values.get(key_field) or "").strip()
    if provided_key:
        exists = session.execute(select(spec["model"]).where(getattr(spec["model"], key_field) == provided_key)).first()
        if exists:
            raise duplicate(f"{spec['label']} {provided_key} 已存在", entity=entity, key=provided_key)
        key_meta = _field(spec, key_field)
        key_value = _coerce(session, spec, key_meta, provided_key) if key_meta else provided_key
    else:
        sequence, prefix = spec["code"]
        key_value = _next_free_code(session, spec, sequence, prefix)

    # 期间锁：新单据落在已关账月份同样不允许——补录进关账期，
    # 等于让"上个月已经数过的利润"变了，比修正还隐蔽。
    closed = _closed_periods(session)
    period_value = values.get(spec["period_field"])
    if period_value is not None:
        period = period_value if isinstance(period_value, str) else period_value.strftime("%Y-%m")
        _guard_period(spec, period, closed, verb="补录")

    # 状态与创建时间由这里给，不接受外部传入——见上面 blocked 的注释。
    defaults: dict[str, Any] = {"status": "draft" if entity == "payment_request" else "pending"}
    now = ctx.clock.now()

    row = spec["model"](
        id=ulid(),
        **{key_field: key_value},
        **values,
        **{k: v for k, v in defaults.items() if k not in values},
        created_at=now,
    )
    if hasattr(row, "updated_at"):
        row.updated_at = now
    session.add(row)
    session.flush()

    audit.record(
        ctx,
        DECISION_CREATE,
        {
            "entity": entity,
            "entity_label": spec["label"],
            "target": key_value,
            "reason": reason,
            "values": {key: _json_safe(value) for key, value in values.items()},
            "changes": [],
        },
    )
    return respond(
        ctx,
        {
            "entity": entity,
            "entity_label": spec["label"],
            "key": key_value,
            "status": getattr(row, "status", None),
            # 返回会计期间（YYYY-MM）而不是单据上的原始日期：补录之后最常被问的是
            # "这笔进了哪个月的账"，而日期本身在表单里刚填过。
            "period": _period_of(spec, row),
            "values": {name: _json_safe(value) for name, value in values.items()},
            "reason": reason,
            "audit_by": ctx.actor,
        },
        extra={"created": True},
    )


@router.patch("/fix/{entity}/{key}")
def patch_entity(ctx: Ctx, entity: str, key: str, payload: dict) -> dict:
    """提交一笔修正（**不直接落库**，先走审批）。

    与补录的三点不同，每一点都是"因为这张单已经存在"：
    ① 要算清改前改后（审计要能对照）；
    ② 已关账的期间不许动（这笔数已经进过报表）；
    ③ 改完要复核与本单相关的等式，不成立就整笔拒绝，不给"先改坏再补"的机会。

    第④点是这一轮加的：**修正本身要被审**。提交这个接口只产生两张单
    （修正申请 + 审批单），数据真正变更发生在管理层批准的那一刻。
    为什么不在提交时先写、驳回再撤回：撤回会留下"改过又改回来"的两条历史，
    而报表在中间那段时间读到的是错数——先改后审，等于把风险窗口打开。
    """
    ctx.require_perm("finance:fix")
    spec = _spec(entity)
    session = ctx.session

    reason = str(payload.get("reason") or "").strip()
    if len(reason) < MIN_REASON:
        raise invalid_argument(
            f"修正原因至少 {MIN_REASON} 个字。要写清「原来是什么、为什么错了、按什么改成现在这样」，"
            "否则三个月后被问到这笔改动时，没人能还原当时的判断",
            min_reason=MIN_REASON,
            got=len(reason),
        )

    patch = payload.get("patch") or {}
    if not isinstance(patch, dict) or not patch:
        raise invalid_argument("patch 不能为空")

    unknown = sorted(set(patch) - {field["name"] for field in spec["fields"]})
    if unknown:
        raise invalid_argument(
            f"这些字段不允许人工修改：{unknown}。单号、状态、创建时间不在可改范围内",
            allowed=[field["name"] for field in spec["fields"]],
        )

    row = session.execute(select(spec["model"]).where(getattr(spec["model"], spec["key"]) == key)).scalar_one_or_none()
    if row is None:
        raise not_found(spec["label"], key)

    closed = _closed_periods(session)
    _guard_period(spec, _period_of(spec, row), closed, verb="修正")

    status = str(getattr(row, spec["status_field"]) or "")
    changes: list[dict[str, Any]] = []
    new_values: dict[str, Any] = {}
    for name, raw in patch.items():
        field = _field(spec, name)
        if field is None:  # 理论上到不了，unknown 已经拦过一遍，留作兜底
            raise invalid_argument(f"不认识的字段：{name}", field=name)
        allowed_status = field["editable_in"] or list(spec["status_map"])
        if status not in allowed_status:
            label = spec["status_map"].get(status, status)
            raise state_conflict(
                f"单据当前是「{label}」，这个状态下不能改「{field['label']}」",
                field=name,
                status=status,
                editable_in=allowed_status,
            )
        value = _coerce(session, spec, field, raw)
        current = getattr(row, name)
        if _same(current, value):
            continue
        changes.append({"field": name, "label": field["label"], "before": _json_safe(current), "after": _json_safe(value)})
        new_values[name] = value

    if not changes:
        raise invalid_argument("提交的值与现有值完全一致，没有需要修改的内容")

    # 改日期可能把单据挪进一个已关账的月份。这一条单独校验，
    # 因为"原期间"和"新期间"是两件事：原期间开放、新期间已关，同样不能进。
    period_field = spec["period_field"]
    if period_field in new_values:
        period_value = new_values[period_field]
        period = period_value if isinstance(period_value, str) else period_value.strftime("%Y-%m")
        _guard_period(spec, period, closed, verb="把单据挪进")

    # 写前预检：改完这条等式还成不成立。不成立就整笔拒绝，
    # 而不是"先写进去，等用户看到红线再改回来"——那种中间态如果被保存，
    # 报表就已经读到一个错数了。
    warning = _precheck(session, entity, row, new_values)

    # 同一张单据同时只允许有一笔在审的修正。两笔并行的话，第二笔执行时改前值
    # 一定对不上，用户看到的会是"审批通过了但没生效"——那种失败最难解释。
    pending = session.execute(
        select(FinFixRequest).where(
            FinFixRequest.entity == entity,
            FinFixRequest.entity_key == key,
            FinFixRequest.status == "pending",
        )
    ).scalar_one_or_none()
    if pending is not None:
        raise state_conflict(
            f"这张单已有一笔待审批的修正（{pending.request_no}），等它批完再提新的",
            request_no=pending.request_no,
        )

    now = ctx.clock.now()
    request_no = _next_free_request_no(session)
    approval_no, approval = _create_fix_approval(ctx, request_no=request_no)
    request = FinFixRequest(
        id=ulid(),
        request_no=request_no,
        entity=entity,
        entity_key=key,
        status="pending",
        reason=reason,
        changes=changes,
        warning=warning,
        approval_id=approval.id,
        approval_no=approval_no,
        requested_by=ctx.actor,
        requested_at=now,
        created_at=now,
    )
    session.add(request)
    session.flush()

    audit.record(
        ctx,
        DECISION_REQUESTED,
        {
            "entity": entity,
            "entity_label": spec["label"],
            "target": key,
            "request_no": request_no,
            "approval_no": approval_no,
            "reason": reason,
            "status": status,
            "changes": changes,
            "warning": warning,
        },
    )
    # **注意这里不改库。** 修正必须过审批，所以这个接口只产生两张单：
    # 修正申请单（FX-xxxx）与审批单（APR-...）。数据真正变更发生在审批通过的那一刻，
    # 由 `apply_approved_fix()` 在同一个事务里执行——审批没过，单据一个字节都不会变。
    return respond(
        ctx,
        {
            "entity": entity,
            "entity_label": spec["label"],
            "key": key,
            "request_no": request_no,
            "approval_no": approval_no,
            "approval_id": approval.id,
            "status": "pending_approval",
            "changes": changes,
            "warning": warning,
            "approver_role": "exec",
            "note": "修正已提交审批：管理层（exec）批准后才会真正写库。审批期间单据保持原值。",
            "requested_by": ctx.actor,
        },
        extra={"action": "submit", "request": request_no},
    )


def _next_free_request_no(session) -> str:
    """FX-0001 起排，撞号就往后取。

    与单号分配同一个理由：序列计数器不知道库里已经有哪些号，
    重置后从 1 开始，撞上历史号就会让接口 500。
    """
    for _ in range(200):
        candidate = next_code(session, "fin_fix_request", prefix="FX", width=4)
        taken = session.execute(
            select(FinFixRequest.id).where(FinFixRequest.request_no == candidate)
        ).first()
        if taken is None:
            return candidate
    raise duplicate("修正申请号段已被占满，无法分配单号")


def _create_fix_approval(ctx: Ctx, *, request_no: str) -> tuple[str, Any]:
    """为修正申请开一张审批单，并展开级次。

    级次按 `approval_rule` 里的 `finance_fix` 规则展开，阈值 0、审批人 `exec`。
    **不用单级审批**：单级路径没有"发起人不能批自己"的校验，而这里恰恰最需要
    ——提交人就是财务主管，如果他能自己点通过，这道审批等于不存在。
    """
    session = ctx.session
    approval_no = ""
    for _ in range(200):
        approval_no = next_code(
            session, "approval", prefix="APR", width=4, middle=ctx.clock.today().strftime("%Y%m%d")
        )
        if session.execute(select(Approval.id).where(Approval.approval_no == approval_no)).first() is None:
            break
    else:
        raise duplicate("审批单号分配失败，请稍后重试")

    version = snapshot_service.current_version(session) or "unknown"
    approval = approval_gate.create_approval(
        session,
        approval_no=approval_no,
        biz_type="finance_fix",
        biz_id=request_no,
        requested_by=ctx.actor,
        snapshot_version=version,
        now=ctx.clock.now(),
    )
    # 传 0 而不是金额：修正的"金额"没有意义（可能改的是供应商或发票号），
    # 但必须让 `expand_steps` 展开出一条级次，才能拿到分级审批的
    # 「发起人不能批自己」与「必须是本级角色」两道校验。
    steps = approval_gate.expand_steps(session, approval, Z, now=ctx.clock.now())
    if not steps:
        # 规则表被删空时会走到这里。宁可提交失败，也不要"提交成功但没人能批"。
        raise invalid_argument(
            "审批链缺少 finance_fix 规则，无法确定谁该批这笔修正；请管理员在审批规则里补一条",
            biz_type="finance_fix",
        )
    return approval_no, approval


def apply_approved_fix(ctx: Ctx, approval_id: str) -> dict[str, Any] | None:
    """审批单落定后处理对应的修正申请：通过则执行，驳回则作废。

    由审批决定接口在同一个事务里调用。**执行失败必须整笔抛错**：那样审批决定
    也会一起回滚，审批单仍是待批状态——比"审批通过了但数据没改"更好解释，
    因为后者会让审批人以为自己批的东西生效了。

    三道检查在审批期间可能全部失效，所以这里全部重跑一遍：
    ① 单据是否被挪进了已关账的期间；
    ② 单据状态是否变了（已付款金额就锁在状态上）；
    ③ 改前值是否还是提交时的那个值（被别人改过的，这笔修正已经过期）。
    """
    session = ctx.session
    request = session.execute(
        select(FinFixRequest).where(FinFixRequest.approval_id == approval_id)
    ).scalar_one_or_none()
    if request is None:
        return None
    approval = session.get(Approval, approval_id)
    if approval is None:
        return None

    now = ctx.clock.now()
    if approval.status == "rejected":
        request.status = "rejected"
        request.result_note = (approval.reject_reason or "")[:200]
        request.applied_by = ctx.actor
        request.applied_at = now
        session.flush()
        audit.record(
            ctx,
            DECISION_REJECTED,
            {
                "entity": request.entity,
                "target": request.entity_key,
                "request_no": request.request_no,
                "approval_no": request.approval_no,
                "reason": request.reason,
                "changes": request.changes or [],
                "reject_reason": approval.reject_reason,
            },
        )
        return {"request_no": request.request_no, "status": "rejected", "reject_reason": approval.reject_reason}

    if approval.status != "approved" or request.status != "pending":
        # partially_approved：还有上一级没签，什么都不该发生
        return None

    spec = ENTITIES[request.entity]
    model = spec["model"]
    row = session.execute(select(model).where(getattr(model, spec["key"]) == request.entity_key)).scalar_one_or_none()
    if row is None:
        raise not_found(spec["label"], request.entity_key)

    closed = _closed_periods(session)
    _guard_period(spec, _period_of(spec, row), closed, verb="修正")
    status = str(getattr(row, spec["status_field"]) or "")

    new_values: dict[str, Any] = {}
    stale: list[dict[str, Any]] = []
    for change in request.changes or []:
        field = _field(spec, change["field"])
        if field is None:
            raise invalid_argument(f"修正申请里出现不认识的字段：{change['field']}")
        allowed_status = field["editable_in"] or list(spec["status_map"])
        if status not in allowed_status:
            raise state_conflict(
                f"审批期间单据状态变成了「{spec['status_map'].get(status, status)}」，"
                f"这个状态下不能再改「{field['label']}」，这笔修正已失效",
                field=change["field"],
                status=status,
            )
        current = getattr(row, change["field"])
        if _json_safe(current) != change["before"]:
            stale.append(
                {
                    "field": change["field"],
                    "label": field["label"],
                    "expect": change["before"],
                    "current": _json_safe(current),
                }
            )
            continue
        new_values[change["field"]] = _coerce(session, spec, field, change["after"])
    if stale:
        raise state_conflict(
            "单据在审批期间被改过，这笔修正的内容已经过期：改前值不再是提交时的值。"
            "请让申请人核对现状后重新提交——直接按旧对照表写进去会把别人刚改对的数覆盖掉",
            stale=stale,
        )

    period_field = spec["period_field"]
    if period_field in new_values:
        period_value = new_values[period_field]
        period = period_value if isinstance(period_value, str) else period_value.strftime("%Y-%m")
        _guard_period(spec, period, closed, verb="把单据挪进")

    _precheck(session, request.entity, row, new_values)

    for name, value in new_values.items():
        setattr(row, name, value)
    if hasattr(row, "updated_at"):
        row.updated_at = now

    derived: list[dict[str, Any]] = []
    if request.entity == "settlement" and any(name in new_values for name in SETTLE_FEE_FIELDS):
        derived.append(_recalc_settlement(row))
    if request.entity == "invoice" and ("amount" in new_values or "tax_rate" in new_values):
        tax_before = d(row.tax_amount)
        row.tax_amount = (d(row.amount) * d(row.tax_rate)).quantize(Q2)
        derived.append({"field": "tax_amount", "before": f"{tax_before.quantize(Q2)}", "after": f"{row.tax_amount}"})
    if "partner_id" in new_values:
        derived.append({"field": "ledger_resynced", "before": None, "after": _resync_ledger(session, row.partner_id)})

    session.flush()
    verify = _verify_after(session, request.entity, row)

    request.status = "applied"
    request.applied_by = ctx.actor
    request.applied_at = now
    request.result_note = "审批通过，已生效"
    session.flush()

    audit.record(
        ctx,
        DECISION_PATCH,
        {
            "entity": request.entity,
            "entity_label": spec["label"],
            "target": request.entity_key,
            "request_no": request.request_no,
            "approval_no": request.approval_no,
            "reason": request.reason,
            "requested_by": request.requested_by,
            "approved_by": ctx.actor,
            "status": status,
            "changes": request.changes or [],
            "derived": derived,
            "verify": verify,
            "warning": request.warning,
        },
    )
    return {
        "request_no": request.request_no,
        "approval_no": request.approval_no,
        "status": "applied",
        "entity": request.entity,
        "key": request.entity_key,
        "changes": request.changes or [],
        "derived": derived,
        "verify": verify,
    }


def _precheck(session, entity: str, row: Any, new_values: dict[str, Any]) -> str | None:
    """改前试算：会不会破坏与本单相关的那条等式。

    返回一句"允许但要提醒"的话，或者抛异常直接拒绝。
    """
    if entity == "payment_request" and "amount" in new_values and row.linked_no:
        po_no = row.linked_no
        amounts = _po_amounts(session)
        if po_no in amounts:
            others = sum(
                (
                    d(other.amount)
                    for other in session.execute(
                        select(FinPaymentRequest).where(
                            FinPaymentRequest.linked_no == po_no,
                            FinPaymentRequest.req_no != row.req_no,
                            FinPaymentRequest.status.notin_(("rejected", "withdrawn")),
                        )
                    ).scalars()
                ),
                Z,
            )
            total = others + d(new_values["amount"])
            if total > amounts[po_no] + Q2:
                raise invalid_argument(
                    f"改完之后采购单 {po_no} 的请款合计会变成 {total:,.2f}，超过采购金额 {amounts[po_no]:,.2f}。"
                    "付的比买的还多，这张单不能这么改",
                    po=po_no,
                    request_total=f"{total.quantize(Q2)}",
                    po_amount=f"{amounts[po_no]}",
                )

    if entity == "settlement":
        # 把五项费用按"改后"的值重算一遍净额，再看差额有没有解释。
        gross = d(new_values.get("gross_sales", row.gross_sales))
        platform = d(new_values.get("platform_fee", row.platform_fee))
        ad = d(new_values.get("ad_fee", row.ad_fee))
        refund = d(new_values.get("refund_amount", row.refund_amount))
        other = d(new_values.get("other_fee", row.other_fee))
        net = gross - platform - ad - refund - other
        matched = d(new_values.get("matched_payment", row.matched_payment))
        diff_reason = new_values.get("diff_reason", row.diff_reason)
        if abs(net - matched) > Q2 and not str(diff_reason or "").strip():
            raise invalid_argument(
                f"改完之后净额 {net:,.2f} 与实收 {matched:,.2f} 差 {net - matched:,.2f}，"
                "但差额原因为空。差额必须有人说明，否则这笔钱永远对不上",
                net=f"{net.quantize(Q2)}",
                matched=f"{matched.quantize(Q2)}",
            )
        if abs(net - matched) > Q2:
            return f"净额与实收仍差 {net - matched:,.2f}，已记录原因"
    return None


def _verify_after(session, entity: str, row: Any) -> list[dict[str, Any]]:
    """修正之后立刻复核。这里只做"与本单相关"的等式，不跑全表——

    全表校验是链路页（F16）的事，这里要的是"我刚改的这张单有没有把账改坏"。
    """
    checks: list[dict[str, Any]] = []
    if entity == "settlement":
        net = (
            d(row.gross_sales) - d(row.platform_fee) - d(row.ad_fee) - d(row.refund_amount) - d(row.other_fee)
        ).quantize(Q2)
        checks.append(
            {
                "label": "净额 = 毛销售 − 平台佣金 − 广告费 − 退款 − 其他",
                "ok": abs(net - d(row.net_amount)) <= Q2,
                "detail": f"{net:,.2f} vs 存储值 {d(row.net_amount):,.2f}",
            }
        )
        diff = d(row.net_amount) - d(row.matched_payment)
        checks.append(
            {
                "label": "净额与实收的差额有原因（或本来就为零）",
                "ok": abs(diff) <= Q2 or bool(str(row.diff_reason or "").strip()),
                "detail": f"差额 {diff:,.2f}" + ("" if abs(diff) <= Q2 else ("，原因已填" if row.diff_reason else "，原因为空")),
            }
        )
    if entity == "payment_request" and row.linked_no:
        amounts = _po_amounts(session)
        if row.linked_no in amounts:
            total = sum(
                (
                    d(other.amount)
                    for other in session.execute(
                        select(FinPaymentRequest).where(
                            FinPaymentRequest.linked_no == row.linked_no,
                            FinPaymentRequest.status.notin_(("rejected", "withdrawn")),
                        )
                    ).scalars()
                ),
                Z,
            )
            checks.append(
                {
                    "label": "该采购单的请款合计不超过采购金额",
                    "ok": total <= amounts[row.linked_no] + Q2,
                    "detail": f"请款 {total:,.2f} vs 采购 {amounts[row.linked_no]:,.2f}",
                }
            )
    if entity == "invoice" and row.status == "verified":
        checks.append({"label": "已认证发票应含税率与税额", "ok": d(row.tax_rate) > 0, "detail": f"税率 {d(row.tax_rate)}"})
    return checks


@router.get("/fix/entity/{entity}/{key}")
def fix_entity_detail(ctx: Ctx, entity: str, key: str) -> dict:
    """取一张单据的当前值，供修正表单回填与"改前"对照。"""
    spec = _spec(entity)
    row = ctx.session.execute(select(spec["model"]).where(getattr(spec["model"], spec["key"]) == key)).scalar_one_or_none()
    if row is None:
        raise not_found(spec["label"], key)
    status = str(getattr(row, spec["status_field"]) or "")
    closed = _closed_periods(ctx.session)
    period = _period_of(spec, row)
    return respond(
        ctx,
        {
            "entity": entity,
            "entity_label": spec["label"],
            "key": key,
            "status": status,
            "status_label": spec["status_map"].get(status, status),
            "period": period,
            "period_closed": period in closed,
            "values": {field["name"]: _json_safe(getattr(row, field["name"], None)) for field in spec["fields"]},
            "editable": [
                field["name"]
                for field in spec["fields"]
                if period not in closed and status in (field["editable_in"] or list(spec["status_map"]))
            ],
            "can_fix": ctx.has_perm("finance:fix"),
        },
    )
