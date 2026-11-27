"""Prompt 版本登记与快照。

为什么要有这一层（而不是各模块自己 `Path.read_text`）：

1. **结果不可还原 = 不可审计**。同一个 Agent 上周和今天给出的结论不一样，
   如果没有 prompt 版本与内容指纹，就只能归因于"模型抽风"，查不下去。
2. **回退是刚需**。改坏一个提示词要能立刻退回上一版，而不是靠 git 翻历史
   再手工粘回文件——线上出问题时没人有这个时间。
3. **版本必须能被引用**。运行记录里存的是 `v1` 这种字符串，但字符串本身不保证
   内容一致（有人原地改了 md 文件）。所以同时存 `digest`，能发现"版本号没变、
   内容变了"这种最阴的情况。

约定：
- 提示词文件放 `modules/<agent>/prompts/vN.md`，N 越大越新；
- 同目录可选 `vN.meta.json`：适用模型、变更说明、固定评测样本；
- 运行期通过 `resolve(agent, version=None)` 取模板，`version=None` 取最新版。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MODULES_DIR = Path(__file__).resolve().parent.parent.parent / "modules"

_VERSION_RE = re.compile(r"^v(\d+)\.md$")


@dataclass(frozen=True)
class PromptTemplate:
    agent: str
    version: str
    text: str
    digest: str
    path: str
    applicable_models: tuple[str, ...] = ()
    changelog: list[dict[str, Any]] = field(default_factory=list)
    eval_cases: list[str] = field(default_factory=list)
    notes: str = ""
    # 是否真的存在 vN.meta.json。不能拿 "changelog 非空" 代替：没有元数据时
    # 下面会用正文一级标题兜出一条变更记录，那样 has_meta 恒真，治理页的
    # "缺元数据" 清单永远是空的——一个永远报警不了的自检等于没有自检。
    has_meta: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "version": self.version,
            "digest": self.digest,
            "path": self.path,
            "size": len(self.text),
            "applicable_models": list(self.applicable_models),
            "changelog": list(self.changelog),
            "eval_cases": list(self.eval_cases),
            "notes": self.notes,
            "has_meta": self.has_meta,
        }


# 指纹算法版本。改算法必须同步改这个常量：旧指纹和新指纹不能用来判断
# "内容有没有变"，它们算的本来就不是同一个东西。
DIGEST_ALGO = "sha256-norm-v2"


def digest_of(text: str) -> str:
    """内容指纹。

    **行尾归一化后再算**：Windows 工作区 checkout 出 CRLF、Linux 与 CI 上是 LF，
    同一份提示词在两边算出的指纹不同。不归一化的话，审计会在每次跨环境部署时
    报"内容变更"，而实际上一个字符都没动——这种误报比漏报更伤，
    因为它会让第一个值班的人把审计关掉。

    路径与文件名不参与：否则改个目录名就让所有历史运行记录"变了版本"。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def _load_meta(md_path: Path) -> dict[str, Any]:
    meta_path = md_path.with_suffix("").with_suffix(".meta.json")  # v1.md -> v1.meta.json
    if not meta_path.exists():
        meta_path = md_path.parent / f"{md_path.stem}.meta.json"
    if not meta_path.exists():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        # 元数据坏了不该让 Agent 跑不起来：退化成"没有元数据"，正文照用
        return {}


def _first_heading(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()
    return ""


def _discover(agent: str) -> dict[str, PromptTemplate]:
    base = MODULES_DIR / agent / "prompts"
    if not base.is_dir():
        return {}
    templates: dict[str, PromptTemplate] = {}
    for md in sorted(base.glob("v*.md")):
        match = _VERSION_RE.match(md.name)
        if not match:
            continue
        text = md.read_text(encoding="utf-8")
        meta = _load_meta(md)
        changelog = meta.get("changelog") or []
        if not isinstance(changelog, list):
            changelog = []
        # 没写变更记录时至少给一句话说明，避免"版本存在但没人知道改了什么"
        if not changelog:
            changelog = [{"version": md.stem, "date": None, "note": meta.get("note") or _first_heading(text)}]
        templates[md.stem] = PromptTemplate(
            agent=agent,
            version=md.stem,
            text=text,
            digest=digest_of(text),
            path=str(md.relative_to(MODULES_DIR.parent)).replace("\\", "/"),
            applicable_models=tuple(meta.get("applicable_models") or ()),
            changelog=changelog,
            eval_cases=list(meta.get("eval_cases") or []),
            notes=str(meta.get("notes") or ""),
            has_meta=bool(meta),
        )
    return templates


_CACHE: dict[str, dict[str, PromptTemplate]] = {}


def _templates(agent: str) -> dict[str, PromptTemplate]:
    if agent not in _CACHE:
        _CACHE[agent] = _discover(agent)
    return _CACHE[agent]


def _sort_key(version: str) -> int:
    match = _VERSION_RE.match(f"{version}.md")
    return int(match.group(1)) if match else 0


def versions(agent: str) -> list[str]:
    return sorted(_templates(agent), key=_sort_key)


def resolve(agent: str, version: str | None = None) -> PromptTemplate | None:
    """取模板。version=None 取最新版；指定版本不存在时返回 None（不静默回落）。

    不静默回落是刻意的：显式指定版本说明调用方在做对比或回退，悄悄换成最新版
    会让"这次跑的是旧版"这个前提失效，评测结果也就没法解释了。
    """
    table = _templates(agent)
    if not table:
        return None
    if version:
        return table.get(version)
    return table[max(table, key=_sort_key)]


def all_templates() -> list[PromptTemplate]:
    """所有 Agent 的**全部版本**（含正文），按 agent、版本号升序。

    与 `catalog()` 的区别：catalog 是给人看的清单（只有当前版、不含正文），
    这里是给审计器用的——它必须看到每一个版本，否则"回退到 v1"这种动作
    永远不会被登记，事后查不到 v1 是什么时候重新上线的。
    """
    out: list[PromptTemplate] = []
    if not MODULES_DIR.is_dir():
        return out
    for module_dir in sorted(MODULES_DIR.iterdir()):
        if not module_dir.is_dir() or module_dir.name.startswith("_"):
            continue
        table = _templates(module_dir.name)
        out.extend(table[version] for version in sorted(table, key=_sort_key))
    return out


def catalog() -> list[dict[str, Any]]:
    """所有 Agent 的 prompt 版本清单，供治理页与文档核对。"""
    out: list[dict[str, Any]] = []
    if not MODULES_DIR.is_dir():
        return out
    for module_dir in sorted(MODULES_DIR.iterdir()):
        if not module_dir.is_dir() or module_dir.name.startswith("_"):
            continue
        table = _templates(module_dir.name)
        if not table:
            continue
        versions_sorted = sorted(table, key=_sort_key)
        current_version = versions_sorted[-1]
        out.append(
            {
                "agent": module_dir.name,
                "current": current_version,
                "versions": versions_sorted,
                "digest": table[current_version].digest,
                "applicable_models": list(table[current_version].applicable_models),
                "eval_cases": list(table[current_version].eval_cases),
                "changelog": table[current_version].changelog,
                "has_meta": table[current_version].has_meta,
            }
        )
    return out


def invalidate_cache() -> None:
    """测试里改了 prompt 文件后调用，避免读到旧缓存。"""
    _CACHE.clear()
