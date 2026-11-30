"""Mock 控制台：数据集、时钟（事件重放）、故障、实体、不变量、场景。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.db.models import Batch, EventInbox, InboundOrderLine, InventoryLedger, ReturnCase
from core.errors import invalid_argument, not_found
from mock.world import (
    catalog_ops_seed,
    chain_seed,
    competitor_seed,
    demo_ops,
    eventgen,
    fba_seed,
    fin_seed,
    loader,
    review_seed,
    store_seed,
)
from mock.world import faults as faults_module
from mock.world import invariants as invariants_module

router = APIRouter(
    prefix="/mock", tags=["mock"], dependencies=[Depends(require_any("mock:manage"))]
)

EDITABLE = {
    "batch": Batch,
    "inbound_order_line": InboundOrderLine,
    "return_case": ReturnCase,
    "inventory_ledger": InventoryLedger,
    "event_inbox": EventInbox,
}


class ResetRequest(BaseModel):
    # 默认装全部数据集：演示库有多形态 SKU，只重置 sku_a 会让首屏样本突然变少
    dataset: str = "all"
    keep_faults: bool = True
    # 重置世界时默认把时钟拨回数据集起点；跑时间旅行对照实验时显式传 false
    reset_clock: bool = True


class ClockRequest(BaseModel):
    target: datetime
    mode: str = "replay"
    step_days: int = 1


class FaultItem(BaseModel):
    code: str
    enabled: bool = False
    params: dict[str, Any] = Field(default_factory=dict)


class FaultRequest(BaseModel):
    faults: list[FaultItem]


@router.get("/datasets")
def datasets(ctx: Ctx) -> dict:
    ctx.require("mock")
    return respond(
        ctx,
        {"available": loader.available_datasets(), "active": loader.active_datasets(ctx.session), "seed": ctx.settings.random_seed},
    )


@router.post("/reset")
def reset(ctx: Ctx, payload: ResetRequest | None = None) -> dict:
    ctx.require("mock")
    payload = payload or ResetRequest()
    names = loader.available_datasets() if payload.dataset in ("all", "") else [payload.dataset]
    unknown = [name for name in names if name not in loader.available_datasets()]
    if unknown:
        raise not_found("数据集", ",".join(unknown))
    result = loader.reset(
        ctx.session,
        ctx.clock,
        datasets=names,
        keep_faults=payload.keep_faults,
        reset_clock=payload.reset_clock,
    )
    # 全量重置 = 演示基线，顺手把"待审批单"补回来（重置会清空 approval 表）。
    # 单数据集重置（用例、脚本调试用）保持干净，不塞这个副作用。
    if payload.dataset in ("all", ""):
        result["demo_ops"] = {
            # 店铺注册表排第一：重置会清空它，不补的话「店铺管理」页变空表，
            # 而财务页的渠道订单又有五家店的数——两个页面对不上，且看不出谁错。
            **store_seed.seed_stores(ctx.session, ctx.clock),
            **demo_ops.seed_pending_approvals(ctx.session, ctx.clock),
            # 差异单也要补：重置会清空 discrepancy_case，P3 那段汇总和列表会一起归零，
            # 演示到"账实差异"这一页就只剩一句提示了。
            **demo_ops.seed_discrepancy_cases(ctx.session, ctx.clock),
            **demo_ops.seed_service_tickets(ctx.session, ctx.clock),
            **demo_ops.seed_promotions(ctx.session, ctx.clock),
            **demo_ops.seed_inbound_qc(ctx.session, ctx.clock),
            # 采购计划基线：订单信息页的「采购计划」页签重置后不应是空表。
            **demo_ops.seed_purchase_plans(ctx.session, ctx.clock),
            # 财务基线同属"演示基线"：重置后财务三块菜单不应变成空表。
            **fin_seed.seed_finance(ctx.session, ctx.clock),
            # 货源链路（选品 / 上架 / 批次回填）依赖批次成本与采购单，必须排在财务之后。
            **chain_seed.seed_chain(ctx.session, ctx.clock),
            # FBA 基线：重置后货件台账、索赔与库存不应变成空表。
            # 排在最后：它要读商品档案与上架记录来填 SKU / 店铺。
            **fba_seed.seed_fba(ctx.session, ctx.clock),
            # 审核台基线：把已终态审批单回填成"已决策"事项，并补种 SLA 规则。
            # 必须排在 demo_ops.seed_pending_approvals 之后（要先有审批单），
            # 但它只读已终态的单，不碰待审的，顺序上不会互相干扰。
            **review_seed.seed_review(ctx.session, ctx.clock),
            # 商品与运营基线（平台订单 / 调价队列 / 运营日志）。`seed()` 一直有这一步
            # 但 reset 的 all 分支漏了：全量重置后调价队列空着，销量诊断里
            # 「调价是否落地」整块会静默消失。幂等，重复调用会整体跳过。
            # 必须排在 chain_seed 之后（上架会新增 listing，先跑会漏掉新 SKU）。
            **catalog_ops_seed.seed_catalog_ops(ctx.session, ctx.clock),
            # 竞品报告：快照随数据集装（含在 `competitor_v1` 里），报告要等自家
            # listing 建好才生成，否则 `price_gap` 全是 insufficient。
            # 数据集不含竞品时库里没有 comp_target，这一步自然返回 0。
            **competitor_seed.seed_competitor_reports(ctx.session, ctx.clock),
        }
    return respond(ctx, result)


@router.get("/clock")
def get_clock(ctx: Ctx) -> dict:
    ctx.require("mock")
    return respond(
        ctx,
        {
            "now": ctx.clock.now().isoformat(),
            "today": ctx.clock.today().isoformat(),
            "frozen": False,
        },
    )


@router.put("/clock")
def set_clock(ctx: Ctx, payload: ClockRequest) -> dict:
    ctx.require("mock")
    result = eventgen.advance(ctx.session, ctx.clock, payload.target, step_days=payload.step_days)
    return respond(ctx, result, extra={"mode": payload.mode})


@router.get("/faults")
def get_faults(ctx: Ctx) -> dict:
    ctx.require("mock")
    return respond(ctx, {"faults": faults_module.snapshot_rows(ctx.session)})


@router.put("/faults")
def set_faults(ctx: Ctx, payload: FaultRequest) -> dict:
    ctx.require("mock")
    rows = faults_module.toggle(ctx.session, [item.model_dump() for item in payload.faults])
    applied = faults_module.apply_faults(ctx.session, ctx.clock)
    return respond(ctx, {"faults": rows, "applied": applied, "note": "故障在数据层注入，重置数据集后需重新开启"})


@router.patch("/entities/{entity}/{entity_id}")
def patch_entity(ctx: Ctx, entity: str, entity_id: str, body: dict[str, Any]) -> dict:
    ctx.require("mock")
    model = EDITABLE.get(entity)
    if model is None:
        raise invalid_argument(
            f"{entity} 不允许直接修改（快照与审计为不可变证据）",
            editable=list(EDITABLE),
            rule="IMMUTABLE-EVIDENCE",
        )
    row = ctx.session.get(model, entity_id)
    if row is None:
        raise not_found(entity, entity_id)
    changed = {}
    for key, value in body.items():
        if not hasattr(row, key):
            continue
        setattr(row, key, value)
        changed[key] = value
    ctx.session.flush()
    return respond(ctx, {"entity": entity, "id": entity_id, "changed": changed})


@router.post("/invariants/check")
def check_invariants(ctx: Ctx) -> dict:
    ctx.require("mock")
    results = invariants_module.check_all(ctx.session)
    return respond(ctx, {"results": results, "all_ok": all(item["ok"] for item in results)})


class ScenarioRunRequest(BaseModel):
    pass


@router.get("/scenarios")
def scenarios(ctx: Ctx) -> dict:
    ctx.require("mock")
    from mock.scenarios import runner

    items = runner.load_all()
    return respond(ctx, [{"id": item["id"], "name": item.get("name"), "case": item.get("case"), "file": item["file"]} for item in items])


@router.post("/scenarios/{scenario_id}/run")
def run_scenario(ctx: Ctx, scenario_id: str) -> dict:
    ctx.require("mock")
    from fastapi.testclient import TestClient

    from apps.api.main import app
    from mock.scenarios import runner

    scenario = runner.load(scenario_id)
    with TestClient(app) as client:
        result = runner.run(scenario, client)
    return respond(ctx, result, extra={"scenario_id": scenario_id})
