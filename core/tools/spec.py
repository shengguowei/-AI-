"""工具规格、统一返回外壳与执行器。

四条拒绝规则在这里落地：
1. 白名单外 → ToolPermissionError（403）
2. action 类工具只能经 ActionService（本执行器直接拒绝）
3. query 类工具不得写库（read_only 校验由 ActionService 反向保证）
4. 超时 → 重试 2 次 → ToolTimeout（503，调用方降级）
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from core.config import Settings
from core.errors import ApiError, ToolError, ToolPermissionError, ToolTimeout
from core.ids import digest

ToolType = Literal["query", "calc", "rag", "action", "multimodal"]


class SourceMeta(BaseModel):
    source_system: str
    snapshot_version: str
    as_of: datetime
    quality_flag: Literal["ok", "stale", "partial", "missing"] = "ok"


class ToolResult(BaseModel):
    ok: bool
    data: Any = None
    source: SourceMeta | None = None
    error: dict[str, Any] | None = None
    elapsed_ms: int = 0

    @property
    def quality_flag(self) -> str:
        return self.source.quality_flag if self.source else "missing"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    type: ToolType
    domain: str
    handler: Callable[..., Any]
    read_only: bool = True
    requires_approval: bool = False
    write_scope: str | None = None
    timeout_ms: int = 3000
    description: str = ""
    version: str = "1.0"
    agent: str | None = None

    def __post_init__(self) -> None:
        if self.type == "action" and self.read_only:
            raise ValueError(f"action 工具 {self.name} 必须声明 read_only=False")
        if not self.read_only and not self.write_scope:
            raise ValueError(f"写工具 {self.name} 必须声明 write_scope")


@dataclass
class ToolContext:
    session: Any
    clock: Any
    settings: Settings
    agent: str = "system"
    run_id: str = ""
    snapshot_version: str = ""
    # 调用链：与 HTTP 请求的 trace_id 打通，工具耗时才能挂到同一条链上
    trace_id: str = ""
    parent_span_id: str = ""
    extras: dict[str, Any] = field(default_factory=dict)


class ToolExecutor:
    """Agent 唯一的取数与计算入口。所有调用写 tool_call，供回放与审计。"""

    def __init__(self, ctx: ToolContext, allowed_tools: list[str], registry: dict[str, ToolSpec] | None = None) -> None:
        from core.tools.registry import TOOLS

        self.ctx = ctx
        self.allowed_tools = set(allowed_tools)
        self.registry = registry if registry is not None else TOOLS
        self.seq = 0
        self.calls: list[dict[str, Any]] = []

    def call(self, name: str, **kwargs: Any) -> ToolResult:
        spec = self.registry.get(name)
        self.seq += 1
        started = time.perf_counter()
        if spec is None:
            result = ToolResult(ok=False, error={"code": "WH-404-NOT_FOUND", "message": f"工具 {name} 未注册"}, elapsed_ms=0)
            self._record(name, "unknown", kwargs, result, started)
            return result
        if name not in self.allowed_tools:
            raise ToolPermissionError(name, self.ctx.agent)

        attempts = 0
        last_error: dict[str, Any] | None = None
        while attempts <= 2:
            attempts += 1
            try:
                data = spec.handler(self.ctx, **kwargs)
                result = self._wrap(spec, data)
                self._record(name, spec.type, kwargs, result, started)
                return result
            except ToolTimeout as exc:
                last_error = {"code": exc.code, "message": exc.message, "retryable": True}
            except (ToolError, ApiError) as exc:
                code = getattr(exc, "code", "WH-500-INTERNAL")
                message = getattr(exc, "message", str(exc))
                if getattr(exc, "retryable", False) and attempts <= 2:
                    last_error = {"code": code, "message": message, "retryable": True}
                    continue
                result = ToolResult(ok=False, error={"code": code, "message": message}, elapsed_ms=0)
                self._record(name, spec.type, kwargs, result, started)
                return result
            except Exception as exc:  # noqa: BLE001 - 工具内部异常统一转 500，不吞栈
                result = ToolResult(
                    ok=False,
                    error={"code": "WH-500-INTERNAL", "message": f"{type(exc).__name__}: {exc}"},
                    elapsed_ms=0,
                )
                self._record(name, spec.type, kwargs, result, started)
                return result

        result = ToolResult(ok=False, error=last_error, elapsed_ms=0)
        self._record(name, spec.type, kwargs, result, started)
        return result

    def call_or_raise(self, name: str, **kwargs: Any) -> Any:
        result = self.call(name, **kwargs)
        if not result.ok:
            raise ToolTimeout(name, 0) if (result.error or {}).get("retryable") else ToolError(
                (result.error or {}).get("code", "WH-500-INTERNAL"), (result.error or {}).get("message", "工具失败")
            )
        return result.data

    def _wrap(self, spec: ToolSpec, data: Any) -> ToolResult:
        payload = data
        source = None
        if isinstance(data, tuple) and len(data) == 2:
            payload, source = data
        if source is None:
            source = SourceMeta(
                source_system="core:local",
                snapshot_version=self.ctx.snapshot_version,
                as_of=self.ctx.clock.now(),
            )
        return ToolResult(ok=True, data=payload, source=source)

    def _record(self, name: str, tool_type: str, kwargs: dict[str, Any], result: ToolResult, started: float) -> None:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        result.elapsed_ms = elapsed_ms
        entry = {
            "seq": self.seq,
            "tool_name": name,
            "type": tool_type,
            "args": {k: _jsonable(v) for k, v in kwargs.items()},
            "ok": result.ok,
            "error_code": (result.error or {}).get("code"),
            "elapsed_ms": elapsed_ms,
            "result_digest": digest(result.data) if result.ok else None,
            "source_system": result.source.source_system if result.source else None,
            "snapshot_version": result.source.snapshot_version if result.source else None,
        }
        self.calls.append(entry)
        if self.ctx.run_id and self.ctx.session is not None:
            _persist_tool_call(self.ctx.session, self.ctx.run_id, entry)
            _persist_span(self.ctx, entry)

    # ------------------------------------------------------------------
    def trace(self) -> list[dict[str, Any]]:
        return list(self.calls)

    def evidence_source(self, name: str) -> SourceMeta | None:
        for call in reversed(self.calls):
            if call["tool_name"] == name:
                return SourceMeta(
                    source_system=call["source_system"] or "core:local",
                    snapshot_version=call["snapshot_version"] or self.ctx.snapshot_version,
                    as_of=self.ctx.clock.now(),
                )
        return None


def _persist_tool_call(session: Any, run_id: str, entry: dict[str, Any]) -> None:
    """写 tool_call（同一事务，不另开 session，避免 SQLite 写锁竞争）。"""
    from core.db.models import ToolCall
    from core.ids import ulid

    try:
        session.add(
            ToolCall(
                id=ulid(),
                run_id=run_id,
                seq=entry["seq"],
                tool_name=entry["tool_name"],
                tool_type=entry["type"],
                args=entry["args"],
                ok=entry["ok"],
                error_code=entry["error_code"],
                elapsed_ms=entry["elapsed_ms"],
                result_digest=entry["result_digest"],
                source_system=entry["source_system"],
                snapshot_version=entry["snapshot_version"],
                created_at=datetime.now().astimezone(),
            )
        )
        session.flush()
    except Exception:  # noqa: BLE001 - 审计写失败不得影响业务返回，但要留痕到日志
        import logging

        logging.getLogger("wh.tool").exception("tool_call 写库失败 run_id=%s tool=%s", run_id, entry["tool_name"])


def _persist_span(ctx: Any, entry: dict[str, Any]) -> None:
    """把工具调用写进调用链，并在超阈值时产生告警。

    必须与业务同事务（同一个 session），否则回滚后会出现"有 span 没有业务"的鬼影。
    """
    from datetime import UTC, datetime, timedelta

    from core.obs.alerts import raise_alert
    from core.obs.tracer import record_span

    if not ctx.trace_id:
        return
    status = "ok" if entry["ok"] else "error"
    try:
        record_span(
            ctx.session,
            trace_id=ctx.trace_id,
            run_id=ctx.run_id or None,
            parent_span_id=ctx.parent_span_id or None,
            name=f"tool.{entry['tool_name']}",
            kind="tool",
            seq=entry["seq"],
            started_at=datetime.now(UTC) - timedelta(milliseconds=entry["elapsed_ms"]),
            duration_ms=entry["elapsed_ms"],
            status=status,
            error_code=entry["error_code"],
            attributes={
                "tool_type": entry["type"],
                "source_system": entry["source_system"],
                "snapshot_version": entry["snapshot_version"],
                "arg_keys": ",".join(sorted(entry["args"]))[:200],
            },
        )
        if not entry["ok"]:
            raise_alert(
                ctx.session,
                code="TOOL_FAILED",
                detail=f"{entry['tool_name']} 失败（{entry['error_code']}），args={entry['args']}",
                ref_type="tool",
                ref_id=entry["tool_name"],
                dedup_key=f"TOOL_FAILED:{ctx.run_id}:{entry['tool_name']}",
            )
        elif entry["elapsed_ms"] >= getattr(ctx.settings, "slow_tool_ms", 1500):
            raise_alert(
                ctx.session,
                code="TOOL_SLOW",
                detail=f"{entry['tool_name']} 耗时 {entry['elapsed_ms']}ms，超过阈值 {ctx.settings.slow_tool_ms}ms",
                ref_type="tool",
                ref_id=entry["tool_name"],
                dedup_key=f"TOOL_SLOW:{ctx.run_id}:{entry['tool_name']}",
            )
    except Exception:  # noqa: BLE001 - 监控失败不得中断业务
        import logging

        logging.getLogger("wh.trace").warning("span 写入失败 tool=%s", entry["tool_name"], exc_info=True)


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)
