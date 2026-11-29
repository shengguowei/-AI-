"""供应商报价比价（PO-09）。

**这张卡要解决的不是排序。**
排序三行代码就写完了。真正的问题是"界面上那个最低价到底是哪一版报价算出来的"——
同一家对同一 SKU 可能同时有多张有效报价（不同起订量阶梯），还可能有一张
看着最便宜、其实上个月底就过期了的。口径不写死在一处、不跟着响应回给前端，
那个"最低价"就是个不可信的数字，采购员迟早会发现一次，然后整页都不敢用了。

因此这里有三条硬约束：
1. **过期报价不参与比较，但不消失。** 它必须单独列回来并标注过期原因，
   否则用户看到"某家 24.10 没进候选"只能猜是界面漏了。
2. **阶梯口径固定。** 取 `min_qty <= 下单量` 的最高档位；报阶梯价的意义就是买得多便宜，
   反过来理解（取最低档）会把 EOQ 建议算贵。
3. **口径随响应返回。** `basis` 块里写明基准日期、基准数量、币种与选取规则原文，
   前端直接显示，不必再回代码里找注释。

货币处理：目前所有演示报价都是 USD，本模块先把"跨币种不比价"这条规则显式写死——
遇到非基准币种的报价，列入 `excluded` 并给出原因，而不是按 1:1 混着比。
（1:1 硬比是最坏的做法：它会给出一个看着合理、实际错误的排序。）
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Supplier, SupplierQuote

# 比价口径的原文。写在这里而不是塞进某个函数的注释里，是为了让接口响应、
# 界面文案、测试用例引用同一个字符串——三者一旦漂移，界面上写的口径就是假的。
BASIS_RULE = (
    "有效报价：valid_from ≤ 基准日 ≤ valid_to（valid_to 为空视为长期有效）；"
    "同一家存在多档阶梯时，取 min_qty ≤ 基准数量的最高档；"
    "过期（valid_to < 基准日）与非基准币种的报价不参与比价，单独列出。"
)


def _money(value: Decimal) -> str:
    return f"{value:.4f}"


def _days(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def collect(session: Session, sku: str, basis_date, basis_qty: int, base_currency: str = "USD") -> dict:
    """挑出资质内的报价候选，并给出「最低价 / 最快交期」两个推荐。

    返回结构里 `candidates` 是参与比较的报价，`expired` / `excluded` / `below_min`
    是被排除的三类——每类都带 reason，界面上必须让用户看见为什么排除。
    """
    rows = session.execute(
        select(SupplierQuote, Supplier)
        .join(Supplier, Supplier.id == SupplierQuote.supplier_id)
        .where(SupplierQuote.sku == sku)
        .order_by(SupplierQuote.valid_from.desc(), SupplierQuote.min_qty.desc(), SupplierQuote.id.desc())
    ).all()

    candidates: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    below_min: list[dict[str, Any]] = []

    for quote, supplier in rows:
        # 报价单承诺的交期优先于档案里的历史均值：签约时的承诺比过去的表现更硬，
        # 但如果这张报价单没写交期，只能退回历史均值——此时必须标注来源，
        # 否则用户会以为这也是承诺值。
        leadtime = quote.leadtime_days if quote.leadtime_days is not None else supplier.leadtime_days_mean
        leadtime_source = "quote" if quote.leadtime_days is not None else ("supplier_profile" if supplier.leadtime_days_mean else None)
        base = {
            "quote_no": quote.quote_no,
            "supplier_code": supplier.code,
            "supplier_name": supplier.name,
            "currency": quote.currency,
            "unit_price": _money(quote.unit_price),
            "min_qty": int(quote.min_qty),
            "tier_note": None if int(quote.min_qty) == 0 else f"起订 {int(quote.min_qty)} 件起享此价",
            "leadtime_days": _days(leadtime),
            "leadtime_source": leadtime_source,
            "on_time_rate": float(supplier.on_time_rate) if supplier.on_time_rate is not None else None,
            "valid_from": quote.valid_from.isoformat(),
            "valid_to": quote.valid_to.isoformat() if quote.valid_to else None,
            "source": quote.source,
        }
        if quote.currency != base_currency:
            base["reason"] = f"报价币种 {quote.currency} 非基准币种 {base_currency}，未折算前不参与比价"
            excluded.append(base)
            continue
        if quote.valid_from > basis_date:
            base["reason"] = f"报价未生效（{quote.valid_from.isoformat()} 起）"
            excluded.append(base)
            continue
        if quote.valid_to is not None and quote.valid_to < basis_date:
            base["reason"] = f"报价已于 {quote.valid_to.isoformat()} 过期，不参与比价"
            expired.append(base)
            continue
        if int(quote.min_qty) > basis_qty:
            base["reason"] = f"起订量 {int(quote.min_qty)} 件高于本次基准数量 {basis_qty} 件"
            below_min.append(base)
            continue
        candidates.append(base)

    # 同一家只留最高的一档符合条件阶梯：多家报价要横向比，自家两档纵相比没有意义，
    # 留两档会让"最低价"可能指向同一家的低档大单量，用户按它下单发现量不够就尴尬了。
    best_per_supplier: dict[str, dict[str, Any]] = {}
    for item in candidates:
        current = best_per_supplier.get(item["supplier_code"])
        if current is None or int(item["min_qty"]) > int(current["min_qty"]):
            best_per_supplier[item["supplier_code"]] = item
    candidates = sorted(best_per_supplier.values(), key=lambda row: Decimal(row["unit_price"]))

    best_price = candidates[0] if candidates else None
    by_leadtime = [row for row in candidates if row["leadtime_days"] is not None]
    # 并列时先比价格再比准时率：结果必须可复现，不能因为数据库返回顺序不同就换推荐。
    best_leadtime = None
    if by_leadtime:
        best_leadtime = sorted(
            by_leadtime,
            key=lambda row: (row["leadtime_days"], Decimal(row["unit_price"]), -(row["on_time_rate"] or 0)),
        )[0]

    return {
        "sku": sku,
        "basis": {
            "as_of": basis_date.isoformat(),
            "qty": basis_qty,
            "currency": base_currency,
            "rule": BASIS_RULE,
        },
        "candidates": candidates,
        "expired": expired,
        "excluded": excluded,
        "below_min": below_min,
        "best_price": best_price,
        "best_leadtime": best_leadtime,
        "comparable": len(candidates) >= 2,
        "tradeoff": _tradeoff(best_price, best_leadtime, basis_qty),
    }


def _tradeoff(best_price: dict | None, best_leadtime: dict | None, basis_qty: int) -> str | None:
    """把「便宜多少 / 晚几天 / 准时率差多少」写成一句人话。

    只有两个候选不同时才写：同一家既是最低价又最快，写"取舍"是废话。
    """
    if not best_price or not best_leadtime:
        return None
    if best_price["quote_no"] == best_leadtime["quote_no"]:
        return f"{best_price['supplier_name']} 同时是报价最低与到货最快的选择，无需取舍"

    price_gap = Decimal(best_leadtime["unit_price"]) - Decimal(best_price["unit_price"])
    total_gap = price_gap * basis_qty
    days_gap = (best_price["leadtime_days"] or 0) - (best_leadtime["leadtime_days"] or 0)
    cheap = best_price["supplier_name"]
    fast = best_leadtime["supplier_name"]
    parts: list[str] = [
        # 开头已经写了「选 {cheap}」，句内不再重复供应商名，
        # 否则读起来是"选 A：A 单价低…"这种结巴句
        f"单价低 {abs(price_gap):.2f}，按 {basis_qty} 件合计省 {abs(total_gap):,.2f}",
        f"但到货晚 {days_gap:.0f} 天" if days_gap > 0 else "且交期不劣于另一家",
    ]
    if best_price["on_time_rate"] is not None and best_leadtime["on_time_rate"] is not None:
        cheap_rate = best_price["on_time_rate"]
        fast_rate = best_leadtime["on_time_rate"]
        # 准点率必须给出方向词。只并列两个百分数，读者既可能理解成"便宜的更差"
        # 也可能理解成"便宜的更好"——而便宜的那家更准时恰恰是最常见的情形，
        # 这时候写错方向等于让人放弃一个更优的选择。
        ratio = f"{cheap_rate:.0%} vs {fast_rate:.0%}"
        verdict = "准点率更高" if cheap_rate > fast_rate else ("准点率更低" if cheap_rate < fast_rate else "准点率持平")
        parts.append(f"准点率{verdict.replace('更高', '反而更高').replace('更低', '略低')}（{ratio}）")
    return f"选 {cheap}：{'，'.join(parts)}；要快就得选 {fast}，代价相反"


def resolve_price(session: Session, sku: str, qty: int, quote_no: str | None, basis_date):
    """下单时确定单价：给了 `quote_no` 就严格按这张报价，拿不到就返回 None 由上层兜底。

    四类不合格情况一律当"没给"，而不是报错或悄悄改用别的价格：
    SKU 不符 / 已过期 / 未生效 / 起订量高于本次下单量。
    报价单金额直接进入采购单与后续结算，宁可退回旧的批次成本，也不能用一个
    供应商并不承认的价格下单。
    """
    if not quote_no:
        return None
    quote = session.execute(select(SupplierQuote).where(SupplierQuote.quote_no == quote_no)).scalar_one_or_none()
    if quote is None:
        return None
    # quote_no 全局唯一，"这张报价不属于这个 SKU" 是调用方搞错了对象
    if quote.sku != sku:
        return None
    # 过期报价不能用来下单：它会让采购单的金额低于任何供应商实际愿接的价格
    if quote.valid_to is not None and quote.valid_to < basis_date:
        return None
    if int(quote.min_qty) > qty:
        return None
    if quote.valid_from > basis_date:
        return None
    return quote
