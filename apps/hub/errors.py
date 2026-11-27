"""中台的错误类型与错误码。

错误码统一 `WH-<status>-<REASON>`，与主系统同一套表达习惯：
调用方（以及 3 个月后排查的人）只看码就能判断"等一会"还是"额度没了"，
不用去猜上游返回的那句话是什么意思。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class HubError(Exception):
    code: str
    message: str
    http_status: int = 400
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def payload(self) -> dict:
        """OpenAI 兼容的错误结构，调用方不用为中台写第二套解析。"""
        return {
            "error": {
                "message": self.message,
                "type": "hub_error",
                "code": self.code,
            }
        }


def unauthorized(message: str = "缺少或无效的 API Key") -> HubError:
    return HubError("WH-401-UNAUTHORIZED", message, 401, {"WWW-Authenticate": "Bearer"})


def bad_request(message: str) -> HubError:
    return HubError("WH-400-BAD_REQUEST", message, 400)


def stream_not_implemented() -> HubError:
    # P0 只做非流式；宁可明确说"没实现"，也不要收下 stream=true 却返回一个完整 JSON，
    # 那会让调用方以为自己在流式解析，实际拿到一整个包。
    return HubError(
        "WH-501-STREAM_NOT_IMPLEMENTED",
        "本版本暂不支持 stream=true，请先用非流式；流式在 P2 交付",
        501,
    )


def state_unavailable(message: str) -> HubError:
    """Redis 不可用时的 fail-closed：不放行、不降级为"无限制"。"""
    return HubError("WH-503-STATE_UNAVAILABLE", message, 503, {"Retry-After": "2"})


def upstream_unavailable(message: str) -> HubError:
    return HubError("WH-502-UPSTREAM_UNAVAILABLE", message, 502)


def quota_exceeded(message: str) -> HubError:
    return HubError("WH-429-QUOTA_EXCEEDED", message, 429)


def rate_limited(message: str, retry_after: int = 2) -> HubError:
    return HubError("WH-429-RATE_LIMITED", message, 429, {"Retry-After": str(retry_after)})


def in_flight() -> HubError:
    return HubError(
        "WH-409-IN_FLIGHT",
        "同一 Idempotency-Key 的请求正在处理中，未排队；请稍后重试",
        409,
        {"Retry-After": "2"},
    )


def idempotency_mismatch() -> HubError:
    return HubError(
        "WH-409-IDEMPOTENCY_MISMATCH",
        "同一 Idempotency-Key 的请求体与首次不一致；拿旧响应冒充新请求比不幂等更危险",
        409,
    )


def replay_unavailable(message: str) -> HubError:
    return HubError("WH-409-REPLAY_UNAVAILABLE", message, 409)


def overloaded() -> HubError:
    return HubError("WH-503-OVERLOADED", "中台排队已超时，请稍后重试", 503, {"Retry-After": "3"})
