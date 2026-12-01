"""业务动作审计的单一写入口。

**为什么要有这个文件。** 系统里留痕有两条路径：

1. Agent 走的动作（`action_request` → `approval` → `execute`），
   由 `core/tools/action.py` 统一写 `action_log`，天然带 `run_id` / `tool_trace` / 模型版本；
2. 人直接在页面上点出来的动作（下采购单、改 ETA、流转工单、启停促销），
   不经过 Agent，也就没有 `action_request`。

第 2 类此前是**没有痕迹**的：采购和物流各自在 router 里手抄了一份 `ActionLog(...)`，
客服和运营干脆只把说明塞进 `payload.notes` 和响应里回显一下就丢了。后果不是"少几条日志"，
而是审计页（P6）只看得见机器干的活、看不见人干的活——而恰恰是人的这些动作在改变库存金额、
改变促销状态、改变客户承诺时间。

所以把第 2 类收敛到一个函数：所有人工动作都从这里落库，`decision` 取固定枚举，
`evidence` 里放"改前 / 改后 / 依据"。审计页只需要按 `decision` 过滤，就能拼出
"人做过什么"，不必再去翻四张业务表的 payload 差分。
"""

from __future__ import annotations

from typing import Any

from apps.api.deps import Ctx
from core.db.models import ActionLog
from core.db.sequence import next_code
from core.ids import ulid

