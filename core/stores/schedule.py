"""定时同步：谁到期了、跑一轮、卡住的怎么收尸。

三件事刻意分开：

1. **到期判定是纯函数**（`is_due` / `next_sync_at`）。它只读店铺行与配置，
   不碰数据库写入——这样"为什么这家店这一轮没跑"可以在测试里逐条问，
   而不需要等一个 300 秒的线程。
2. **执行是批量的、逐店隔离**（`sync_due`）。一家店失败不能挡住后面的店：
   平台限流、令牌过期、卖家撤权都是单店事件，合成一个事务的结果是
   "第一家 429，后面九家这一轮全没跑"，而页面上只会看到一条失败。
3. **卡死回收放在启动时**（`reap_stuck`）。调度线程被杀的那一刻，正在跑的那条
   `store_sync_run` 会永远停在 `running`，店铺的 `sync_status` 也是。
   不回收的话，页面一直显示"同步中"，而 `due_stores` 会一直跳过它——
   这家店从此再也不会有新的同步，且没有任何报错。

**调度线程是进程内的**。多 worker 部署时每个进程都会起一份，同一家店会被同步多次；
后果不是数据错（写数是幂等的），而是白花平台配额并更容易撞 429。所以：
- 多 worker 部署只让一个进程开 `STORE_AUTO_SYNC`，其余关掉；
- 或者全部关掉，用外部 cron 调 `POST /stores/sync-due`。
两条路都留着，因为能不能加 cron 取决于部署环境。

**时钟用业务时钟**（`clock.now()`），与 `last_sync_at` 的写法一致。这里不能换成墙钟：
本系统能时间旅行到上个月做演示，混用会让"刚同步过的店"在演示里立刻又到期。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings
from core.db.models import Store, StoreSyncRun
from core.errors import ApiError
from core.stores import service, sync

# 一轮最多跑几家。10 家是"够覆盖一次常规巡检、又不至于让一次 HTTP 请求跑几分钟"的折中；
# 剩下的下一轮接着跑——每轮的顺序按"最久没同步的优先"，所以不会有人永远排不上。
BATCH_LIMIT = 10

# 判定"卡住"的阈值。15 分钟远大于一次正常同步（沙箱毫秒级、live 十几秒），
# 又小于任何合理的同步间隔，所以不会误杀正在跑的那一条。
STUCK_MINUTES = 15

TRIGGER = "scheduled"


@dataclass(frozen=True)
class DueItem:
    """一家店的到期判定结果。`reason` 为空才代表"该跑了"。"""

    store: Store
    due: bool
    reason: str
    next_at: datetime | None


def interval_of(store: Store, settings: Settings | None = None) -> int:
    """这家店的同步间隔（分钟）。单店覆盖优先，其次全局默认。"""
    return service.sync_interval_of(store, settings)


def is_due(store: Store, now: datetime, settings: Settings | None = None) -> DueItem:
    """到期判定。**每一种"不跑"都要给出理由**，否则排障只能靠猜。"""
    if not store.active:
        return DueItem(store, False, "店铺已停用", None)
    if store.auth_status != "authorized":
        return DueItem(store, False, f"未授权（{store.auth_status}）", None)
    if not service.auto_sync_on(store, settings):
        return DueItem(store, False, "已关闭自动同步", None)
    if store.sync_status == "running":
        return DueItem(store, False, "上一次同步还在进行", None)

    minutes = interval_of(store, settings)
    base = service.aware(store.last_sync_at) or service.aware(store.created_at) or now
    next_at = base + timedelta(minutes=minutes)
    if now < next_at:
        return DueItem(store, False, f"未到期（{minutes} 分钟一次）", next_at)
    return DueItem(store, True, "", next_at)


def due_stores(
    session: Session, now: datetime, settings: Settings | None = None
) -> list[DueItem]:
    """当前到期的店铺，**最久没同步的排前面**。

    排序刻意不按店铺编号：编号顺序会让编号靠后的店永远排在最后，
    在"每轮只跑 10 家"的规则下就是长期饿死。
    """
    rows = session.execute(
        select(Store).where(Store.active.is_(True), Store.auth_status == "authorized")
    ).scalars().all()
    items = [is_due(row, now, settings) for row in rows]
    due = [item for item in items if item.due]
    due.sort(key=lambda item: service.aware(item.store.last_sync_at) or datetime.min.replace(tzinfo=now.tzinfo))
    return due


def sync_due(
    session: Session,
    clock: DbClock,
    settings: Settings,
    *,
    actor: str = "scheduler",
    limit: int = BATCH_LIMIT,
    on_run: Callable[[Store, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """跑一轮到期同步。返回本轮摘要，**不抛业务异常**。

    一家店抛出来的 `ApiError`（没令牌、状态冲突）被收敛成这一条的结论：
    调度线程上没有"请求上下文"，异常冒到线程里只会被记成一行 warning，
    而真正需要看到它的是页面上的"上次同步失败"。
    """
    now = clock.now()
    due = due_stores(session, now, settings)
    result: dict[str, Any] = {
        "checked_at": service.iso_utc(now),
        "candidates": len(due),
        "attempted": 0,
        "synced": 0,
        "failed": 0,
        "skipped": 0,
        "items": [],
    }

    for item in due[: max(limit, 0)]:
        store = item.store
        result["attempted"] += 1
        try:
            run = sync.sync_store(
                session, clock, settings, store, kind="all", trigger=TRIGGER, actor=actor
            )
        except ApiError as exc:
            # 没有令牌 / 状态冲突：这是"这家店现在不能同步"，不是"平台这次没给数据"。
            # 不改 `sync_status`——把它写成 failed 会让一条配置问题显示成同步故障。
            result["skipped"] += 1
            result["items"].append(
                {
                    "store": store.code,
                    "name": store.name,
                    "status": "skipped",
                    "reason": f"{exc.code}: {exc.message}"[:300],
                    "run_no": None,
                }
            )
            continue
        except Exception as exc:  # noqa: BLE001 - 单店异常不能打断整轮
            result["failed"] += 1
            result["items"].append(
                {
                    "store": store.code,
                    "name": store.name,
                    "status": "failed",
                    "reason": f"{type(exc).__name__}: {exc}"[:300],
                    "run_no": None,
                }
            )
            continue

        if run["status"] == "failed":
            result["failed"] += 1
        else:
            result["synced"] += 1
        result["items"].append(
            {
                "store": store.code,
                "name": store.name,
                "status": run["status"],
                "reason": run["error"] or "",
                "run_no": run["run_no"],
                "rows_in": run["rows_in"],
                "rows_updated": run["rows_updated"],
                "token_refreshed": run["token_refreshed"],
            }
        )
        if on_run is not None:
            # 审计由调用方写（apps 层持有 RequestCtx）。放在这里回调而不是在
            # core 里直接写 ActionLog：`apps/api/audit.py` 是人工动作的唯一写入口，
            # 定时动作也不该开第二个入口，否则审计页的筛选口径会分裂。
            on_run(store, run)
    session.flush()
    return result


def reap_stuck(session: Session, clock: DbClock, *, minutes: int = STUCK_MINUTES) -> dict[str, Any]:
    """启动时把上次进程遗留的 `running` 判死。

    判成 `failed` 而不是悄悄改回 `idle`：这次同步确实没跑完，数据可能只写了一半，
    页面上必须留一句"上次没跑完"，而不是让下一次同步看起来像没发生过。
    """
    now = clock.now()
    cutoff = now - timedelta(minutes=minutes)
    runs = session.execute(
        select(StoreSyncRun).where(StoreSyncRun.status == "running")
    ).scalars().all()
    reaped_runs: list[str] = []
    touched: set[str] = set()
    for run in runs:
        started = service.aware(run.started_at)
        if started is not None and started > cutoff:
            # 还在阈值内：可能是另一个进程真的在跑（多 worker），不能动它。
            continue
        run.status = "failed"
        run.error = "同步进程被中断（服务重启或超时），本次未完成"
        run.finished_at = now
        reaped_runs.append(run.run_no)
        touched.add(run.store_id)

    reaped_stores: list[str] = []
    for store in session.execute(select(Store).where(Store.sync_status == "running")).scalars().all():
        store.sync_status = "failed"
        store.last_error = "上次同步没有跑完（服务重启或超时），下一轮会自动重试"[:200]
        reaped_stores.append(store.code)

    session.flush()
    return {
        "runs": len(reaped_runs),
        "stores": len(reaped_stores),
        "run_nos": reaped_runs[:10],
        "store_codes": reaped_stores[:10],
        # `touched` 只用于日志排查：有 run 但店铺状态已经不是 running 的情况
        # 说明有人手工改过库，值得知道。
        "run_store_ids": sorted(touched)[:10],
    }
