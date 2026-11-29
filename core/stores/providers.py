"""平台适配：把「验证凭证」「换令牌」「续期」「取店铺数据」收敛到三个实现。

**为什么验证要真打平台端点。** 平台没有"检查这对凭证"的接口，只能借令牌端点的
错误码反推。以 Amazon LWA 为例，拿一个固定假 code 去换令牌：

- 返回 `invalid_grant` → 应用身份被认可（码是假的，这是预期结果），**这就是验证通过**；
- 返回 `invalid_client` → 应用身份不对；
- 连不上 / 5xx → 既不是对也不是错，单列一档。

判别必须写在这里并注释清楚。半年后有人看到"验证成功却返回 invalid_grant"，
会以为是 bug 顺手"修"掉——那才是真正的故障。

**取数与签名。** 三条链路在 live 下的门槛不同：

- 换令牌 / 续期：标准 OAuth，**不需要业务签名**，拿 client_id + secret 就能跑；
- 取店铺资料 / Listing / 订单：需要业务签名。Amazon 是 AWS SigV4
  （AWS IAM 凭证），TikTok 是参数 HMAC-SHA256（app_secret）。签名算法在
  `core/stores/signing.py`，用 AWS 官方测试向量守着；
- 签名所需的材料放在**平台凭证的 `extra`** 里（一个平台配一次，所有店铺共用），
  由 `sync.call_extra()` 与店铺上下文合并后传进来。缺哪一份就 503 并列出缺的键名，
  **绝不回落到编造的数据**：那会让页面显示"平台同步"，而数字是假的。

live 下这三条业务接口的形状按官方文档实现（SP-API 2021-08-01 Listings /
v0 Orders，TikTok Shop 202309），但**没有真实凭证跑通过**。这是刻意的诚实：
代码里每个解析函数都对缺字段做了兜底，第一次真接时应当拿一家的数据做一次对账，
而不是相信"应该对"。沙箱下整条链路（验证 → 令牌 → 续期 → 资料 / Listing /
近 30 天日汇总）是通的，测试与演示都走这条路。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlencode

from core.errors import invalid_argument, tool_unavailable
from core.stores import signing

# 探针超时。10 秒是"够慢网络回一次包、又不至于让运营以为页面卡死"的折中；
# 短于 5 秒会把跨境线路的正常抖动判成不可达。
PROBE_TIMEOUT_SECONDS = 10.0

# 假授权码。**故意用一个一眼能看出是人造的值**：它会进平台日志，
# 被运维看到时应该立刻明白"这是一次凭证自检"，而不是某个用户真的授权失败。
PROBE_CODE = "WH-CREDENTIAL-PROBE"

# Amazon LWA 的错误码里，只有这两个明确指向"应用身份不成立"。
# 其余（含 `invalid_request`）都归到"平台说了别的话"，原样回传让人自己看。
AMAZON_BAD_CLIENT = frozenset({"invalid_client", "unauthorized_client"})

# TikTok Shop 的错误码随版本变过两次，所以代码表之外还有一层 message 关键词兜底：
# 只信 code，会在平台静默改码时把"凭证有效"判成"凭证错误"，然后运营去重置一份
# 其实没问题的 secret。宁可多回一档"平台返回了未识别的错误码，请人工确认"。
TIKTOK_AUTH_CODE_ERRORS = frozenset({"105002", "105004"})
TIKTOK_APP_ERRORS = frozenset({"105001", "10002", "10005", "10006"})

SANDBOX_TOKEN = re.compile(r"^sbx_[A-Za-z0-9_-]{8,}$")
# 沙箱授权码前缀。真实平台给的码没有这个形状，所以它同时充当"这是沙箱流程"的标记：
# 拿一个真实平台的码打沙箱适配器，会立刻被拒，而不是伪造出一个能用的令牌。
SANDBOX_CODE = re.compile(r"^sbx_code_[A-Za-z0-9_-]{8,}$")

# 沙箱故障注入：令牌里带这些词就按对应档位失败。**用关键词而不是随机失败**，
# 因为随机失败会让"重试逻辑到底走没走到"变成一个要靠运气回答的问题。
# 这几个词只在沙箱里生效，真实平台发的令牌不会长成这样。
SANDBOX_FAILURES: tuple[tuple[str, int, str], ...] = (
    ("expired", 401, "token_expired"),
    ("forbidden", 403, "insufficient_scope"),
    ("ratelimit", 429, "too_many_requests"),
    ("down", 503, "service_unavailable"),
)

SANDBOX_SCOPES = "sellingpartnerapi::migration,listing:read,orders:read"

# 同步一次拉多少天的渠道日汇总。与 03 方案 §10 一致：只动最近 30 天，
# 更早的区间可能已经关账，重算一次就是改历史报表。
SALES_WINDOW_DAYS = 30

# 业务接口的超时。比验证探针长一倍：拉 100 条订单、逐单取明细时，
# 平台本身的处理时间就超过 10 秒，用探针的超时会把正常请求判成不可达。
API_TIMEOUT_SECONDS = 20.0

# Amazon 站点 → marketplaceId。**必须写全称**：SP-API 只认这串内部 ID，
# 传 "US" 会被当作"未知站点"返回 400，而错误信息里只写 marketplaceIds 不合法。
AMAZON_MARKETPLACE_IDS: dict[str, str] = {
    "US": "ATVPDKIKX0DER",
    "CA": "A2EUQ1WTGCTBG2",
    "UK": "A1F83G8C2ARO7P",
    "DE": "A1PA6795UKMFR9",
    "JP": "A1VC38T7YXB528",
}

# SP-API 按区域分域名。用 AWS region 前缀推导而不是让运维再配一个变量：
# IAM 用户本来就绑在某个 region 上，多一个"域名"配置项只会多一处能配错的地方。
AMAZON_PARTITION_HOSTS: dict[str, str] = {
    "na": "https://sellingpartnerapi-na.amazon.com",
    "eu": "https://sellingpartnerapi-eu.amazon.com",
    "fe": "https://sellingpartnerapi-fe.amazon.com",
}

# 单次同步最多翻几页订单、取几次订单明细。
# 上限存在的意义不是省流量，而是**让"同步跑不完"有一个确定的边界**：
# 一个日销两万单的店，30 天的订单明细是几万次请求，同步会变成一次几小时的阻塞。
# 到上限就停下，宁可少写几天，也不让运营以为"点了没反应"。
AMAZON_MAX_ORDER_PAGES = 10
AMAZON_MAX_ITEM_LOOKUPS = 300

# TikTok Shop Open API 的形状版本。所有业务请求都必须带 `version`，
# 且不同版本字段不同；固定成 202309 是为了让"某天平台改了字段"表现为解析失败，
# 而不是悄悄写进 0。
TIKTOK_HOST = "https://open-api.tiktokglobalshop.com"
TIKTOK_VERSION = "202309"


class PlatformError(Exception):
    """平台返回的 **HTTP 级** 错误。带状态码，因为"哪一档"决定同步怎么处理：

    - `401` 令牌失效 → 先续期再试一次，续不上就置 `expired`；
    - `403` 权限不足 / scope 不够 → 换几次都是 403，重试只浪费时间；
    - `429` 限流 → 等一会儿再试，且尊重 `Retry-After`；
    - `5xx` 平台自己坏了 → 可以重试，但要限量。

    为什么不用 `ApiError`：这类错误是"平台说了什么"，不是"这个请求写错了"。
    混进业务错误码体系后，前端会把一次平台 429 显示成"参数不合法"，运维照着
    改参数，问题当然依旧。同步层负责把它翻译成一句人话放进 `store_sync_run.error`。
    """

    def __init__(
        self,
        status: int,
        code: str = "",
        message: str = "",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message or code or f"HTTP {status}")
        self.status = int(status)
        self.code = code
        self.message = message or code or f"HTTP {status}"
        self.retry_after = retry_after

    @property
    def kind(self) -> str:
        if self.status == 401:
            return "unauthorized"
        if self.status == 403:
            return "forbidden"
        if self.status == 429:
            return "rate_limited"
        if self.status >= 500:
            return "unavailable"
        return "fatal"

    def __str__(self) -> str:  # pragma: no cover - 只用于日志与流水
        return f"{self.status} {self.code}: {self.message}".strip()


@dataclass(frozen=True)
class ListingSnapshot:
    """一条平台侧 Listing 的**事实**快照。

    这里只有平台说了算的字段（SKU、价格、在售状态、ASIN、标题）。
    A+ 图文状态、五点描述状态、库存同步标记属于人维护的判断，
    适配器拿不到、也不该拿——少一个字段，就少一次"同步把人工结论冲掉"的机会。
    """

    sku: str
    price: Decimal
    status: str
    asin: str = ""
    title: str = ""
    currency: str = "USD"
    marketplace: str = ""


@dataclass(frozen=True)
class DailySales:
    """一个店铺某一天在平台侧的销售事实。粒度与 `fin_channel_order` 对齐。"""

    stat_date: date
    orders: int
    qty: int
    gross_amount: Decimal
    refund_amount: Decimal
    fee_amount: Decimal
    ad_amount: Decimal
    currency: str = "USD"



def _origin_of(redirect_uri: str) -> str:
    """从回调地址里取出源（scheme://host[:port]）。

    沙箱同意页与真实平台一样要"从另一个地址跳回来"，所以它必须用源而不是相对路径。
    用回调地址反推而不是再加一个配置项：这两个地址只可能同源，多一个配置项就多一处
    能配错的地方。
    """
    marker = "/api/v1/"
    index = redirect_uri.find(marker)
    return redirect_uri[:index] if index > 0 else redirect_uri.rstrip("/")



@dataclass(frozen=True)
class VerifyOutcome:
    """验证结果。`detail` 已经脱敏，可以直接进库、进页面。"""

    status: str  # ok / invalid / unreachable
    detail: str = ""
    platform_code: str = ""
    latency_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class StoreProfile:
    """授权后能从平台读到的最小事实集。同步只写这些，判断类的字段一概不碰。"""

    seller_id: str
    shop_name: str
    currency: str
    timezone: str
    marketplaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class TokenSet:
    """授权码换回来的令牌组。

    `expires_in` 用秒而不是绝对时间：平台给的就是秒，转换要用业务时钟做，
    放在 provider 里换算会把时钟依赖塞进一个纯适配层。由 `oauth.complete` 换算。
    `refresh_token` 允许为空——手工令牌与部分平台的"永久令牌"没有它，
    那种情况下页面要显示"不会自动续期"。
    """

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None
    token_type: str = "bearer"
    scopes: str | None = None


class Provider(Protocol):
    code: str

    def verify(self, client_id: str, secret: str, extra: dict[str, Any] | None) -> VerifyOutcome: ...

    def profile(self, access_token: str, extra: dict[str, Any] | None) -> StoreProfile: ...

    def listings(
        self, access_token: str, extra: dict[str, Any] | None = None, *, limit: int = 50
    ) -> list[ListingSnapshot]: ...

    def sales(
        self,
        access_token: str,
        extra: dict[str, Any] | None = None,
        *,
        end_date: date,
        days: int = SALES_WINDOW_DAYS,
    ) -> list[DailySales]: ...

    def refresh(
        self,
        refresh_token: str,
        *,
        client_id: str,
        secret: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet: ...

    def exchange(
        self,
        code: str,
        *,
        client_id: str,
        secret: str,
        redirect_uri: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet: ...

    def authorize_url(
        self, *, client_id: str, state: str, redirect_uri: str, extra: dict[str, Any] | None = None
    ) -> str: ...



def _http():  # type: ignore[no-untyped-def]
    """延迟导入 httpx：只有 live 模式的验证才会真的发请求，沙箱路径不该因此多一次导入。"""
    import httpx

    return httpx.Client(timeout=PROBE_TIMEOUT_SECONDS, follow_redirects=False)


def _clip(text: str, size: int = 300) -> str:
    return (text or "").strip()[:size]


def _api_http():  # type: ignore[no-untyped-def]
    """业务请求用的客户端。超时比探针长，见 `API_TIMEOUT_SECONDS`。"""
    import httpx

    return httpx.Client(timeout=API_TIMEOUT_SECONDS, follow_redirects=False)


def _body_of(response) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """读 JSON 响应体。**解析失败返回空字典而不是抛异常**：

    平台在 429/502 时经常回一段 HTML，此时真正的原因是状态码，不是"JSON 不合法"。
    让 JSONDecodeError 冒出去，页面会显示成"系统故障"，而其实是限流。
    """
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


def _decimal(value: Any) -> Decimal:
    """把平台返回的金额转成 Decimal。**不抛异常**：脏值按 0 处理并留在原始字段里。

    用 float 中转而不是 `Decimal(str(value))` 直接转，是为了兼容平台偶尔回
    `12.34` 这种 JSON number——`str(12.34)` 在二进制浮点下可能变成
    `12.339999999999999`，二次量化之后金额就差了 1 分。
    """
    if value is None or value == "":
        return Decimal("0")
    try:
        if isinstance(value, str):
            return Decimal(value.strip())
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _day_of(value: Any) -> date | None:
    """从 `2026-11-28T03:21:00+00:00` / epoch 秒 / `2026-11-28` 里取日期。"""
    if value is None:
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _retry_after(response) -> float | None:  # type: ignore[no-untyped-def]
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return None


class SandboxProvider:
    """本地仿真：按 client_id 前缀分派结果，让三条分支都能被测试覆盖。

    规则刻意做成"看前缀就懂"而不是随机：
    - `bad` 开头 → invalid（平台不认）
    - `slow` 开头 → unreachable（超时）
    - 其余且长度够 → ok

    随机失败会让测试必须重试，而重试恰好会掩盖"某条分支其实从没走到"。
    """

    code = "sandbox"

    @staticmethod
    def _fail_if_marked(token: str) -> None:
        """故障注入。放在每个取数方法的第一行，靠近调用点，别藏在装饰器里。"""
        for marker, status, code in SANDBOX_FAILURES:
            if marker in (token or ""):
                raise PlatformError(status, code, f"沙箱注入：{code}")

    @staticmethod
    def _stable_key(access_token: str, extra: dict[str, Any] | None) -> str:
        """派生仿真数据的种子。

        **优先用 `store_code` 而不是令牌**：令牌会续期、会因重新授权而变化，
        用令牌派生的话，续期一次就会换出一批新 SKU，页面看起来像"平台把商品全换了"。
        店铺编号在两次授权之间是稳定的，正是"同一家店"该有的锚点。
        """
        code = str((extra or {}).get("store_code") or "").strip()
        if code:
            return code
        return hashlib.sha256((access_token or "").encode()).hexdigest()

    def verify(self, client_id: str, secret: str, extra: dict[str, Any] | None = None) -> VerifyOutcome:
        started = time.perf_counter()
        cid = (client_id or "").strip()
        sec = (secret or "").strip()
        if cid.startswith("slow"):
            return VerifyOutcome(
                "unreachable",
                "连接平台超时（10s）——这不代表凭证有错",
                "SANDBOX_TIMEOUT",
                int((time.perf_counter() - started) * 1000),
            )
        if cid.startswith("bad"):
            return VerifyOutcome(
                "invalid", "平台拒绝了这对凭证：invalid_client（沙箱规则：client_id 以 bad 开头）", "invalid_client", 1
            )
        if len(cid) < 8 or len(sec) < 8:
            return VerifyOutcome(
                "invalid", "client_id 与 secret 都至少 8 位（沙箱规则，便于区分填错与填空）", "invalid_request", 1
            )
        return VerifyOutcome("ok", f"沙箱认可该应用身份（{cid[:6]}…）", "sandbox_ok", 1)

    def profile(self, access_token: str, extra: dict[str, Any] | None = None) -> StoreProfile:
        self._fail_if_marked(access_token)
        if not SANDBOX_TOKEN.match(access_token or ""):
            # 用 invalid_argument 而不是 tool_unavailable：粘错令牌是操作问题（400），
            # 系统是好的（503）。混成一个码，前端就没法区分"该改输入"和"该找人修"。
            raise invalid_argument(
                "沙箱令牌格式为 sbx_ 开头 + 至少 8 位（例：sbx_demo1234）",
                field="access_token",
            )
        digest = hashlib.sha256(self._stable_key(access_token, extra).encode()).hexdigest()[:10].upper()
        return StoreProfile(
            seller_id=f"A2SBX{digest}",
            shop_name=f"Sandbox Store {digest[:4]}",
            currency="USD",
            timezone="America/Los_Angeles",
            marketplaces=("US",),
        )

    def listings(
        self, access_token: str, extra: dict[str, Any] | None = None, *, limit: int = 50
    ) -> list[ListingSnapshot]:
        """仿真的在售清单：SKU、价格、状态都由店铺编号派生，因此**两次同步一模一样**。

        数量落在 4–8 之间：只给一条会让"同步了 1 行"看起来像没跑通，
        给三十条又会让新建店铺的列表页瞬间塞满编造数据。
        """
        self._fail_if_marked(access_token)
        key = self._stable_key(access_token, extra)
        digest = hashlib.sha256(key.encode()).hexdigest()
        currency = str((extra or {}).get("currency") or "USD")
        marketplace = str((extra or {}).get("marketplace") or "US")
        count = 4 + int(digest[:2], 16) % 5
        rows: list[ListingSnapshot] = []
        for index in range(min(count, limit)):
            seed = int(digest[index * 4 : index * 4 + 4], 16)
            rows.append(
                ListingSnapshot(
                    sku=f"SBX-{digest[:4].upper()}-{index + 1:02d}",
                    price=Decimal(f"{9.9 + (seed % 4000) / 100:.2f}"),
                    # 每 9 条里有一条是暂停：让"在售 / 暂停"两种状态都在页面上出现过，
                    # 否则同步逻辑里那条状态映射永远不会被肉眼验证。
                    status="paused" if seed % 9 == 0 else "live",
                    asin=f"B0{digest[index * 2 : index * 2 + 8].upper()}",
                    title=f"Sandbox Sample {index + 1}",
                    currency=currency,
                    marketplace=marketplace,
                )
            )
        return rows

    def sales(
        self,
        access_token: str,
        extra: dict[str, Any] | None = None,
        *,
        end_date: date,
        days: int = SALES_WINDOW_DAYS,
    ) -> list[DailySales]:
        """仿真的近 N 天日汇总。**按 (店铺, 日期) 派生**，所以补跑不会让数字漂移。

        金额由件数乘单价算出来，而不是各自随机：否则会造出"退款大于销售额"
        这种在页面上无法解释的组合，看的人第一反应是系统算错了。
        """
        self._fail_if_marked(access_token)
        key = self._stable_key(access_token, extra)
        currency = str((extra or {}).get("currency") or "USD")
        rows: list[DailySales] = []
        for offset in range(max(days, 0)):
            day = end_date - timedelta(days=offset)
            seed = int(hashlib.sha256(f"{key}:{day.isoformat()}".encode()).hexdigest()[:8], 16)
            orders = 6 + seed % 35
            qty = orders + seed % 20
            gross = (Decimal(qty) * Decimal(f"{12 + (seed % 3000) / 100:.2f}")).quantize(Decimal("0.01"))
            refund = (gross * Decimal(seed % 7) / 100).quantize(Decimal("0.01"))
            fee = (gross * Decimal("0.15")).quantize(Decimal("0.01"))
            ad = (gross * Decimal(seed % 5) / 100).quantize(Decimal("0.01"))
            rows.append(
                DailySales(
                    stat_date=day,
                    orders=orders,
                    qty=qty,
                    gross_amount=gross,
                    refund_amount=refund,
                    fee_amount=fee,
                    ad_amount=ad,
                    currency=currency,
                )
            )
        return rows

    def refresh(
        self,
        refresh_token: str,
        *,
        client_id: str,
        secret: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """仿真的续期：换出一个新访问令牌，刷新令牌本身不变（与 Amazon 一致）。

        刷新令牌保持不变是刻意的：这样"续期之后旧 refresh_token 还能用"这件事
        在沙箱里成立，与真实 Amazon 行为相同；TikTok 会轮换刷新令牌，
        那边由 `TokenSet.refresh_token` 带回新值，落库逻辑同一份。
        """
        token = (refresh_token or "").strip()
        if not token.startswith("sbxr_"):
            raise PlatformError(
                400, "invalid_grant", "沙箱刷新令牌格式为 sbxr_ 开头（由授权码换取）"
            )
        digest = hashlib.sha256(f"{token}:refresh".encode()).hexdigest()
        return TokenSet(
            access_token=f"sbx_{digest[:24]}",
            refresh_token=token,
            expires_in=3600,
            token_type="bearer",
            scopes=SANDBOX_SCOPES,
        )

    def authorize_url(
        self, *, client_id: str, state: str, redirect_uri: str, extra: dict[str, Any] | None = None
    ) -> str:
        """沙箱同意页。**挂在本地服务上，但看起来像"另一个站点"**。

        不放进 SPA 路由的原因：那会让人以为授权是我们自己页面上的一个开关，
        点一下就"通过"了。它必须是一次整页跳转到别处、再跳回来。
        """
        return f"{_origin_of(redirect_uri)}/api/v1/stores/oauth/sandbox/authorize?state={state}"

    def exchange(
        self,
        code: str,
        *,
        client_id: str,
        secret: str,
        redirect_uri: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """按码派生令牌：同一个码换出来的令牌相同，重放不会得到"另一个身份"。

        这个性质是刻意的——沙箱里做"回调重放"测试时，如果每次都发新令牌，
        就分不清"重复回调被拦住了"还是"又建了一个身份"。
        """
        if not SANDBOX_CODE.match(code or ""):
            raise invalid_argument(
                "沙箱授权码格式为 sbx_code_ 开头（由沙箱同意页签发）", field="code"
            )
        digest = hashlib.sha256(code.encode()).hexdigest()
        return TokenSet(
            access_token=f"sbx_{digest[:24]}",
            refresh_token=f"sbxr_{digest[24:48]}",
            expires_in=3600,
            token_type="bearer",
            scopes=SANDBOX_SCOPES,
        )



class AmazonProvider:
    """Amazon LWA + Selling Partner API 形状。

    验证用 `grant_type=authorization_code` 打一次换令牌：应用身份不对时平台在第一步
    就拒（`invalid_client`），身份对、码假时它报到第二步（`invalid_grant`）。
    看到第二步，就说明第一步过了。
    """

    code = "amazon"
    TOKEN_URL = "https://api.amazon.com/auth/o2/token"
    AUTH_URL = "https://sellercentral.amazon.com/apps/authorize/consent"

    def authorize_url(
        self, *, client_id: str, state: str, redirect_uri: str, extra: dict[str, Any] | None = None
    ) -> str:
        """卖家中心同意页。参数名是 `application_id`（= LWA client_id），不是 `client_id`。

        回调带回来的是 `spapi_oauth_code` 而不是 `code`——这个差异在回调里做了兼容，
        写错的话表现是"卖家同意了但系统说没拿到授权码"。
        """
        from urllib.parse import urlencode

        query = urlencode(
            {"application_id": client_id, "state": state, "redirect_uri": redirect_uri}
        )
        return f"{self.AUTH_URL}?{query}"

    def exchange(
        self,
        code: str,
        *,
        client_id: str,
        secret: str,
        redirect_uri: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """授权码换 LWA 令牌。**`redirect_uri` 必须与授权时完全一致**，否则平台判 invalid_grant。"""
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": secret,
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, data=payload)
        except Exception as exc:  # noqa: BLE001
            raise tool_unavailable(
                "amazon_lwa", f"换取 LWA 令牌时连不上平台：{type(exc).__name__}"
            ) from exc
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        access = str(body.get("access_token", "")).strip()
        if not access:
            reason = str(body.get("error", "")).strip() or f"HTTP {response.status_code}"
            detail = str(body.get("error_description", "")).strip()
            raise invalid_argument(
                _clip(f"平台未发放令牌：{reason} {detail}".strip()),
                platform_code=reason,
                hint="授权码只能用一次且 5 分钟内有效；过期的请重新发起授权",
            )
        expires_in = body.get("expires_in")
        return TokenSet(
            access_token=access,
            refresh_token=str(body.get("refresh_token") or "").strip() or None,
            expires_in=int(expires_in) if isinstance(expires_in, int | float) else None,
            token_type=str(body.get("token_type") or "bearer"),
        )

    def refresh(
        self,
        refresh_token: str,
        *,
        client_id: str,
        secret: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """用 refresh_token 换新的访问令牌。**这是 live 下唯一不需要业务签名的接口**。

        Amazon 的刷新令牌长期有效（除非卖家在卖家中心撤销授权），所以这条链路
        决定了"令牌一小时后过期"到底会不会把同步打停。返回体里没有 `refresh_token`
        时沿用原值——LWA 的行为就是如此，把它当成"平台收走了刷新令牌"会导致
        下一次续期直接没得用。
        """
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": secret,
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, data=payload)
        except Exception as exc:  # noqa: BLE001
            raise PlatformError(503, "unreachable", f"续期时连不上 LWA：{type(exc).__name__}") from exc
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        access = str(body.get("access_token", "")).strip()
        if not access:
            reason = str(body.get("error", "")).strip() or f"HTTP {response.status_code}"
            # `invalid_grant` 是这里最重要的一档：它意味着刷新令牌本身失效了
            # （卖家撤销了授权 / 长期不用被回收），只能重新授权，不能反复重试。
            raise PlatformError(
                response.status_code if response.status_code >= 400 else 401,
                reason,
                str(body.get("error_description", "")).strip() or reason,
            )
        expires_in = body.get("expires_in")
        return TokenSet(
            access_token=access,
            refresh_token=str(body.get("refresh_token") or "").strip() or refresh_token,
            expires_in=int(expires_in) if isinstance(expires_in, int | float) else None,
            token_type=str(body.get("token_type") or "bearer"),
        )

    def verify(self, client_id: str, secret: str, extra: dict[str, Any] | None = None) -> VerifyOutcome:
        started = time.perf_counter()
        payload = {
            "grant_type": "authorization_code",
            "code": PROBE_CODE,
            "client_id": client_id,
            "client_secret": secret,
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, data=payload)
        except Exception as exc:  # noqa: BLE001 - 网络层任何异常都归"不可达"
            return VerifyOutcome("unreachable", _clip(f"无法连接 LWA：{type(exc).__name__}"), "", self._ms(started))
        latency = self._ms(started)
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        error = str(body.get("error", "")).strip()
        if error == "invalid_grant":
            return VerifyOutcome("ok", "LWA 认可该应用身份（code 无效是预期结果）", error, latency)
        if error in AMAZON_BAD_CLIENT or response.status_code == 401:
            return VerifyOutcome(
                "invalid", _clip(f"平台拒绝：{error or response.status_code}"), error or "401", latency
            )
        if response.status_code >= 500:
            return VerifyOutcome("unreachable", _clip(f"LWA 返回 {response.status_code}"), "", latency)
        return VerifyOutcome(
            "invalid",
            _clip(f"平台返回了未识别的结果（{response.status_code}）：{body or response.text}"),
            error or str(response.status_code),
            latency,
        )

    def profile(self, access_token: str, extra: dict[str, Any] | None = None) -> StoreProfile:
        """读店铺参与的市场。

        SP-API 没有"给我店铺名"的接口——`marketplaceParticipations` 只回参与的市场，
        卖家名与店铺名属于卖家中心的信息。所以 `shop_name` 取本地已登记的名字，
        拿不到就留空，**不编一个**：这个名字会写进 `store.name`，编错了比空着糟。
        """
        body = self._request(
            "GET", "/sellers/v1/marketplaceParticipations", extra=extra, token=access_token
        )
        items = body.get("payload") or []
        markets: list[str] = []
        currency = ""
        for item in items if isinstance(items, list) else []:
            market = (item or {}).get("marketplace") or {}
            code = str(market.get("countryCode") or "").strip()
            if code:
                markets.append(code)
            currency = currency or str(market.get("defaultCurrencyCode") or "").strip()
        data = extra or {}
        return StoreProfile(
            seller_id=str(data.get("seller_id") or "").strip(),
            shop_name=str(data.get("store_name") or "").strip(),
            currency=currency.upper() or str(data.get("currency") or "USD").upper(),
            # 时区不在这个接口里。留 UTC 并如实写在字段上：猜一个 America/Los_Angeles
            # 会让"今天"的日报边界跟着错，而且错了没人看得出来。
            timezone="UTC",
            marketplaces=tuple(markets),
        )

    def listings(
        self, access_token: str, extra: dict[str, Any] | None = None, *, limit: int = 50
    ) -> list[ListingSnapshot]:
        """拉 Listing 摘要。

        `includedData=summaries` 是刻意的：完整 attributes 里含图片、五点描述、
        合规声明，一份几百 KB，而我们只要 SKU / ASIN / 标题 / 在售状态 / 价格。
        价格仍然从 `attributes.purchasable_offer` 取——它只在 full 视图里有，
        所以这里对价格缺失做了兜底（0），宁可显示 0 也不编一个价。
        """
        data = extra or {}
        seller_id = str(data.get("seller_id") or "").strip()
        if not seller_id:
            raise tool_unavailable(
                "amazon_sp_api",
                "SP-API 拉 Listing 需要卖家 ID（回调带回的 selling_partner_id）。"
                "当前店铺没有 seller_id：先完成一次授权，或在店铺信息里补上卖家 ID",
            )
        marketplace = str(data.get("marketplace") or "US").upper()
        params = {
            "marketplaceIds": AMAZON_MARKETPLACE_IDS.get(marketplace, AMAZON_MARKETPLACE_IDS["US"]),
            "includedData": "summaries",
            "pageSize": max(1, min(int(limit), 50)),
        }
        body = self._request(
            "GET",
            f"/listings/2021-08-01/items/{seller_id}",
            params=params,
            extra=data,
            token=access_token,
        )
        rows: list[ListingSnapshot] = []
        for item in (body.get("items") or [])[:limit]:
            snapshot = _amazon_listing(item, marketplace, str(data.get("currency") or "USD"))
            if snapshot is not None:
                rows.append(snapshot)
        return rows

    def sales(
        self,
        access_token: str,
        extra: dict[str, Any] | None = None,
        *,
        end_date: date,
        days: int = SALES_WINDOW_DAYS,
    ) -> list[DailySales]:
        """按天汇总订单。

        **诚实地说清楚这个口径的边界**：Orders API 只有订单与金额，
        退款、平台佣金、广告花费都不在里面（它们在结算报表里）。
        所以这里 `refund_amount` / `fee_amount` / `ad_amount` 一律为 0，
        而不是拿"订单金额 × 某比例"估一个——估出来的毛利会被当成真的用。

        代价是逐单取明细（`/orderItems`）才能拿到件数。日销大的店会很慢，
        所以有 `AMAZON_MAX_ORDER_PAGES` / `AMAZON_MAX_ITEM_LOOKUPS` 两个上限；
        到了上限就停止翻页，剩下的天数这一轮不写——下一轮会重写整个窗口。
        """
        data = extra or {}
        marketplace = str(data.get("marketplace") or "US").upper()
        start = end_date - timedelta(days=max(days, 1) - 1)
        params: dict[str, Any] = {
            "MarketplaceIds": AMAZON_MARKETPLACE_IDS.get(marketplace, AMAZON_MARKETPLACE_IDS["US"]),
            "CreatedAfter": f"{start.isoformat()}T00:00:00Z",
            # CreatedBefore 是**开区间**，所以取 end_date 的次日零点：
            # 少加一天会把今天的订单整体漏掉，而页面上只会显示"今天没单"。
            "CreatedBefore": f"{(end_date + timedelta(days=1)).isoformat()}T00:00:00Z",
            "MaxResults": 100,
        }

        buckets: dict[date, dict[str, Any]] = {}
        next_token = ""
        lookups = 0
        for _ in range(AMAZON_MAX_ORDER_PAGES):
            page = self._request(
                "GET", "/orders/v0/orders", params=params, extra=data, token=access_token
            )
            payload = page.get("payload") or {}
            for order in payload.get("Orders") or []:
                day = _day_of(order.get("PurchaseDate"))
                if day is None:
                    continue
                bucket = buckets.setdefault(
                    day,
                    {"orders": 0, "qty": 0, "gross": Decimal("0")},
                )
                # 取消的订单不进销售额，但仍然算"下过单"：两个数分开才是财务要的口径。
                if str(order.get("OrderStatus") or "").lower() == "canceled":
                    continue
                bucket["orders"] += 1
                bucket["gross"] += _decimal((order.get("OrderTotal") or {}).get("Amount"))
                if lookups < AMAZON_MAX_ITEM_LOOKUPS:
                    lookups += 1
                    bucket["qty"] += self._order_qty(
                        str(order.get("AmazonOrderId") or ""), data, access_token
                    )
            next_token = str(payload.get("NextToken") or "").strip()
            if not next_token:
                break
            params = {**params, "NextToken": next_token}

        currency = str(data.get("currency") or "USD").upper()
        return [
            DailySales(
                stat_date=day,
                orders=int(bucket["orders"]),
                qty=int(bucket["qty"]),
                gross_amount=bucket["gross"].quantize(Decimal("0.01")),
                refund_amount=Decimal("0"),
                fee_amount=Decimal("0"),
                ad_amount=Decimal("0"),
                currency=currency,
            )
            for day, bucket in sorted(buckets.items())
        ]

    def _order_qty(self, order_id: str, extra: dict[str, Any], token: str) -> int:
        """一单的件数。取不到就按 0 计，不按 1——按 1 会让件数系统性偏高。"""
        if not order_id:
            return 0
        body = self._request(
            "GET", f"/orders/v0/orders/{order_id}/orderItems", extra=extra, token=token
        )
        items = (body.get("payload") or {}).get("OrderItems") or []
        total = 0
        for item in items:
            try:
                total += int(item.get("QuantityOrdered") or 0)
            except (TypeError, ValueError):
                continue
        return total

    def _iam(self, extra: dict[str, Any] | None) -> dict[str, str]:
        """取签名材料。缺了就说清缺什么，**不回落沙箱**。"""
        data = extra or {}
        access_key = str(data.get("aws_access_key_id") or "").strip()
        secret_key = str(data.get("aws_secret_access_key") or "").strip()
        missing = [
            name
            for name, value in (
                ("aws_access_key_id", access_key),
                ("aws_secret_access_key", secret_key),
            )
            if not value
        ]
        if missing:
            raise tool_unavailable(
                "amazon_sp_api",
                "SP-API 业务请求需要 AWS IAM 凭证（SigV4 签名）。"
                "在「平台接入凭证」的附加参数里填 aws_access_key_id / aws_secret_access_key"
                f"（可选 aws_session_token、aws_region）。当前缺：{', '.join(missing)}",
            )
        region = str(data.get("aws_region") or "us-east-1").strip().lower() or "us-east-1"
        partition = "eu" if region.startswith("eu") else "fe" if region.startswith("ap") else "na"
        return {
            "access_key": access_key,
            "secret_key": secret_key,
            "session_token": str(data.get("aws_session_token") or "").strip(),
            "region": region,
            "partition": partition,
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        extra: dict[str, Any] | None,
        token: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """签一次名、发一次请求、把平台的状态码翻译成 `PlatformError`。

        错误翻译集中在这里：Orders / Listings / Sellers 三套接口的状态码语义一致，
        分三处翻译必然会出现"某个接口把 403 写成了 fatal"，而那一处的失败
        就会变成"重试也没用、页面也不提示"。
        """
        iam = self._iam(extra)
        base = AMAZON_PARTITION_HOSTS[iam["partition"]]
        url = base + path + (f"?{urlencode(params)}" if params else "")
        payload = (
            json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if body is not None
            else b""
        )
        headers = signing.sigv4_headers(
            method,
            url,
            region=iam["region"],
            service="execute-api",
            access_key=iam["access_key"],
            secret_key=iam["secret_key"],
            session_token=iam["session_token"],
            payload=payload,
            extra_headers={
                "x-amz-access-token": token,
                **({"content-type": "application/json"} if body is not None else {}),
            },
        )
        try:
            with _api_http() as client:
                response = client.request(method, url, headers=headers, content=payload or None)
        except Exception as exc:  # noqa: BLE001 - 网络层任何异常都归"平台不可达"
            raise PlatformError(503, "unreachable", f"连接 SP-API 失败：{type(exc).__name__}") from exc
        if response.status_code >= 400:
            payload_body = _body_of(response)
            errors = payload_body.get("errors") or []
            first = errors[0] if isinstance(errors, list) and errors else {}
            code = str((first or {}).get("code") or f"HTTP{response.status_code}")
            message = str((first or {}).get("message") or response.text or code)
            raise PlatformError(response.status_code, code, _clip(message), _retry_after(response))
        return _body_of(response)

    @staticmethod
    def _ms(started: float) -> int:
        return int((time.perf_counter() - started) * 1000)


def _amazon_listing(item: Any, marketplace: str, currency: str) -> ListingSnapshot | None:
    """把一条 Listings Items 响应变成事实快照。

    在售状态看 `summaries[].status`：里面有 `BUYABLE` 才算在售。
    缺 summaries 时按 `paused` 处理——按 `live` 会让"平台没告诉我们"变成
    "它在卖"，而运营会据此决定要不要补货。
    """
    if not isinstance(item, dict):
        return None
    sku = str(item.get("sku") or "").strip()
    if not sku:
        return None
    summaries = item.get("summaries") or []
    summary = summaries[0] if isinstance(summaries, list) and summaries else {}
    statuses = (summary or {}).get("status") or []
    # `status` 在文档里是字符串数组（`["BUYABLE"]`），早期版本也出现过
    # `[{"status": "BUYABLE"}]` 的对象数组。两种都认，否则升级一次就全店变"暂停"。
    buyable = any(
        (
            str(entry or "").upper() == "BUYABLE"
            if isinstance(entry, str)
            else str((entry or {}).get("status") or "").upper() == "BUYABLE"
        )
        for entry in (statuses if isinstance(statuses, list) else [])
    )
    return ListingSnapshot(
        sku=sku,
        price=_amazon_price(item),
        status="live" if buyable else "paused",
        asin=str((summary or {}).get("asin") or "").strip(),
        title=str((summary or {}).get("itemName") or "").strip()[:200],
        currency=currency.upper(),
        marketplace=marketplace,
    )


def _amazon_price(item: dict[str, Any]) -> Decimal:
    """从 `attributes.purchasable_offer` 里取含税价。

    结构是 `[{our_price: [{schedule: [{value_with_tax: 12.99}]}]}]`，每一层都可能缺。
    取不到返回 0 而不是抛异常：一条没有价格的 Listing 不该让整次同步失败——
    那会让另外几十条正常的 Listing 也写不进去。
    """
    attributes = item.get("attributes") or {}
    offers = attributes.get("purchasable_offer") or []
    for offer in offers if isinstance(offers, list) else []:
        for price in (offer or {}).get("our_price") or []:
            for slot in (price or {}).get("schedule") or []:
                value = (slot or {}).get("value_with_tax")
                if value not in (None, ""):
                    return _decimal(value)
    return Decimal("0")


def _tiktok_listing(product: Any, marketplace: str, currency: str) -> ListingSnapshot | None:
    """一条 TikTok 商品 → 事实快照。没有 SKU 的商品跳过（写进 listing 就是一行脏数据）。"""
    if not isinstance(product, dict):
        return None
    skus = product.get("skus") or []
    sku = skus[0] if isinstance(skus, list) and skus else {}
    code = str((sku or {}).get("seller_sku") or "").strip()
    if not code:
        # 用商品 ID 兜底：至少能对上"平台上有这个商品"，而不是整条丢掉。
        code = str(product.get("id") or "").strip()
    if not code:
        return None
    price = (sku or {}).get("price") or {}
    status = str(product.get("status") or "").upper()
    return ListingSnapshot(
        sku=code,
        price=_decimal(price.get("tax_exclusive_price") or price.get("sale_price")),
        # 只有 ACTIVATE 才算在售。LIVE 是旧版本里的写法，两个都认。
        status="live" if status in ("ACTIVATE", "LIVE") else "paused",
        asin="",
        title=str(product.get("title") or "").strip()[:200],
        currency=str(price.get("currency") or currency or "USD").upper(),
        marketplace=marketplace,
    )


def _tiktok_status(code: str, message: str) -> int:
    """TikTok 错误码 → HTTP 档位。**只映射到我们真正会区别对待的四档**。

    没有映射到的码一律 400（`PlatformError.kind == fatal`，不重试）：
    未知错误重试三次只会让运营多等，而且日志里会出现三条一样的原文。
    """
    text = f"{code} {message}".lower()
    if code in ("105002", "105004") or ("access_token" in text and "invalid" in text):
        return 401
    if code in ("106001",) or "too many" in text or "rate limit" in text:
        return 429
    if "permission" in text or "scope" in text or "not authorized" in text:
        return 403
    return 400


class TikTokProvider:
    """TikTok Shop Open API 形状。判别逻辑与 Amazon 同理，只是错误码体系不同。"""

    code = "tiktok"
    TOKEN_URL = "https://auth.tiktok-shops.com/api/v2/token/get"
    AUTH_URL = "https://auth.tiktok-shops.com/oauth/authorize"

    def verify(self, client_id: str, secret: str, extra: dict[str, Any] | None = None) -> VerifyOutcome:
        started = time.perf_counter()
        payload = {
            "app_key": client_id,
            "app_secret": secret,
            "auth_code": PROBE_CODE,
            "grant_type": "authorized_code",
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, json=payload)
        except Exception as exc:  # noqa: BLE001
            return VerifyOutcome("unreachable", _clip(f"无法连接 TikTok：{type(exc).__name__}"), "", self._ms(started))
        latency = self._ms(started)
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        code = str(body.get("code", "")).strip()
        message = str(body.get("message", ""))
        if response.status_code >= 500:
            return VerifyOutcome("unreachable", _clip(f"TikTok 返回 {response.status_code}"), code, latency)
        if code in TIKTOK_AUTH_CODE_ERRORS:
            return VerifyOutcome("ok", "TikTok 认可该应用身份（auth_code 无效是预期结果）", code, latency)
        if code in TIKTOK_APP_ERRORS:
            return VerifyOutcome("invalid", _clip(f"平台拒绝：{code} {message}"), code, latency)
        lowered = message.lower()
        if "auth" in lowered and "code" in lowered:
            return VerifyOutcome("ok", _clip(f"TikTok 认可该应用身份：{message}"), code, latency)
        if any(word in lowered for word in ("app", "sign", "key")):
            return VerifyOutcome("invalid", _clip(f"平台拒绝：{code} {message}"), code, latency)
        return VerifyOutcome(
            "invalid", _clip(f"平台返回未识别的结果（{response.status_code}）：{body or response.text}"), code, latency
        )

    def profile(self, access_token: str, extra: dict[str, Any] | None = None) -> StoreProfile:
        """读店铺信息。需要 `shop_cipher`（授权时按店铺换出来的密文 ID）。

        没有 `shop_cipher` 时退回 `shop_id`：部分接口仍然接受它，能读到就赚到，
        读不到会得到一个带平台原文的 400，比我们自己编一句"参数不对"有用。
        """
        data = extra or {}
        params: dict[str, Any] = {}
        cipher = str(data.get("shop_cipher") or "").strip()
        shop_id = str(data.get("seller_id") or "").strip()
        if cipher:
            params["shop_cipher"] = cipher
        elif shop_id:
            params["shop_id"] = shop_id
        else:
            raise tool_unavailable(
                "tiktok_shop_open_api",
                "TikTok 业务接口需要 shop_cipher（或 shop_id）。"
                "在「平台接入凭证」的附加参数里填 shop_cipher，或先完成一次授权",
            )
        body = self._request(
            "GET", "/api/v2/shop/get_shop_info", extra=data, token=access_token, params=params
        )
        shop = body.get("data") or {}
        region = str(shop.get("region") or data.get("marketplace") or "").strip()
        return StoreProfile(
            seller_id=shop_id or str(shop.get("shop_id") or "").strip(),
            shop_name=str(shop.get("shop_name") or data.get("store_name") or "").strip(),
            currency=str(shop.get("currency") or data.get("currency") or "USD").upper(),
            timezone="UTC",
            marketplaces=(region,) if region else (),
        )

    def listings(
        self, access_token: str, extra: dict[str, Any] | None = None, *, limit: int = 50
    ) -> list[ListingSnapshot]:
        """商品列表。一个商品可能挂多个 SKU，这里只取第一个：

        `listing` 表的唯一键是 `sku + store_name`，取全部 SKU 会让一个商品变成几行，
        而价格是商品级的——几行的价格永远一样，看起来像重复数据。
        """
        data = extra or {}
        body = self._request(
            "POST",
            "/api/v2/products/search",
            extra=data,
            token=access_token,
            params=self._shop_params(data),
            body={"page_size": max(1, min(int(limit), 100))},
        )
        rows: list[ListingSnapshot] = []
        for product in (body.get("data") or {}).get("products") or []:
            snapshot = _tiktok_listing(product, str(data.get("marketplace") or ""), str(data.get("currency") or "USD"))
            if snapshot is not None:
                rows.append(snapshot)
        return rows[:limit]

    def sales(
        self,
        access_token: str,
        extra: dict[str, Any] | None = None,
        *,
        end_date: date,
        days: int = SALES_WINDOW_DAYS,
    ) -> list[DailySales]:
        """按天汇总订单。退款与费用同样不在这个接口里（见 Amazon 的同名注释）。

        时间窗用 epoch 秒且**右开**：TikTok 的 `create_time_lt` 是严格小于，
        传 `end_date` 当天零点会把今天的订单整体漏掉。
        """
        data = extra or {}
        start = datetime.combine(
            end_date - timedelta(days=max(days, 1) - 1), datetime.min.time(), tzinfo=UTC
        )
        end = datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        buckets: dict[date, dict[str, Any]] = {}
        page_token = ""
        for _ in range(AMAZON_MAX_ORDER_PAGES):
            body: dict[str, Any] = {
                "page_size": 100,
                "create_time_ge": int(start.timestamp()),
                "create_time_lt": int(end.timestamp()),
            }
            if page_token:
                body["page_token"] = page_token
            page = self._request(
                "POST",
                "/api/v2/orders/search",
                extra=data,
                token=access_token,
                params=self._shop_params(data),
                body=body,
            )
            payload = page.get("data") or {}
            for order in payload.get("orders") or []:
                day = _day_of(order.get("create_time"))
                if day is None:
                    continue
                if str(order.get("status") or "").upper() in ("CANCELLED", "CANCELED"):
                    continue
                bucket = buckets.setdefault(day, {"orders": 0, "qty": 0, "gross": Decimal("0")})
                bucket["orders"] += 1
                bucket["gross"] += _decimal((order.get("payment") or {}).get("total_amount"))
                for line in order.get("line_items") or []:
                    try:
                        bucket["qty"] += int((line or {}).get("quantity") or 0)
                    except (TypeError, ValueError):
                        continue
            page_token = str(payload.get("next_page_token") or "").strip()
            if not page_token:
                break

        currency = str(data.get("currency") or "USD").upper()
        return [
            DailySales(
                stat_date=day,
                orders=int(bucket["orders"]),
                qty=int(bucket["qty"]),
                gross_amount=bucket["gross"].quantize(Decimal("0.01")),
                refund_amount=Decimal("0"),
                fee_amount=Decimal("0"),
                ad_amount=Decimal("0"),
                currency=currency,
            )
            for day, bucket in sorted(buckets.items())
        ]

    @staticmethod
    def _shop_params(extra: dict[str, Any]) -> dict[str, Any]:
        cipher = str(extra.get("shop_cipher") or "").strip()
        if cipher:
            return {"shop_cipher": cipher}
        shop_id = str(extra.get("seller_id") or "").strip()
        return {"shop_id": shop_id} if shop_id else {}

    def _request(
        self,
        method: str,
        path: str,
        *,
        extra: dict[str, Any] | None,
        token: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """签一次名、发一次请求、把平台的 `code` 翻译成 HTTP 档位。

        TikTok 的失败几乎都是 HTTP 200 + `code != 0`，所以**先看 code 再看状态码**：
        只看状态码会把"令牌过期"当成成功，然后把空数据写进库。
        """
        data = extra or {}
        app_key = str(data.get("app_key") or "").strip()
        secret = str(data.get("app_secret") or "").strip()
        missing = [
            name
            for name, value in (("app_key", app_key), ("app_secret", secret))
            if not value
        ]
        if missing:
            raise tool_unavailable(
                "tiktok_shop_open_api",
                "TikTok 业务请求需要对参数做 HMAC-SHA256 签名，需要平台凭证里的 "
                f"app_key / app_secret。当前缺：{', '.join(missing)}",
            )

        query: dict[str, Any] = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        query["app_key"] = app_key
        # 时间戳由本机墙钟给出。TikTok 会校验它与服务器时间相差不超过 5 分钟，
        # 所以这里**不能**用业务时钟（时间旅行会让所有请求直接 106004）。
        query["timestamp"] = str(int(time.time()))
        query["version"] = TIKTOK_VERSION
        if token:
            query["access_token"] = token
        payload_text = (
            json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else ""
        )
        query["sign"] = signing.tiktok_sign(path, query, secret=secret, body=payload_text)

        url = f"{TIKTOK_HOST}{path}?{urlencode(query)}"
        headers = {"content-type": "application/json"} if body is not None else {}
        try:
            with _api_http() as client:
                response = client.request(
                    method, url, headers=headers, content=payload_text or None
                )
        except Exception as exc:  # noqa: BLE001
            raise PlatformError(503, "unreachable", f"连接 TikTok 失败：{type(exc).__name__}") from exc

        parsed = _body_of(response)
        code = str(parsed.get("code") if parsed.get("code") is not None else "").strip()
        message = str(parsed.get("message") or "").strip() or (response.text or "")[:200]
        if response.status_code >= 400 or (code and code != "0"):
            status = _tiktok_status(code, message) if code and code != "0" else response.status_code
            raise PlatformError(status, code or f"HTTP{response.status_code}", _clip(message), _retry_after(response))
        return parsed

    def authorize_url(
        self, *, client_id: str, state: str, redirect_uri: str, extra: dict[str, Any] | None = None
    ) -> str:
        from urllib.parse import urlencode

        query = urlencode({"app_key": client_id, "state": state, "redirect_uri": redirect_uri})
        return f"{self.AUTH_URL}?{query}"

    def refresh(
        self,
        refresh_token: str,
        *,
        client_id: str,
        secret: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """TikTok 续期。**刷新令牌会轮换**：平台每次都发一个新的，旧的随即失效。

        所以这里必须把返回的 `refresh_token` 一起带回并落库——沿用旧值的话，
        第一次续期成功、第二次就以 `invalid_grant` 失败，而失败原因看起来像
        "卖家撤销了授权"，排查方向会完全错。
        """
        payload = {
            "app_key": client_id,
            "app_secret": secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, json=payload)
        except Exception as exc:  # noqa: BLE001
            raise PlatformError(503, "unreachable", f"续期时连不上 TikTok：{type(exc).__name__}") from exc
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        access = str(data.get("access_token", "")).strip()
        if not access:
            platform_code = str(body.get("code", "")).strip() or f"HTTP {response.status_code}"
            raise PlatformError(
                response.status_code if response.status_code >= 400 else 401,
                platform_code,
                str(body.get("message", "")).strip() or platform_code,
            )
        expires_in = data.get("access_token_expire_in")
        return TokenSet(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or "").strip() or refresh_token,
            expires_in=int(expires_in) if isinstance(expires_in, int | float) else None,
            token_type="bearer",
        )

    def exchange(
        self,
        code: str,
        *,
        client_id: str,
        secret: str,
        redirect_uri: str,
        extra: dict[str, Any] | None = None,
    ) -> TokenSet:
        """auth_code 换令牌。成功时 `code=0`，令牌在 `data` 里。

        注意 `access_token_expire_in` 是**秒**、`refresh_token_expire_in` 也是秒，
        而 TikTok 的 access_token 只有几小时——这也是为什么这家店的刷新频率
        明显高于亚马逊，页面上的"令牌有效期"必须有这一列。
        """
        payload = {
            "app_key": client_id,
            "app_secret": secret,
            "auth_code": code,
            "grant_type": "authorized_code",
        }
        try:
            with _http() as client:
                response = client.post(self.TOKEN_URL, json=payload)
        except Exception as exc:  # noqa: BLE001
            raise tool_unavailable(
                "tiktok_shop_open_api", f"换取 TikTok 令牌时连不上平台：{type(exc).__name__}"
            ) from exc
        body: dict[str, Any] = {}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        access = str(data.get("access_token", "")).strip()
        if not access:
            platform_code = str(body.get("code", "")).strip() or f"HTTP {response.status_code}"
            message = str(body.get("message", "")).strip()
            raise invalid_argument(
                _clip(f"平台未发放令牌：{platform_code} {message}".strip()),
                platform_code=platform_code,
                hint="authorization code 只能用一次且有效期很短；过期的请重新发起授权",
            )
        expires_in = data.get("access_token_expire_in")
        return TokenSet(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or "").strip() or None,
            expires_in=int(expires_in) if isinstance(expires_in, int | float) else None,
            token_type="bearer",
        )

    @staticmethod
    def _ms(started: float) -> int:
        return int((time.perf_counter() - started) * 1000)


SANDBOX = SandboxProvider()
AMAZON = AmazonProvider()
TIKTOK = TikTokProvider()

_LIVE: dict[str, Provider] = {"amazon": AMAZON, "tiktok": TIKTOK}


def mode_for(adapter_mode: str) -> str:
    """`ADAPTER_MODE=mock` → sandbox，`live` → live。

    只有这两个出口。不做"live 但某平台没配就走沙箱"的自动降级：
    那会让页面显示"平台同步"，数据却是假的，且没有任何地方能看出这件事。
    """
    return "live" if (adapter_mode or "").strip().lower() == "live" else "sandbox"


def get_provider(platform: str, mode: str) -> Provider:
    if mode != "live":
        return SANDBOX
    provider = _LIVE.get(platform)
    if provider is None:
        raise tool_unavailable(
            "store_provider", f"平台 {platform} 没有 live 适配器（当前只有 {'/'.join(sorted(_LIVE))}）"
        )
    return provider
