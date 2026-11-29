"""结构化日志：一行一个 JSON，便于被采集器直接吃掉。

开发时嫌 JSON 难读就设 LOG_FORMAT=text；但线上必须是 json，否则 trace_id
落不进检索索引，「这一次请求到底发生了什么」就只能靠翻文件。

trace_id 怎么进到每一行日志里：**不靠人写**。全仓 50 多处 `log.*`，逐条手写
`extra={"trace_id": ...}` 一定会漏，漏掉的那条正好在最需要的时候断链。这里用
ContextVar 在请求入口绑一次，由 `TraceIdFilter` 统一注入；显式传了 extra 的以 extra 为准
（中间件那几行本来就是手写的，不该被覆盖）。
"""

from __future__ import annotations

import json
import logging
import sys
import time
from contextvars import ContextVar, Token
from typing import Any

STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)

# 一次请求一个值。FastAPI 每个请求跑在独立 task 里，set 只影响该 task 的上下文副本，
# 不会串到并发请求上；退出时仍按规矩 reset，避免长生命周期任务里越叠越深。
_TRACE_ID: ContextVar[str | None] = ContextVar("wh_trace_id", default=None)


def bind_trace_id(trace_id: str | None) -> Token[str | None]:
    return _TRACE_ID.set(trace_id)


def reset_trace_id(token: Token[str | None]) -> None:
    _TRACE_ID.reset(token)


def current_trace_id() -> str | None:
    return _TRACE_ID.get()


class TraceIdFilter(logging.Filter):
    """给每条日志补 trace_id。

    显式 `extra={"trace_id": ...}` 优先：中间件出口那条日志用的就是请求头里带进来的值，
    被 ContextVar 覆盖会让"客户端指定的 trace"和"服务端记录的 trace"对不上。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "trace_id", None):
            value = _TRACE_ID.get()
            if value:
                record.trace_id = value
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in STANDARD_ATTRS and not key.startswith("_"):
                if isinstance(value, (str, int, float, bool)) or value is None:
                    payload[key] = value
                else:
                    payload[key] = str(value)[:300]
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = "INFO", fmt: str = "json") -> None:
    handler = logging.StreamHandler(sys.stdout)
    # 挂在 handler 上而不是 logger 上：root 有多个 handler 时（比如测试里 caplog 也挂了一个），
    # logger 级 filter 每个 handler 都会跑一遍，重复注入反而容易互相覆盖。
    handler.addFilter(TraceIdFilter())
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)-18s %(message)s"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    # uvicorn 自带 access log 会重复且不带 trace_id，关掉用我们的中间件日志替代
    logging.getLogger("uvicorn.access").disabled = True
    # httpx 会把每个请求打成 INFO，噪声大且不带业务语义
    logging.getLogger("httpx").setLevel(logging.WARNING)
