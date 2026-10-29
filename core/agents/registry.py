"""Agent 注册表。`modules/__init__.py` 只在这里注册一次。"""

from __future__ import annotations

from core.agents.base import AgentMeta

AGENTS: dict[str, AgentMeta] = {}


def register_agent(meta: AgentMeta) -> AgentMeta:
    AGENTS[meta.name] = meta
    return meta


def get_agent_meta(name: str) -> AgentMeta | None:
    return AGENTS.get(name)


def list_agents(include_disabled: bool = True) -> list[dict]:
    return [
        {
            "name": meta.name,
            "version": meta.version,
            "purpose": meta.purpose,
            "enabled": meta.enabled,
            "phase": meta.phase,
            "page": meta.page,
            "prompt_version": meta.prompt_version,
            "allowed_tools": meta.allowed_tools,
            "hitl_policy": [policy.model_dump() for policy in meta.hitl_policy],
        }
        for meta in AGENTS.values()
        if include_disabled or meta.enabled
    ]
