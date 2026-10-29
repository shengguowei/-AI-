"""结构化日志：一行一个 JSON，便于被采集器直接吃掉。

开发时嫌 JSON 难读就设 LOG_FORMAT=text；但线上必须是 json，否则 trace_id
落不进检索索引，「这一次请求到底发生了什么」就只能靠翻文件。
"""

from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any

STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)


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
