"""端口到库的桥：分组 → 取数 → 契约校验 → 落库。

为什么要单独一层：端口层（base / manual_csv / stubs）刻意不认识数据库，它要能被单测
直接构造、能零依赖 import；而落库语义（撞键整批拒绝、`source` 写谁的名字、作废链）
属于 `service`。把桥接放这里，两边都不用为对方让步。

**一次作业、一次提交**：文件天然跨多只竞品，但落库必须整批进行——"导了一半"比
"一条没导"难收拾得多（见 `service.commit_snapshots`）。所以这里按竞品分组取数，
把结果合并后再提交一次，而不是每组提交一次。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from core.competitors.collect import registry
from core.competitors.collect.base import CollectRequest, RawCapture
from core.competitors.service import commit_snapshots
from core.errors import rule_violation

DEFAULT_COLLECTOR = "manual_csv"


def group_rows(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    """按（竞品编码, 站点）分组，组内保持文件顺序（排序交给适配器，它更清楚该怎么排）。"""
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        key = (str(row["target_code"]).strip(), str(row["marketplace"]).strip())
        groups.setdefault(key, []).append(row)
    return groups


def capture_to_row(
    capture: RawCapture, target_code: str, marketplace: str
) -> dict[str, Any]:
    """RawCapture → `commit_snapshots` 认的行形状。

    只做字段搬运，不做任何推导：`title_len` 缺失就是缺失，不拿 `len(title)` 补——
    补了之后"标题长度是自己填的"与"是用全文算的"在库里长得一模一样。
    """
    return {
        "target_code": target_code,
        "marketplace": marketplace,
        "capture_date": capture.capture_date,
        "price": capture.price,
        "currency": capture.currency,
        "review_count": capture.review_count,
        "rating": capture.rating,
        "bsr": capture.bsr,
        "image_count": capture.image_count,
        "has_video": capture.has_video,
        "has_aplus": capture.has_aplus,
        "title_len": capture.title_len,
        "note": capture.note,
    }


def build_request(
    rows: Sequence[Mapping[str, Any]], target_code: str, marketplace: str, idempotency_key: str
) -> CollectRequest:
    """一个分组一个请求：窗口取组内日期的最小/最大值，预算取行数。

    预算按行数给（而不是留默认 60）是为了让导入路径**永不截断**：人工文件里有多少行
    就该落多少行，少一行必须是用户自己删的，不能是我们悄悄截的。
    """
    days = [row["capture_date"] for row in rows if isinstance(row.get("capture_date"), date)]
    if not days:
        raise rule_violation(
            f"{target_code}（{marketplace}）没有可用的采样日期",
            rule="COMP-COLLECT-NO-DATE",
            target_code=target_code,
            marketplace=marketplace,
        )
    return CollectRequest(
        target_code=target_code,
        marketplace=marketplace,
        window_start=min(days),
        window_end=max(days),
        idempotency_key=f"{idempotency_key}:{target_code}:{marketplace}",
        budget=len(rows),
    )


def commit_rows(
    session: Session,
    clock: Any,
    rows: Sequence[Mapping[str, Any]],
    *,
    actor: str = "",
    idempotency_key: str = "",
    collector_name: str = DEFAULT_COLLECTOR,
) -> dict[str, Any]:
    """走端口把行落库。返回形状与 `commit_snapshots` 一致，调用方无感。"""
    if not rows:
        raise rule_violation("没有可导入的有效行", rule="COMP-COLLECT-EMPTY-BATCH")

    merged: list[dict[str, Any]] = []
    warnings: list[str] = []
    source = ""
    # 排序后再遍历：同一个文件重跑，请求顺序必须一致（幂等键里也含这两个字段，
    # 但顺序稳定能让日志与测试输出可比对）。
    for (target_code, marketplace), group in sorted(group_rows(rows).items()):
        request = build_request(group, target_code, marketplace, idempotency_key)
        collector = registry.build(collector_name, rows=group)
        result = registry.collect(collector, request)
        if result.partial:
            # 导入路径不接受部分成功：要么全部行都在，要么一条都不写。
            raise rule_violation(
                f"{target_code}（{marketplace}）的采集结果被截断，未写入任何数据",
                rule="COMP-COLLECT-TRUNCATED",
                target_code=target_code,
                marketplace=marketplace,
                warnings=list(result.warnings),
            )
        merged.extend(capture_to_row(capture, target_code, marketplace) for capture in result.captures)
        warnings.extend(result.warnings)
        source = result.source

    counts = commit_snapshots(session, clock, merged, actor=actor, source=source)
    if warnings:
        counts["warnings"] = warnings
    return counts
