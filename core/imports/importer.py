"""CSV 批量导入：先预览、再提交。

**为什么必须分两步**：上线第一天要导进来的东西（供应商档案、SKU 主数据）
一次几百上千行，其中一定有几行是脏的。如果只有一个"导入"按钮，用户要么全量失败
（不知道错在哪几行），要么部分成功——后者更糟：系统里有了一半数据、另一半没有，
而且没人知道是哪一半。所以 `preview` 只解析与校验、一行不写；`commit` 才落库。

**为什么是 upsert 而不是 insert**：导入的目的是"补齐历史数据"，同一个 `code`
导第二遍应该更新，而不是撞唯一键报错。被跳过的行会明确计数，不静默吞掉。

**为什么有行数上限**：单次 2000 行是刻意的。一是 SQLite 单写锁下大批量写入会把
接口拖到超时；二是"一次导一万行"通常意味着没人看过这些数据，出错范围不可控。
超过上限应当拆文件，或走运维脚本。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

MAX_ROWS = 2000
MAX_ERRORS = 50


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    required: bool = False
    kind: str = "str"  # str / int / decimal / date / enum
    choices: tuple[str, ...] = ()
    example: str = ""
    default: Any = None


@dataclass(frozen=True)
class ImportSpec:
    kind: str
    label: str
    key: tuple[str, ...]
    columns: tuple[Column, ...]
    note: str = ""


PARTNERS = ImportSpec(
    kind="partners",
    label="往来单位",
    key=("code",),
    note="code 相同的行会被更新，不会新建重复单位。settlement_days 决定请款单到期日，别填 0 除非现结。",
    columns=(
        Column("code", "单位编码", required=True, example="SUP-01"),
        Column("name", "单位名称", required=True, example="深圳某塑胶制品厂"),
        Column(
            "partner_type",
            "类型",
            kind="enum",
            choices=("supplier", "logistics", "service", "platform", "other"),
            default="supplier",
            example="supplier",
        ),
        Column("country", "国家", example="CN"),
        Column("currency", "结算币种", default="USD", example="USD"),
        Column("settlement_days", "账期天数", kind="int", default=30, example="30"),
        Column("tax_no", "纳税识别号"),
        Column("contact", "联系人"),
        Column("note", "备注"),
    ),
)

LISTINGS = ImportSpec(
    kind="listings",
    label="商品与刊登",
    key=("sku", "store_name"),
    note="sku + store_name 是唯一键。price 是当前售价，不是历史均价；status 默认 draft。",
    columns=(
        Column("sku", "SKU", required=True, example="SKU-A"),
        Column("store_name", "店铺", required=True, example="US-Store-01"),
        Column("marketplace", "站点", default="US", example="US"),
        Column("msku", "MSKU"),
        Column("asin", "ASIN"),
        Column("title_en", "英文标题"),
        Column("price", "售价", kind="decimal", default=Decimal("0"), example="19.99"),
        Column("currency", "币种", default="USD", example="USD"),
        Column(
            "status",
            "状态",
            kind="enum",
            choices=("draft", "live", "paused", "delisted"),
            default="draft",
            example="live",
        ),
    ),
)

OPENING_STOCK = ImportSpec(
    kind="opening_stock",
    label="期初库存",
    key=("batch_no",),
    note=(
        "按批次导入，不是主数据。四列数量之和 = 该批次期初总量，必须大于 0；"
        "first_received_at 决定库龄，填错会让这批货凭空变老或变新。"
        "批次号已存在时整行报错——期初不覆盖已有批次，改数量请走盘点差异。"
    ),
    columns=(
        Column("batch_no", "批次号", required=True, example="OP-2026-0001"),
        Column("sku", "SKU", required=True, example="SKU-A"),
        Column("warehouse_code", "仓库", required=True, example="US-WH1"),
        Column("first_received_at", "首次入库日期", required=True, kind="date", example="2026-09-01"),
        Column("qty_available", "可售数量", kind="int", default=0, example="300"),
        Column("qty_reserved", "预留数量", kind="int", default=0, example="20"),
        Column("qty_frozen", "冻结数量", kind="int", default=0, example="0"),
        Column("qty_unsellable", "不可售数量", kind="int", default=0, example="5"),
        Column("unit_cost", "单位成本", kind="decimal", default=Decimal("0"), example="12.50"),
        Column("currency", "币种", default="USD", example="USD"),
        Column("supplier_code", "供应商编码"),
        Column("bin_code", "库位"),
        Column(
            "quality_status",
            "质量状态",
            kind="enum",
            choices=("good", "damaged"),
            default="good",
            example="good",
        ),
    ),
)

SPECS: tuple[ImportSpec, ...] = (PARTNERS, LISTINGS, OPENING_STOCK)
SPEC_BY_KIND: dict[str, ImportSpec] = {spec.kind: spec for spec in SPECS}


class RowError(Exception):
    def __init__(self, column: str, reason: str) -> None:
        super().__init__(reason)
        self.column = column
        self.reason = reason


def _cast(column: Column, raw: str) -> Any:
    value = (raw or "").strip()
    if not value:
        if column.required:
            raise RowError(column.name, "必填为空")
        return column.default if column.default is not None else None
    if column.kind == "int":
        try:
            return int(value.replace(",", ""))
        except ValueError:
            raise RowError(column.name, f"不是整数：{value}") from None
    if column.kind == "decimal":
        try:
            return Decimal(value.replace(",", "").replace("$", ""))
        except InvalidOperation:
            raise RowError(column.name, f"不是金额：{value}") from None
    if column.kind == "date":
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise RowError(column.name, f"日期需为 YYYY-MM-DD：{value}") from None
    if column.kind == "enum" and value not in column.choices:
        raise RowError(column.name, f"取值必须是 {', '.join(column.choices)} 之一：{value}")
    # 长度按列宽兜底，避免到数据库才报错
    return value[:200]


def decode_csv(content: bytes) -> str:
    """解码上传的 CSV。

    必须容忍 UTF-8 BOM：Excel「另存为 CSV」默认带 BOM，
    不剥掉的话第一列表头会变成 `\\ufeffcode`，用户看到的现象是
    "表头明明对，却提示缺少 code 列"——这类问题排查成本极高。
    """
    for encoding in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise RowError("(文件)", "无法识别编码，请另存为 UTF-8 CSV")


@dataclass
class ParseResult:
    kind: str
    total: int
    rows: list[dict[str, Any]]
    errors: list[dict[str, Any]]
    truncated: bool = False

    @property
    def valid(self) -> int:
        return len(self.rows)

    @property
    def invalid(self) -> int:
        return self.total - len(self.rows)

    def summary(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "total": self.total,
            "valid": self.valid,
            "invalid": self.invalid,
            "errors_truncated": self.truncated,
        }


def parse(spec: ImportSpec, content: bytes) -> ParseResult:
    import csv
    import io

    text = decode_csv(content)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise RowError("(文件)", "文件为空或没有表头")

    headers = {(name or "").strip() for name in reader.fieldnames}
    missing = [col.name for col in spec.columns if col.required and col.name not in headers]
    if missing:
        raise RowError("(表头)", f"缺少必需列：{', '.join(missing)}；实际表头：{', '.join(sorted(headers))}")

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    total = 0
    seen: set[tuple] = set()

    for index, raw in enumerate(reader, start=2):  # 第 1 行是表头
        if not any((value or "").strip() for value in raw.values()):
            continue  # 跳过空行（Excel 常在末尾留一行）
        total += 1
        if total > MAX_ROWS:
            raise RowError("(文件)", f"单次最多 {MAX_ROWS} 行，请拆分文件")
        record: dict[str, Any] = {}
        row_failed = False
        for column in spec.columns:
            try:
                record[column.name] = _cast(column, raw.get(column.name, ""))
            except RowError as exc:
                if len(errors) < MAX_ERRORS:
                    errors.append(
                        {"row": index, "column": exc.column, "value": (raw.get(exc.column) or "")[:40], "reason": exc.reason}
                    )
                row_failed = True
        if row_failed:
            continue
        key = tuple(record.get(name) for name in spec.key)
        if key in seen:
            if len(errors) < MAX_ERRORS:
                errors.append(
                    {"row": index, "column": " / ".join(spec.key), "value": str(key), "reason": "文件内重复，已跳过"}
                )
            continue
        seen.add(key)
        rows.append(record)

    return ParseResult(kind=spec.kind, total=total, rows=rows, errors=errors, truncated=len(errors) >= MAX_ERRORS)
