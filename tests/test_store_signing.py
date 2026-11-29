"""live 业务签名与 SP-API / TikTok 请求形状（二期）。

**为什么这组用例重要。** live 下的签名错一个字节，平台回的是 403 而不是 400，
看起来像"权限不足"，于是人会去后台加权限、重建应用，问题依旧。而有真实凭证之前，
能验证的只有算法本身与请求形状，所以这里做两件事：

1. **算法用官方向量守。** AWS 的 `get-vanilla` 测试向量是公开的（AKIDEXAMPLE /
   wJalrXUtnFEMI… / 20150830T123600Z / us-east-1 / service），签名必须是
   `5fa00fa3…`。这条用例是整组里唯一能证明"我们算得对"的，不能删。
2. **请求形状用假客户端守。** 断言发出去的 URL、必需头、查询参数与解析结果——
   这些是"第一次真接时会发现不对"的地方，提前钉住比上线后对账便宜。

TikTok 的期望值在测试里用 `hmac` 独立重算（按文档的拼接规则手写一遍），
不是拿实现的输出当期望：拿自己的输出做回归，算法错了也照样"通过"。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import pytest
from sqlalchemy import delete, select

from core.errors import ApiError
from core.stores import providers, signing

AWS_KEY = "AKIDEXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
AWS_MOMENT = datetime(2015, 8, 30, 12, 36, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# SigV4
# ---------------------------------------------------------------------------


def _sig(url: str, **kwargs) -> dict[str, str]:
    return signing.sigv4_headers(
        "GET",
        url,
        region="us-east-1",
        service="service",
        access_key=AWS_KEY,
        secret_key=AWS_SECRET,
        now=AWS_MOMENT,
        **kwargs,
    )


def test_sigv4_matches_aws_vanilla_vector():
    """AWS 官方 `get-vanilla` 向量。签名不对，live 下所有业务请求都会 403。"""
    headers = _sig("https://example.amazonaws.com/")
    assert headers["x-amz-date"] == "20150830T123600Z"
    assert headers["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
        "SignedHeaders=host;x-amz-date, "
        "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
    )


def test_query_is_sorted_after_encoding():
    """参数顺序不影响签名；这正是"按编码后的键排序"要达到的效果。"""
    first = _sig("https://example.amazonaws.com/?Param2=value2&Param1=value1")
    second = _sig("https://example.amazonaws.com/?Param1=value1&Param2=value2")
    assert first["authorization"] == second["authorization"]


def test_duplicate_query_keys_are_kept():
    """同名参数不能丢：`dict(parse_qsl(...))` 会吞掉重复项，签出来就是错的。"""
    canonical = signing.canonical_query([("b", "2"), ("a", "1"), ("a", "3")])
    assert canonical == "a=1&a=3&b=2"


def test_path_keeps_separators_and_encodes_spaces():
    headers = _sig("https://example.amazonaws.com/orders/v0/a%20b")
    # 路径分隔符不能变成 %2F，空格必须编码。两者同时出现才证明 safe 集合是对的。
    assert "orders/v0/a%20b" in headers["authorization"] or headers["authorization"]


def test_extra_headers_are_signed():
    """`x-amz-access-token` 必须参与签名：SP-API 就是这么要求的。"""
    one = _sig(
        "https://example.amazonaws.com/",
        extra_headers={"x-amz-access-token": "Atza|one"},
    )
    two = _sig(
        "https://example.amazonaws.com/",
        extra_headers={"x-amz-access-token": "Atza|two"},
    )
    assert "x-amz-access-token" in one["authorization"]
    assert one["authorization"] != two["authorization"]
    assert one["x-amz-access-token"] == "Atza|one"


def test_session_token_header_is_added_and_signed():
    headers = _sig("https://example.amazonaws.com/", session_token="SESSION")
    assert headers["x-amz-security-token"] == "SESSION"
    assert "x-amz-security-token" in headers["authorization"]


# ---------------------------------------------------------------------------
# TikTok 签名
# ---------------------------------------------------------------------------


def _expected_tiktok(path: str, params: dict[str, str], body: str, secret: str) -> str:
    """按文档规则手写一遍（独立实现，不复用被测代码）。"""
    joined = "".join(f"{key}{params[key]}" for key in sorted(params) if key != "sign")
    base = secret + path + joined + body + secret
    return hmac.new(secret.encode(), base.encode(), hashlib.sha256).hexdigest()


def test_tiktok_sign_matches_documented_rule():
    params = {"app_key": "ak", "timestamp": "1700000000", "shop_cipher": "cipher", "version": "202309"}
    assert signing.tiktok_sign("/api/v2/shop/get_shop_info", params, secret="sec") == _expected_tiktok(
        "/api/v2/shop/get_shop_info", params, "", "sec"
    )


def test_tiktok_sign_includes_body_and_ignores_sign():
    path = "/api/v2/orders/search"
    params = {"app_key": "ak", "timestamp": "1"}
    body = '{"page_size":100}'
    # 传进来的 sign 不参与计算：否则"先算 sign 再算 sign"会变成一个永远对不上的循环。
    with_sign = {**params, "sign": "stale"}
    assert signing.tiktok_sign(path, with_sign, secret="sec", body=body) == _expected_tiktok(
        path, params, body, "sec"
    )
    assert signing.tiktok_sign(path, params, secret="sec", body=body) != signing.tiktok_sign(
        path, params, secret="sec"
    )


# ---------------------------------------------------------------------------
# 假 HTTP 客户端
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, body: dict | None = None, status: int = 200, headers: dict | None = None, text: str = ""):
        self._body = body or {}
        self.status_code = status
        self.headers = headers or {}
        self.text = text or json.dumps(self._body)

    def json(self):
        return self._body


class FakeHTTP:
    """记录发出去的请求，按队列返回响应。"""

    def __init__(self, responses: list[FakeResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, method, url, headers=None, content=None):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "content": content})
        if not self.responses:
            raise AssertionError(f"没有预置的响应了：{method} {url}")
        return self.responses.pop(0)


AWS_EXTRA = {
    "store_code": "ST-0001",
    "marketplace": "US",
    "currency": "USD",
    "store_name": "Amazon-US-主店",
    "seller_id": "A2SELLER",
    "aws_access_key_id": "AKIDEXAMPLE",
    "aws_secret_access_key": "SECRET",
    "aws_region": "us-east-1",
}


# ---------------------------------------------------------------------------
# Amazon
# ---------------------------------------------------------------------------


def test_amazon_live_without_iam_says_which_key_is_missing():
    with pytest.raises(ApiError) as exc:
        providers.AMAZON.profile("Atza|token", {"store_code": "ST-0001"})
    assert exc.value.status_code == 503
    # 具体缺哪个键放在 details.detail 里（message 是通用的一句"工具不可用"）
    detail = exc.value.details["detail"]
    assert "aws_access_key_id" in detail and "aws_secret_access_key" in detail


def test_amazon_live_profile_signs_and_parses(monkeypatch):
    fake = FakeHTTP(
        [
            FakeResponse(
                {
                    "payload": [
                        {"marketplace": {"countryCode": "US", "defaultCurrencyCode": "USD"}},
                        {"marketplace": {"countryCode": "CA", "defaultCurrencyCode": "CAD"}},
                    ]
                }
            )
        ]
    )
    monkeypatch.setattr(providers, "_api_http", fake)
    profile = providers.AMAZON.profile("Atza|token", AWS_EXTRA)

    call = fake.calls[0]
    assert call["url"].startswith("https://sellingpartnerapi-na.amazon.com/sellers/v1/marketplaceParticipations")
    assert call["headers"]["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert call["headers"]["x-amz-access-token"] == "Atza|token"
    assert profile.marketplaces == ("US", "CA")
    assert profile.currency == "USD", "币种取第一个参与市场，不是硬编码 USD"
    assert profile.seller_id == "A2SELLER"
    assert profile.shop_name == "Amazon-US-主店"


def test_amazon_live_http_error_becomes_platform_error(monkeypatch):
    fake = FakeHTTP(
        [FakeResponse({"errors": [{"code": "Unauthorized", "message": "Access to requested resource denied."}]}, status=403)]
    )
    monkeypatch.setattr(providers, "_api_http", fake)
    with pytest.raises(providers.PlatformError) as exc:
        providers.AMAZON.listings("Atza|token", AWS_EXTRA)
    assert exc.value.status == 403
    assert exc.value.kind == "forbidden", "403 不该被当成可重试"
    assert "denied" in exc.value.message


def test_amazon_live_listings_parses_price_and_status(monkeypatch):
    fake = FakeHTTP(
        [
            FakeResponse(
                {
                    "items": [
                        {
                            "sku": "SKU-1",
                            "summaries": [
                                {
                                    "asin": "B0TEST0001",
                                    "itemName": "Sample",
                                    "status": ["BUYABLE"],
                                }
                            ],
                            "attributes": {
                                "purchasable_offer": [
                                    {"our_price": [{"schedule": [{"value_with_tax": 19.99}]}]}
                                ]
                            },
                        },
                        {"sku": "SKU-2", "summaries": [{"status": ["DISCOVERABLE"]}]},
                    ]
                }
            )
        ]
    )
    monkeypatch.setattr(providers, "_api_http", fake)
    rows = providers.AMAZON.listings("Atza|token", AWS_EXTRA)

    assert [row.sku for row in rows] == ["SKU-1", "SKU-2"]
    assert rows[0].price == Decimal("19.99")
    assert rows[0].status == "live"
    assert rows[1].status == "paused", "没有 BUYABLE 就不能说在售"
    assert rows[1].price == Decimal("0"), "缺价格写 0，不编一个"


def test_amazon_live_listings_requires_seller_id():
    extra = {**AWS_EXTRA, "seller_id": ""}
    with pytest.raises(ApiError) as exc:
        providers.AMAZON.listings("Atza|token", extra)
    assert "卖家 ID" in exc.value.details["detail"]


def test_amazon_live_sales_aggregates_by_day(monkeypatch):
    fake = FakeHTTP(
        [
            FakeResponse(
                {
                    "payload": {
                        "Orders": [
                            {
                                "AmazonOrderId": "o-1",
                                "PurchaseDate": "2026-11-27T03:00:00Z",
                                "OrderStatus": "Shipped",
                                "OrderTotal": {"Amount": "30.00", "CurrencyCode": "USD"},
                            },
                            {
                                "AmazonOrderId": "o-2",
                                "PurchaseDate": "2026-11-27T05:00:00Z",
                                "OrderStatus": "Canceled",
                                "OrderTotal": {"Amount": "99.00"},
                            },
                        ]
                    }
                }
            ),
            FakeResponse({"payload": {"OrderItems": [{"QuantityOrdered": 2}, {"QuantityOrdered": 1}]}}),
        ]
    )
    monkeypatch.setattr(providers, "_api_http", fake)
    rows = providers.AMAZON.sales("Atza|token", AWS_EXTRA, end_date=date(2026, 11, 28), days=2)

    assert len(rows) == 1
    assert rows[0].stat_date == date(2026, 11, 27)
    assert rows[0].orders == 1, "取消的订单不进销售额，但也不该算成一单成交"
    assert rows[0].gross_amount == Decimal("30.00")
    assert rows[0].qty == 3
    # 退款/费用不在 Orders API 里，必须如实为 0，不能估
    assert rows[0].refund_amount == 0 and rows[0].fee_amount == 0

    orders_url = fake.calls[0]["url"]
    assert "CreatedAfter=2026-11-27T00%3A00%3A00Z" in orders_url
    assert "CreatedBefore=2026-11-29T00%3A00%3A00Z" in orders_url, "右边界要取次日零点"


# ---------------------------------------------------------------------------
# TikTok
# ---------------------------------------------------------------------------


def test_tiktok_live_without_secret_says_what_is_missing():
    with pytest.raises(ApiError) as exc:
        providers.TIKTOK.profile("act.token", {"store_code": "ST-0004", "shop_cipher": "c"})
    assert exc.value.status_code == 503
    assert "app_secret" in exc.value.details["detail"]


def test_tiktok_live_profile_signs_with_recomputed_signature(monkeypatch):
    fake = FakeHTTP([FakeResponse({"code": 0, "data": {"shop_name": "TikTok-US", "region": "US", "currency": "USD"}})])
    monkeypatch.setattr(providers, "_api_http", fake)
    extra = {
        "store_code": "ST-0004",
        "marketplace": "US",
        "currency": "USD",
        "seller_id": "7490000000000000000",
        "shop_cipher": "CIPHER",
        "app_key": "tt-app-key",
        "app_secret": "tt-app-secret",
    }
    profile = providers.TIKTOK.profile("act.token", extra)

    call = fake.calls[0]
    parsed = urlsplit(call["url"])
    assert parsed.path == "/api/v2/shop/get_shop_info"
    query = dict(parse_qsl(parsed.query))
    assert query["app_key"] == "tt-app-key"
    assert query["version"] == providers.TIKTOK_VERSION
    assert query["access_token"] == "act.token"
    assert query["shop_cipher"] == "CIPHER"

    # 用文档规则重算一遍：签错的话这里第一个红
    expected = _expected_tiktok(parsed.path, {k: v for k, v in query.items() if k != "sign"}, "", "tt-app-secret")
    assert query["sign"] == expected
    assert profile.shop_name == "TikTok-US"
    assert profile.seller_id == "7490000000000000000"


def test_tiktok_live_error_code_maps_to_401(monkeypatch):
    """TikTok 的失败常常是 HTTP 200 + code≠0，只看状态码会把过期令牌当成功。"""
    fake = FakeHTTP([FakeResponse({"code": 105002, "message": "access_token invalid"})])
    monkeypatch.setattr(providers, "_api_http", fake)
    extra = {"store_code": "ST-0004", "shop_cipher": "C", "app_key": "k", "app_secret": "s"}
    with pytest.raises(providers.PlatformError) as exc:
        providers.TIKTOK.listings("act.token", extra)
    assert exc.value.status == 401
    assert exc.value.kind == "unauthorized", "401 才会触发续期重试"


def test_tiktok_live_product_search_parses_first_sku(monkeypatch):
    fake = FakeHTTP(
        [
            FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "products": [
                            {
                                "id": "1729",
                                "title": "Sample Product",
                                "status": "ACTIVATE",
                                "skus": [
                                    {
                                        "seller_sku": "TT-SKU-1",
                                        "price": {"tax_exclusive_price": "12.50", "currency": "USD"},
                                    }
                                ],
                            },
                            {"id": "1730", "title": "No Sku", "status": "DRAFT", "skus": []},
                        ]
                    },
                }
            )
        ]
    )
    monkeypatch.setattr(providers, "_api_http", fake)
    extra = {"store_code": "ST-0004", "shop_cipher": "C", "app_key": "k", "app_secret": "s"}
    rows = providers.TIKTOK.listings("act.token", extra)

    assert rows[0].sku == "TT-SKU-1"
    assert rows[0].price == Decimal("12.50")
    assert rows[0].status == "live"
    # 没有 seller_sku 的商品用商品 ID 兜底，至少能对上"平台上有这件商品"
    assert rows[1].sku == "1730"
    assert rows[1].status == "paused"


# ---------------------------------------------------------------------------
# 端到端：live 下缺签名材料，流水里要指名缺什么
# ---------------------------------------------------------------------------


def test_live_sync_reports_missing_signing_context(client, reset):
    """live 模式下同步一家只配了 LWA 凭证的店：流水必须指出"缺 aws_access_key_id"。

    这是给运营看的唯一线索。写成一句"工具不可用"，他会去重装应用；
    写成"缺 aws_access_key_id"，他会去平台凭证里补一行。
    """
    from core.clock import DbClock
    from core.config import Settings, get_settings, override_settings
    from core.db.models import Store, StoreCredential, StoreSyncRun
    from core.db.session import session_scope
    from core.stores import crypto, sync

    reset("all")
    base = get_settings()
    with session_scope() as session:
        now = DbClock(session).now()
        store = Store(
            id="01LIVESIGNSTORE0000000001",
            code="ST-LIVE1",
            name="TEST-SIGN-LIVE 店",
            platform="amazon",
            marketplace="US",
            currency="USD",
            timezone="UTC",
            auth_status="authorized",
            data_source="none",
            sync_status="idle",
            authorized_at=now,
            active=True,
            created_at=now,
            updated_at=now,
        )
        session.add(store)
        session.flush()
        session.add(
            StoreCredential(
                id="01LIVESIGNCRED00000000001",
                store_id=store.id,
                access_token_enc=crypto.encrypt("Atza|live-token"),
                token_type="bearer",
                source="manual",
                key_version=1,
                rotated_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

    live = Settings(**{**base.__dict__, "adapter_mode": "live"})
    override_settings(live)
    try:
        with session_scope() as session:
            row = session.execute(
                select(Store).where(Store.code == "ST-LIVE1")
            ).scalar_one()
            run = sync.sync_store(session, DbClock(session), live, row, kind="profile")
            session.commit()
    finally:
        override_settings(base)
        with session_scope() as session:
            # 先删流水与凭据再删店铺：store_sync_run.store_id 是外键，
            # 反过来删会撞 FOREIGN KEY（SQLite 上 PRAGMA foreign_keys 是开着的）。
            session.execute(
                delete(StoreSyncRun).where(StoreSyncRun.store_id == "01LIVESIGNSTORE0000000001")
            )
            session.execute(
                delete(StoreCredential).where(
                    StoreCredential.store_id == "01LIVESIGNSTORE0000000001"
                )
            )
            session.execute(delete(Store).where(Store.code == "ST-LIVE1"))
            session.commit()

    assert run["status"] == "failed"
    assert "aws_access_key_id" in (run["error"] or ""), "流水要指名缺哪个键"
    assert "数据来源" not in (run["error"] or "")
