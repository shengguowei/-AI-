"""工具注册表。新增模块只在 `modules/<name>/tools.py` 里 register，不改本文件。"""

from __future__ import annotations

from core.tools.spec import ToolSpec

TOOLS: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> ToolSpec:
    TOOLS[spec.name] = spec
    return spec


def get_tool(name: str) -> ToolSpec | None:
    return TOOLS.get(name)


def tools_for_agent(agent: str) -> list[ToolSpec]:
    return [spec for spec in TOOLS.values() if spec.agent == agent]


def catalog() -> list[dict]:
    return [
        {
            "name": spec.name,
            "type": spec.type,
            "domain": spec.domain,
            "read_only": spec.read_only,
            "requires_approval": spec.requires_approval,
            "write_scope": spec.write_scope,
            "timeout_ms": spec.timeout_ms,
            "agent": spec.agent,
            "version": spec.version,
            "description": spec.description,
        }
        for spec in sorted(TOOLS.values(), key=lambda item: item.name)
    ]
