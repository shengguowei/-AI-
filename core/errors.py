"""统一错误码。前端按 04_接口文档 §2.3 映射，不允许自定义新码。"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """业务错误。code 必须来自接口文档错误码表。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        self.retryable = retryable

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "retryable": self.retryable,
        }


def invalid_argument(message: str, **details: Any) -> ApiError:
    return ApiError(400, "WH-400-INVALID_ARGUMENT", message, details)


def unauthenticated() -> ApiError:
    return ApiError(401, "WH-401-UNAUTHENTICATED", "缺少身份头 X-Actor-Id / X-Role")


def forbidden(message: str = "角色权限不足", **details: Any) -> ApiError:
    return ApiError(403, "WH-403-FORBIDDEN", message, details)


def tool_not_allowed(tool: str, agent: str) -> ApiError:
    return ApiError(403, "WH-403-TOOL_NOT_ALLOWED", f"{agent} 调用了白名单外工具 {tool}", {"tool": tool, "agent": agent})


def not_found(what: str, key: str) -> ApiError:
    return ApiError(404, "WH-404-NOT_FOUND", f"{what} 不存在", {"key": key})


def gone(what: str, message: str, **details: Any) -> ApiError:
    """410：记录还在、内容已经按保留策略销毁。

    和 404 的区别对使用者有实际意义——404 意味着"你找错了"，410 意味着
    "这张单当时确实有附件，但字节已经被清理"，后者才能让审计的人停止追查。
    """
    return ApiError(410, "WH-410-GONE", f"{what}：{message}", details)


def duplicate(message: str, **details: Any) -> ApiError:
    return ApiError(409, "WH-409-DUPLICATE", message, details)


def not_approved(message: str = "动作未审批，禁止执行", **details: Any) -> ApiError:
    return ApiError(409, "WH-409-NOT_APPROVED", message, details)


def stale_snapshot(message: str = "快照已过期，需重新计算", **details: Any) -> ApiError:
    return ApiError(409, "WH-409-STALE_SNAPSHOT", message, details)


def version_conflict(message: str = "版本冲突，请刷新后重试", **details: Any) -> ApiError:
    return ApiError(409, "WH-409-VERSION_CONFLICT", message, details)


def state_conflict(message: str, **details: Any) -> ApiError:
    return ApiError(409, "WH-409-STATE_CONFLICT", message, details)


def revision_invalid(message: str, **details: Any) -> ApiError:
    return ApiError(422, "WH-422-REVISION_INVALID", message, details)


def rule_violation(message: str, **details: Any) -> ApiError:
    return ApiError(422, "WH-422-RULE_VIOLATION", message, details)


def error_text(exc: ApiError) -> str:
    """把业务异常压成一句能存进 `run.error` / 返回给页面的话。

    刻意带上 `details.rule`：顶层 `WH-<status>-*` 只说明"哪一类"，而
    `COMP-COLLECT-*` / `COMP-DAILY-*` 才是"下一步该改配置、补数据还是等一会儿"。
    只留前者的话，半夜看到失败的人还得去翻代码才知道要做什麼。
    """
    rule = exc.details.get("rule") if isinstance(exc.details, dict) else None
    return f"{exc.code}: {exc.message}" + (f" [{rule}]" if rule else "")



def constraint_infeasible(message: str, **details: Any) -> ApiError:
    return ApiError(422, "WH-422-CONSTRAINT_INFEASIBLE", message, details)


def rate_limited() -> ApiError:
    return ApiError(429, "WH-429-RATE_LIMITED", "触发限流（Mock 注入）", retryable=True)


def internal(message: str = "未预期异常", **details: Any) -> ApiError:
    return ApiError(500, "WH-500-INTERNAL", message, details)


def tool_unavailable(tool: str, detail: str = "") -> ApiError:
    return ApiError(503, "WH-503-TOOL_UNAVAILABLE", f"工具 {tool} 不可用，且无降级数据", {"tool": tool, "detail": detail}, True)


def agent_disabled(agent: str) -> ApiError:
    return ApiError(503, "WH-503-AGENT_DISABLED", f"{agent} 未启用（Phase 2/3）", {"agent": agent})


def rag_unavailable(detail: str = "", **details: Any) -> ApiError:
    """知识库依赖缺失（numpy / embedding 出口 / pgvector 扩展）。

    关键约定：**不退化到关键词检索**。"能跑但答得差"比"报错"更难排查——
    用户拿到一段似是而非的回答，不会怀疑召回坏了；拿到 503 会去装依赖。
    """
    return ApiError(503, "WH-503-RAG_UNAVAILABLE", f"知识库不可用：{detail}", details, True)


def rag_scale_exceeded(limit: int, **details: Any) -> ApiError:
    """SQLite 精确检索超过规模上限。不静默变慢，也不静默降级。"""
    return ApiError(
        503,
        "WH-503-RAG_SCALE_EXCEEDED",
        f"知识库规模超出当前检索路径上限（{limit} 块），请切换 PostgreSQL 或缩小范围",
        {"limit": limit, **details},
        True,
    )


