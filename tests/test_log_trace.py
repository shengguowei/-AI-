"""日志里的 trace_id 是怎么进去的。

这套机制唯一的验收标准：**一条日志都不许漏 trace_id**。
所以测两件事——上下文里的值能被注入；显式 extra 不被覆盖。
"""

from __future__ import annotations

import json
import logging

from core.obs.logging_setup import (
    JsonFormatter,
    TraceIdFilter,
    bind_trace_id,
    current_trace_id,
    reset_trace_id,
)


def _record(logger: logging.Logger, msg: str, **extra) -> logging.LogRecord:
    record = logger.makeRecord(logger.name, logging.INFO, __file__, 1, msg, None, None, extra=extra or None)
    return record


def test_filter_injects_trace_id_from_context():
    log = logging.getLogger("wh.test.trace")
    token = bind_trace_id("trace-abc")
    try:
        record = _record(log, "跑一次 Agent")
        assert TraceIdFilter().filter(record) is True
        assert record.trace_id == "trace-abc"
    finally:
        reset_trace_id(token)


def test_explicit_extra_wins_over_context():
    """中间件出口那条日志用的是请求头带进来的 trace，不能被上下文覆盖。"""
    log = logging.getLogger("wh.test.trace")
    token = bind_trace_id("ctx-value")
    try:
        record = _record(log, "限流命中", trace_id="header-value")
        TraceIdFilter().filter(record)
        assert record.trace_id == "header-value"
    finally:
        reset_trace_id(token)


def test_no_context_means_no_field():
    """没有请求上下文时不要塞一个假的 trace_id——那会让排查以为链路是通的。"""
    log = logging.getLogger("wh.test.trace")
    record = _record(log, "启动完成")
    TraceIdFilter().filter(record)
    assert not hasattr(record, "trace_id")


def test_json_line_carries_trace_id():
    log = logging.getLogger("wh.test.trace")
    token = bind_trace_id("trace-json")
    try:
        record = _record(log, "处理完成")
        TraceIdFilter().filter(record)
        payload = json.loads(JsonFormatter().format(record))
        assert payload["trace_id"] == "trace-json"
        assert payload["msg"] == "处理完成"
    finally:
        reset_trace_id(token)


def test_context_is_reset_after_use():
    token = bind_trace_id("temp")
    assert current_trace_id() == "temp"
    reset_trace_id(token)
    assert current_trace_id() is None
