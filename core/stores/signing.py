"""live 业务签名：Amazon SP-API 的 AWS SigV4 与 TikTok Shop 的 HMAC-SHA256。

**为什么这两件事写在一个文件里。** 它们都是"把请求变成平台认得的形状"，
而且错法完全一样：签错一个字节，平台回 403 而不是 400，看起来像权限不足，
于是人会去后台加权限、重建应用，问题依旧。放在一处、各自配一条向量测试，
是唯一能在这台机器上验证它们的方式——真有凭证之前，签名正确性只能靠算法本身。

**为什么不用 `botocore` 算 SigV4。** 多一个几十 MB 的依赖，只为一个十几行的
HMAC 链；而且 botocore 的默认签名者会替你改请求（补 header、重排参数），
排障时"我明明没发这个 header"会变成一个查不动的问题。

Amazon 的签名步骤（AWS 文档 "Signature Version 4 signing process"）：

1. 规范请求 = 方法 + 规范 URI + 规范查询串 + 规范头 + 已签名头列表 + 负载哈希；
2. 待签串 = 算法 + 时间戳 + 凭据范围 + 规范请求的哈希；
3. 签名密钥 = HMAC(HMAC(HMAC(HMAC("AWS4"+secret, 日期), region), service), "aws4_request")；
4. Authorization = 算法 + 凭据范围 + 已签名头 + 签名。

**规范查询串必须按"编码后的键"排序，不是按原始键**：`Z` 与 `a` 的大小关系在
编码前后一致，但 `=`、空格这类字符会改变顺序，而平台的排序用的是编码后的值。
按原始键排序在多数请求上"看起来能过"，只在参数里出现特殊字符时 403——
那是最难查的一类。

TikTok 的签名规则（Shop Open API 文档）：

    sign = HMAC_SHA256(app_secret, app_secret + path + 排序后的 k+v 拼接 + body + app_secret)

`path` 不含域名与查询串；`body` 只在 JSON 请求体时参与（multipart 不参与，
本模块不处理上传）。参数里**不含** `sign` 自己，含 `access_token`。
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote, urlsplit

ALGORITHM = "AWS4-HMAC-SHA256"


def _sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _quote(value: str) -> str:
    # SigV4 的 URI 编码规则：只保留 A-Z a-z 0-9 - _ . ~，其余（含 `/`）全部编码。
    # `quote` 默认不编码 `/`，所以 safe 必须显式写成这六个字符。
    return quote(str(value), safe="-_.~")


def canonical_query(params: dict[str, object] | list[tuple[str, object]]) -> str:
    """规范查询串。排序在**编码之后**做，理由见模块注释。

    接受 `dict` 或 `(键, 值)` 列表：`parse_qsl` 出来的正是列表，而 URL 里允许
    同名参数重复出现（例如多个 `MarketplaceIds`）。用 dict 中转会把重复项丢掉，
    少签一个参数的结果是 403，而肉眼完全看不出查询串少了什么。
    """
    items = params.items() if isinstance(params, dict) else params
    pairs = sorted((_quote(k), _quote(v)) for k, v in items if v is not None)
    return "&".join(f"{key}={value}" for key, value in pairs)


def sigv4_headers(
    method: str,
    url: str,
    *,
    region: str,
    service: str,
    access_key: str,
    secret_key: str,
    session_token: str = "",
    payload: bytes | str = b"",
    extra_headers: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """返回可直接发给平台的请求头（含 `Authorization`）。

    `extra_headers` 里的头**会一起被签名**。这一点是刻意的：SP-API 要求
    `x-amz-access-token` 参与签名，漏签会得到 403 而不是"令牌无效"，
    排查时会先去换令牌，方向就错了。
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    datestamp = moment.strftime("%Y%m%d")

    parsed = urlsplit(url)
    host = parsed.netloc
    # 路径里的 `/` 是分隔符，**不能**编码成 %2F：编码后平台算出来的规范 URI
    # 与我们的不一致，结果是一个查不出原因的 403。这与查询串的规则不同，
    # 那边连 `=` 都要编码，所以两处用了不同的 safe 集合。
    canonical_uri = quote(parsed.path or "/", safe="/-_.~")
    query = canonical_query(parse_qsl(parsed.query, keep_blank_values=True))

    signed: dict[str, str] = {k.lower(): str(v) for k, v in (extra_headers or {}).items()}
    signed["host"] = host
    signed["x-amz-date"] = amz_date
    if session_token:
        signed["x-amz-security-token"] = session_token

    signed_headers = ";".join(sorted(signed))
    # 头值要压掉首尾空白并把连续空白折成一个空格——平台那边的规范化规则就是这样，
    # 少做一步，值里带空格的头（User-Agent 之类）会签出不同结果。
    canonical_headers = "".join(
        f"{name}:{' '.join(signed[name].split())}\n" for name in sorted(signed)
    )

    body = payload.encode("utf-8") if isinstance(payload, str) else payload
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, query, canonical_headers, signed_headers, _sha256_hex(body)]
    )

    scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [ALGORITHM, amz_date, scope, _sha256_hex(canonical_request)]
    )
    key = _hmac(("AWS4" + secret_key).encode("utf-8"), datestamp)
    key = _hmac(key, region)
    key = _hmac(key, service)
    key = _hmac(key, "aws4_request")
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = dict(signed)
    headers["authorization"] = (
        f"{ALGORITHM} Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers


def tiktok_sign(path: str, params: dict[str, object], *, secret: str, body: str = "") -> str:
    """TikTok Shop 的参数签名。

    `params` 必须是**最终发出去的**那组参数（含 app_key / timestamp / access_token），
    否则签出来的值与服务端重算的不一致，返回 106004（signature 无效）。
    也正因为如此，本函数不替调用方添加任何参数——加参数的职责在调用点，
    否则"哪些参数被签了"会变成一件要读两个文件才能回答的事。
    """
    parts = [f"{key}{params[key]}" for key in sorted(params) if key != "sign" and params[key] is not None]
    base = f"{secret}{path}{''.join(parts)}{body}{secret}"
    return hmac.new(secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256).hexdigest()
