"""对外接口（虚拟实现）的清单、健康与故障注入。

回答三个问题：
1. **接了哪些外部系统、各自什么接口** → `/integrations`
2. **它们现在通不通、被调用过几次** → `/integrations` 的 health 与 stats
3. **连不上时系统会怎么表现** → `/integrations/{name}/fault` 注入延迟与失败率，
   然后去业务页面看降级路径是否真的走得通（而不是等真实系统挂了才发现没写过降级）

故障注入与仿真控制台同级权限（`mock:manage`）：它是"改数据的行为"，不是"看数据"。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.errors import not_found
from core.integrations import registry

router = APIRouter(prefix="/integrations", tags=["integrations"])


class FaultRequest(BaseModel):
    """"注入故障"不是打开一个开关，而是给两个连续的参数：慢多少、错多少。"""

    latency_ms: int | None = Field(default=None, ge=0, le=30000, description="每次调用额外延迟（毫秒）")
    failure_rate: float | None = Field(default=None, ge=0, le=1, description="调用失败概率 0~1")


@router.get("", dependencies=[Depends(require_any("observability:read"))])
def list_integrations(ctx: Ctx) -> dict:
    """外部接口清单。`kind=virtual` 表示当前是仿真实现，接真实系统后应变 real。"""
    rows = registry.items()
    if not rows:
        # 适配器未注册（如 ADAPTER_MODE 指向真实实现但尚未接入）时返回空表，
        # 不报 500：这个页面本来就该能显示"一个都没接"。
        rows = []
    return respond(
        ctx,
        {
            "items": rows,
            "summary": registry.summary(),
            "contracts": [
                {
                    "name": spec.name,
                    "label": spec.label,
                    "system": spec.system,
                    "contract_version": spec.contract_version,
                    "methods": list(spec.methods),
                    "notes": spec.notes,
                }
                for spec in registry.SPECS
            ],
        },
    )


@router.get("/{name}", dependencies=[Depends(require_any("observability:read"))])
def integration_detail(ctx: Ctx, name: str) -> dict:
    target = registry.get(name)
    if target is None:
        raise not_found("虚拟接口", name)
    return respond(ctx, target.describe())


@router.post("/{name}/fault", dependencies=[Depends(require_any("mock:manage"))])
def inject(ctx: Ctx, name: str, body: FaultRequest) -> dict:
    """注入延迟 / 失败率。改的是这一层代理，不动业务实现。"""
    if registry.get(name) is None:
        raise not_found("虚拟接口", name)
    return respond(ctx, registry.set_fault(name, latency_ms=body.latency_ms, failure_rate=body.failure_rate))


@router.post("/{name}/reset", dependencies=[Depends(require_any("mock:manage"))])
def reset(ctx: Ctx, name: str, clear_fault: bool = Query(True, description="是否同时把延迟与失败率归零")) -> dict:
    if registry.get(name) is None:
        raise not_found("虚拟接口", name)
    registry.reset_stats(name)
    if clear_fault:
        registry.set_fault(name, latency_ms=0, failure_rate=0.0)
    target = registry.get(name)
    return respond(ctx, target.describe() if target else {"name": name})
