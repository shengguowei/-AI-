"""提示词灰度：按稳定哈希把流量分到不同版本。

为什么不用随机：随机分流下，同一笔业务的重试、复盘、人工重放会拿到不同版本的
提示词，于是"上次这么说、这次那么说"无法解释——对比报告也就失去意义。
用 trace_id 做盐做哈希，同一条链路永远落到同一个桶；跨链路则均匀铺开。

边界（刻意划清）：
- 显式 `options.prompt_version` 永远优先。灰度是"没指定时怎么选"，不是覆盖调用方的开关；
- 只分流**已存在**的版本。配置写了不存在的版本会直接在校验阶段拒绝，
  运行期再遇到（文件被删）则回落到默认版，并在原因里写明，不静默吞掉；
- 状态落文件而非数据库：灰度是运维动作，和 LLM 出口热切换一样要求在进程重启后仍生效，
  又不值得为它建表；多 worker 读同一个文件，改配置无需重启。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config import ROOT

BUCKETS = 10000  # 万分比，够表达 0.01% 的灰度而不引入浮点误差


@dataclass(frozen=True)
class GrayDecision:
    version: str | None
    reason: str
    bucket: int
    source: str  # explicit / gray / default / missing-version

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "reason": self.reason,
            "bucket": self.bucket,
            "source": self.source,
        }


def state_path(settings=None) -> Path:
    raw = getattr(settings, "prompt_gray_state_file", "") or os.getenv(
        "WH_PROMPT_GRAY_STATE_FILE", "data/prompt_gray.json"
    )
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def load_state(settings=None) -> dict[str, Any]:
    """读灰度配置。文件不存在/损坏都退化成空配置——灰度是增强，不是运行前提。"""
    path = state_path(settings)
    if not path.exists():
        return {"rules": {}, "salt": "wh-prompt-gray-v1", "updated_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"rules": {}, "salt": "wh-prompt-gray-v1", "updated_at": None}
    rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
    return {
        "rules": rules,
        "salt": str(data.get("salt") or "wh-prompt-gray-v1"),
        "updated_at": data.get("updated_at"),
    }


def save_state(rules: dict[str, Any], salt: str = "wh-prompt-gray-v1", *, settings=None) -> dict[str, Any]:
    """校验后写盘。权重用万分比的整数，不收浮点百分比，避免 33.3% 那种永远差一点的坑。"""
    normalized: dict[str, Any] = {}
    for agent, rule in rules.items():
        if not isinstance(rule, dict):
            raise ValueError(f"{agent} 的规则必须是对象")
        versions = rule.get("versions") or {}
        if not isinstance(versions, dict) or not versions:
            raise ValueError(f"{agent} 至少配置一个版本")
        total = 0
        clean: dict[str, int] = {}
        for version, weight in versions.items():
            value = int(weight)
            if value < 0 or value > BUCKETS:
                raise ValueError(f"{agent}/{version} 的权重必须在 0..{BUCKETS} 之间")
            clean[str(version)] = value
            total += value
        if total != BUCKETS:
            raise ValueError(f"{agent} 的权重合计 {total}，必须等于 {BUCKETS}")
        normalized[str(agent)] = {"versions": clean, "note": str(rule.get("note") or "")[:200]}

    from datetime import UTC, datetime

    state = {
        "rules": normalized,
        "salt": salt or "wh-prompt-gray-v1",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    path = state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # 原子替换：多 worker 要么读到旧版要么读到新版，不会读到半截 JSON
    return state


def bucket_of(salt: str, agent: str, key: str) -> int:
    digest = hashlib.sha256(f"{salt}:{agent}:{key}".encode()).hexdigest()
    return int(digest[:8], 16) % BUCKETS


def decide(
    agent: str,
    *,
    explicit_version: str | None = None,
    trace_key: str = "",
    available_versions: set[str] | None = None,
    settings=None,
) -> GrayDecision:
    """选版本。没有任何规则时返回 None（调用方走默认最新版）。"""
    if explicit_version:
        return GrayDecision(explicit_version, "调用方显式指定", -1, "explicit")

    state = load_state(settings)
    rule = (state["rules"] or {}).get(agent)
    if not rule:
        return GrayDecision(None, "未配置灰度，使用默认版本", -1, "default")

    bucket = bucket_of(state["salt"], agent, trace_key or "anonymous")
    cursor = 0
    chosen: str | None = None
    for version, weight in sorted((rule.get("versions") or {}).items()):
        cursor += int(weight)
        if bucket < cursor:
            chosen = version
            break
    if chosen is None:
        return GrayDecision(None, "灰度桶未命中", bucket, "default")

    if available_versions is not None and chosen not in available_versions:
        # 配置存在但版本已被删：回落默认，且把原因写清楚。静默回落会让评测报告
        # 声称用了 v2、实际跑的是 v1。
        return GrayDecision(None, f"灰度目标 {chosen} 不存在，已回落默认版", bucket, "missing-version")

    return GrayDecision(chosen, f"灰度命中 {chosen}（桶 {bucket}/{BUCKETS}）", bucket, "gray")


def describe(settings=None) -> dict[str, Any]:
    """治理页视图：配置长什么样、每个 Agent 当前状态。"""
    state = load_state(settings)
    return {
        "rules": state["rules"],
        "salt": state["salt"],
        "updated_at": state["updated_at"],
        "buckets": BUCKETS,
    }