# 人工动作的 decision 枚举。集中在这里而不是散在 router 里，是为了：
# ① 审计页的筛选项能自动对齐；② 新加的 decision 一眼看得出有没有重名；
# ③ 写错一个字符串不会静默产生一类查不到的日志。
DECISIONS: dict[str, str] = {
    # 采购：`purchase_drafted` / `purchase_submitted` 是已在库里的历史取值，
    # 不改名——改名等于让旧日志变成查不到的孤儿，而审计最忌讳"历史突然断了"。
    # 是否强制下单不单开 decision，记在 evidence.forced 里：它是同一动作的修饰，
    # 而不是另一类动作。
    "purchase_drafted": "采购单下单",
    "purchase_submitted": "采购单提交审批",
    # 采购计划：下单之前的意向。建立/转单/取消三个动作分开记，
    # 合成一条就分不清"计划没谈成"和"计划转单了"。
    "purchase_plan_created": "采购计划新建",
    "purchase_plan_converted": "采购计划转采购单",
    "purchase_plan_cancelled": "采购计划取消",
    "eta_updated": "在途批次改期",
    "service_ticket_transitioned": "客服工单流转",
    "promotion_status_changed": "促销状态变更",
    # 超时退回不是人点的，但必须留痕：采购单从"待审批"回到"草稿"这件事，
    # 事后一定会有人问"谁撤的单"。decision_by 记为 system:timeout。
    "approval_expired": "审批超时退回",
    # 入库质检：八道卡点每一道都要有人签字，签字本身是审计事件。
    # 不合格不单开一个 decision——它是同一次检查的结论，记在 evidence.result 里，
    # 否则审计页会把"检了一次且不合格"拆成两条，看不出是同一个动作。
    "inbound_qc_checked": "入库卡点检查",
    "inbound_shipped": "建货件/预约送仓",
    "inbound_received": "到仓签收",
    "inbound_released": "转可售上架",
    "inbound_qc_case_resolved": "卡点异常关闭",
    # 财务数据的人工补录与修正。这两条**必须分开**：补录是"本来没有、现在有"，
    # 修正是"本来是 A、现在是 B"。合成一条就看不出"这张单是补救进来的"
    # 还是"这张单被改过"——而后者才是审计真正要盯的事。
    "finance_data_backfilled": "财务数据补录",
    "finance_data_corrected": "财务数据修正",
    # 修正的前半程：提交申请与被驳回。只留"通过了的那几笔"，审计上就变成
    # "凡有记录都已生效"，而那笔被驳回的、被压下去的改动反而查不到。
    "finance_fix_requested": "财务修正提交审批",
    "finance_fix_rejected": "财务修正被驳回",
    # 商品建档与选品：新品从哪里来、谁决定做的、谁放弃的。
    # 建档这一条记的是"这个 SKU 从哪一天起可以被采购"，是整条链的起点；
    # 选品决策记的是"为什么做/为什么不做"，半年后被追问时唯一能回答的东西。
    "product_created": "新品建档",
    "sourcing_created": "选品候选新建",
    "sourcing_decided": "选品决策",
    # 审核台的每一次表态都要单独可查：这是"人对着 AI 建议做了什么"的唯一一手记录。
    # 与业务模块自己的审计不重复——那边记的是"审批单被通过了"，
    # 这边记的是"谁在审核台上、基于什么原因、采纳还是改了还是否了"。
    "review_decided": "审核决策",
    "review_batch_approved": "审核批量采纳",
    "review_sampled": "审核抽检",
    "review_rule_updated": "审核规则调整",
    # —— 商品与运营（2026-11）——
    # 这一域的动作有个共同点：它们**直接改变对外可见的事实**。
    # 上下架决定客户能不能买到，调价决定客户付多少钱，标发决定包裹寄不寄出去。
    # 三类动作都必须留痕，且必须记下"改前是什么"——事后只看结果无法判断是否误操作。
    "listing_status_changed": "商品上下架",
    "a_plus_submitted": "A+ 图文提交",
    "stock_synced": "库存同步",
    "price_task_created": "调价申请",
    "price_task_decided": "调价审批",
    "price_task_applied": "调价生效",
    "order_shipped": "订单标发",
    "shipment_rule_toggled": "发货规则启停",
    "promo_discount_created": "商品折扣设置",
    "nfe_invoice_cancelled": "NFe 发票作废",
    # 库存写单据。盘点、调拨、报损分开记，因为它们回答的是三个不同的问题：
    # 「账实为什么对不上」「货为什么到了另一个仓」「这批货为什么没了」。
    # 合成一条 `stock_changed` 之后，审计页只能看到"库存变了"，等于没记。
    "stock_count_opened": "建盘点单",
    "stock_count_recorded": "录实盘数",
    "stock_count_submitted": "盘点提交审批",
    "stock_transfer_created": "发起调拨",
    "stock_scrap_created": "发起报损",
    # 补链是对审计数据本身的修改，必须留痕：否则"谁在什么时候把历史行重算了一遍"
    # 这件事本身就是不可审计的空白。
    "audit_chain_backfilled": "补历史审计链",
    # 把流量从"经中台"切到"直连"（或切回来）是故障处置动作，影响的是全系统的模型出口，
    # 比单个业务动作重得多。必须能回答"是谁在几点切的、为什么"。
    "llm_route_switched": "LLM 出口切换",
    # 提示词变更。三条分开记，因为它们回答的是三个不同的问题：
    # 「第一版是什么时候上线的」「同一版号内容被换过吗」「新版本什么时候加的」。
    # 尤其是 `prompt_changed`：版本号没变、正文变了，这是最容易被"版本还是 v1"糊过去的一种，
    # 而它恰恰意味着线上跑的文字和评测过的那份已经不是同一个东西。
    "prompt_registered": "提示词首个版本登记",
    "prompt_version_added": "提示词新增版本",
    "prompt_changed": "提示词内容变更（版本号未变）",
    # 灰度改变的是"谁会拿到哪一版"，影响面比单次运行大得多，
    # 又不会在 agent_run 里留下配置本身——不记一条，事后无法回答"当时灰度是多少"。
    "prompt_gray_updated": "提示词灰度配置变更",
    # 数据范围从"全部可见"收窄到几个仓库，影响的是这个人能看到的所有报表，
    # 比单个业务动作影响面大得多；必须能回答"谁在什么时候把谁能看什么改了"。
    "data_scope_updated": "数据范围变更",
    # 中台模型增删改的是"系统能调哪些模型、按什么价记账"，影响面覆盖所有 Agent；
    # 而它不经过 AgentRun，不记一条就完全查不到是谁在什么时候把某个模型接进来的。
    "hub_model_added": "中台模型新增/更新",
    "hub_model_deleted": "中台模型删除",
    # 店铺域。这四条都会改变"系统能以谁的身份去读平台数据"，影响面覆盖该店铺下
    # 所有商品与订单，比单个业务动作重得多；不记的话，事后无法回答
    # "这家店是什么时候被谁接管的"。
    # 凭证类只记平台与指纹（sha256 前 8 位），**不记 secret 与令牌**——
    # 审计日志的读者需要能对上"是不是同一个应用"，不需要能登进去。
    "store_credential_saved": "平台凭证保存",
    "store_credential_verified": "平台凭证验证",
    "store_credential_deleted": "平台凭证删除",
    "store_created": "店铺新增",
    "store_token_attached": "店铺令牌手工绑定",
    "store_sync_triggered": "店铺同步触发",
    "store_revoked": "店铺授权撤销",
    # 跳转授权：发起与完成分开记。发起记的是"谁在什么时候把哪家店接上了平台"，
    # 完成记的是"平台真的发了令牌"。只记完成会丢掉"点了但没走完"的那几次——
    # 那几次恰恰是排障时最需要看的（凭证配错、回调地址没登记、卖家中途放弃）。
    "store_authorize_started": "店铺跳转授权发起",
    "store_authorized": "店铺授权完成",
    # 续期单独一条，不并进"授权完成"：续期改的是"系统还能不能继续以这家店的身份
    # 读数据"，而授权完成是"卖家同意过一次"。后者一次，前者可能一年几十次；
    # 合并之后，"令牌什么时候换过"就再也查不出来了。
    "store_token_refreshed": "店铺令牌续期",
    # 定时同步的开关与节奏也是"谁把这家店设成每 12 小时同步一次"这种会被追问的事，
    # 而且它直接决定平台配额怎么花，所以单独一条，记改前/改后。
    "store_schedule_updated": "店铺定时同步设置",
    # 竞品域。P0 的三条动作漏登记了，审计页一直显示英文原名——顺手补上，
    # 否则新加的采集作业会是同一页里唯一"能看懂"的那几条，反而更怪。
    "competitor_match_reviewed": "竞品绑定确认/否决",
    "competitor_snapshot_superseded": "竞品快照作废",
    "competitor_report_generated": "竞品报告生成",
    # 采集作业。**新建**与**运行**分开记：前者是"谁定了这个节奏、抓哪几只"，
    # 后者是"这一轮花了配额换来什么"。合成一条会让"配置改过"和"跑过一次"
    # 混在一起，而排障时这两件事的下一步完全不同（改配置 vs 查上游）。
    # 运行那条 evidence 里不写逐目标明细——那在 comp_collect_run_item 里，
    # 审计日志的读者要的是"谁触发的、结论是什么"，不是一整张表。
    "competitor_collect_job_created": "竞品采集作业新建",
    "competitor_collect_job_updated": "竞品采集作业修改",
    "competitor_collect_run": "竞品采集作业运行",
    # 日聚合重算。只记"重算了几只、几行"，不记每只的明细——那是派生数据，
    # 审计要回答的是"谁在什么时候把整段曲线重排了一遍"，不是每一行长什么样。
    "competitor_daily_rebuilt": "竞品日聚合重算",
}


def record(ctx: Ctx, decision: str, evidence: dict[str, Any], *, actor: str | None = None) -> None:
    """记一条人工动作审计。

    调用方负责"成功才写"：先做完校验、再改数据、最后调这里。放在校验之前写，
    就会出现"日志有、事实无"——审计页说某人改过 ETA，而 ETA 其实没动。
    这比不留痕更难解释，因为它看起来像有据可查。

    `actor` 默认为当前登录人；系统定时判定（审批超时退回）用显式的
    `system:timeout`，不能记在当前打开页面的人头上——那是别人的动作。

    `evidence` 里的值必须是 JSON 可序列化的：日期用 `isoformat()`，
    Decimal 用 `str()`。SQLite / MySQL 的 JSON 列不会替你转换，
    塞进去一个 `date` 会在 flush 时抛 `TypeError`，而且只在真的有数据时才炸。
    """
    now = ctx.clock.now()
    ctx.session.add(
        ActionLog(
            id=ulid(),
            log_no=next_code(ctx.session, "action_log", prefix="ALOG", width=6),
            decision=decision,
            decision_by=actor or ctx.actor,
            decision_at=now,
            evidence=evidence,
            trace_id=ctx.trace_id,
            created_at=now,
        )
    )
