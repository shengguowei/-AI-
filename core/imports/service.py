"""把校验通过的行写进库（upsert）。

只更新「文件里带了值的列」：CSV 里留空的单元格含义是"这列不动"，
而不是"把它清空"。把空值当清空处理过一次之后，没人再敢用导入功能——
因为导一次就把手工维护的联系人、备注全抹了。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import FinPartner, Listing
from core.db.sequence import format_code, next_value
from core.ids import ulid
from core.imports.importer import ImportSpec

MODELS = {"partners": FinPartner, "listings": Listing}


def _now(clock) -> datetime:
    value = clock.now() if clock is not None else datetime.now(UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _build(session: Session, clock, kind: str, row: dict[str, Any]) -> Any:
    now = _now(clock)
    if kind == "partners":
        return FinPartner(
            id=ulid(),
            code=row["code"],
            name=row["name"],
            partner_type=row.get("partner_type") or "supplier",
            country=row.get("country"),
            currency=(row.get("currency") or "USD")[:3],
            settlement_days=int(row.get("settlement_days") or 0),
            tax_no=row.get("tax_no"),
            contact=row.get("contact"),
            note=row.get("note"),
            status="active",
            created_at=now,
        )
    if kind == "listings":
        return Listing(
            id=ulid(),
            listing_no=format_code("LST", next_value(session, "listing"), width=6),
            sku=row["sku"],
            store_name=row["store_name"],
            marketplace=(row.get("marketplace") or "US")[:8],
            msku=row.get("msku"),
            asin=row.get("asin"),
            title_en=row.get("title_en"),
            price=row.get("price") or 0,
            currency=(row.get("currency") or "USD")[:3],
            status=row.get("status") or "draft",
            created_at=now,
        )
    raise ValueError(f"未知的导入类型：{kind}")


def _update(existing: Any, kind: str, row: dict[str, Any]) -> None:
    if kind == "partners":
        fields = ("name", "partner_type", "country", "currency", "settlement_days", "tax_no", "contact", "note")
    elif kind == "listings":
        fields = ("marketplace", "msku", "asin", "title_en", "price", "currency", "status")
    else:
        fields = ()
    for field in fields:
        value = row.get(field)
        if value is None or value == "":
            continue
        setattr(existing, field, value)


def apply_rows(session: Session, clock, spec: ImportSpec, rows: list[dict[str, Any]]) -> dict[str, int]:
    model = MODELS[spec.kind]
    created = 0
    updated = 0
    for row in rows:
        conditions = [getattr(model, key) == row[key] for key in spec.key]
        existing = session.execute(select(model).where(*conditions)).scalar_one_or_none()
        if existing is None:
            session.add(_build(session, clock, spec.kind, row))
            created += 1
        else:
            _update(existing, spec.kind, row)
            updated += 1
    session.flush()
    return {"created": created, "updated": updated}
