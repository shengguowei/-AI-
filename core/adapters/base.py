"""适配器契约。Mock 与真实实现同构，替换真实系统只改实现与 ADAPTER_MODE。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from core.errors import tool_unavailable

QualityFlag = Literal["ok", "stale", "partial", "missing"]


class DataSource(BaseModel):
    data: Any
    snapshot_version: str
    source_system: str
    as_of: datetime
    quality_flag: QualityFlag = "ok"


class AdapterHealth(BaseModel):
    name: str
    mode: str
    ok: bool
    detail: str = ""


@runtime_checkable
class IAdapter(Protocol):
    name: str
    mode: str

    def health(self) -> AdapterHealth: ...


_ADAPTERS: dict[str, Any] = {}


def register_adapter(name: str, adapter: Any) -> None:
    _ADAPTERS[name] = adapter


def get_adapter(name: str) -> Any:
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise tool_unavailable(f"adapter:{name}", "未注册该适配器（ADAPTER_MODE=live 时需要注入真实实现）")
    return adapter


def list_adapters() -> list[AdapterHealth]:
    return [adapter.health() for adapter in _ADAPTERS.values()]


def clear_adapters() -> None:
    _ADAPTERS.clear()