# ---- 竞品采集（详见 跨境电商/竞品分析模块/01_方案.md §4.2）----
# 两段命名，各司其职：
#   顶层 code  `WH-<status>-COLLECT_*`  —— 前端按它决定"重试 / 提示配置 / 报障"；
#   details.rule `COMP-COLLECT-*`       —— 与 COMP-CURRENCY 那套规则名同一命名空间，
#                                          前端与文档按它精确分支。
# 401/403 那种"一个码打天下"的写法在这里不够用：采集的失败方式差别太大，
# 限速要退避、封禁要人工、解析失败要改选择器、契约失败是我们自己的 bug。


def collect_disabled(collector: str, enabled: tuple[str, ...]) -> ApiError:
    """采集器已注册但没在 `COMPETITOR_COLLECTORS` 里启用。

    501 而不是 403：这不是权限问题，是这份部署没有打开这个能力。
    """
    return ApiError(
        501,
        "WH-501-COLLECT_DISABLED",
        f"采集器 {collector} 未启用",
        {"collector": collector, "enabled": list(enabled), "rule": "COMP-COLLECT-DISABLED"},
    )


def collect_not_implemented(collector: str) -> ApiError:
    """桩适配器被直接调用。501 是承诺"这条路还没修通"，不是 500 那种"我们坏了"。"""
    return ApiError(
        501,
        "WH-501-COLLECT_NOT_IMPLEMENTED",
        f"采集器 {collector} 尚未实现（当前只有 manual_csv 可用）",
        {"collector": collector, "rule": "COMP-COLLECT-NOT-IMPLEMENTED"},
    )


def collect_rate_limited(collector: str, retry_after_ms: int | None = None) -> ApiError:
    return ApiError(
        429,
        "WH-429-COLLECT_RATE_LIMITED",
        f"采集器 {collector} 触发限速",
        {"collector": collector, "retry_after_ms": retry_after_ms, "rule": "COMP-COLLECT-RATE-LIMITED"},
        True,
    )


def collect_blocked(collector: str, detail: str = "") -> ApiError:
    """对端返回验证页 / 封禁页。

    明确不提供"绕过"选项：被封说明对端不欢迎，这是结论而不是障碍。
    """
    return ApiError(
        502,
        "WH-502-COLLECT_BLOCKED",
        f"采集器 {collector} 被目标站拦截，需人工确认是否继续",
        {"collector": collector, "detail": detail, "rule": "COMP-COLLECT-BLOCKED"},
    )


def collect_auth(collector: str, detail: str = "") -> ApiError:
    return ApiError(
        502,
        "WH-502-COLLECT_AUTH",
        f"采集器 {collector} 凭据失效",
        {"collector": collector, "detail": detail, "rule": "COMP-COLLECT-AUTH"},
    )


def collect_parse(collector: str, detail: str = "") -> ApiError:
    """拿到了响应但解不出字段。与 AUTH / BLOCKED 分开：那是拿不到，这是拿错了。"""
    return ApiError(
        502,
        "WH-502-COLLECT_PARSE",
        f"采集器 {collector} 无法解析响应",
        {"collector": collector, "detail": detail, "rule": "COMP-COLLECT-PARSE"},
    )


def collect_contract(collector: str, problems: list[str]) -> ApiError:
    """适配器返回了不符合 DTO 的数据。

    **500 而不是 502**：这是实现方的 bug，不能记到外部系统账上——把它归成上游故障，
    结果就是监控一直盯着对端，而真正该修的是我们这侧。
    """
    return ApiError(
        500,
        "WH-500-COLLECT_CONTRACT",
        f"采集器 {collector} 返回的结果不符合端口契约",
        {"collector": collector, "problems": problems, "rule": "COMP-COLLECT-CONTRACT"},
    )


def tenant_violation(**details: Any) -> ApiError:
    """G3 断言命中：检索结果里混入了其他租户的数据。
    这是 500 而不是 404/403：它不是用户的错误，是隔离防线被击穿，
    每一次都必须留审计（kb_query_log.blocked / action_log），宁可答不出来，
    也不能把别人的片段返给用户。
    """
    return ApiError(500, "WH-500-TENANT_VIOLATION", "检索结果租户校验失败，已丢弃全部结果", details)


class ToolError(Exception):
    """工具内部错误（不直接暴露给前端）。"""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ToolTimeout(ToolError):
    def __init__(self, tool: str, timeout_ms: int) -> None:
        super().__init__("WH-503-TOOL_UNAVAILABLE", f"{tool} 超时 {timeout_ms}ms", retryable=True)
        self.tool = tool


class ToolPermissionError(ToolError):
    def __init__(self, tool: str, agent: str) -> None:
        super().__init__("WH-403-TOOL_NOT_ALLOWED", f"{agent} 无权调用 {tool}")
        self.tool = tool
        self.agent = agent
