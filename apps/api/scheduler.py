"""店铺定时同步的调度入口（apps 层）。

**为什么调度线程不在 `core/stores/schedule.py` 里。** core 不能 import apps
（`pyproject.toml` 的 import-linter 契约），而定时同步必须写审计；审计的唯一写入口
是 `apps/api/audit.py`。把线程放在 apps 层，core 只保留"谁到期、怎么跑"的纯逻辑，
两边都不用为了这个功能破一次分层。

线程本身刻意做得很薄：
- `tick()` 可被直接调用（测试与 `POST /stores/sync-due` 都走它），不必等 300 秒；
- 单轮异常只记 warning，线程不死——调度线程死掉是**静默故障**，
  页面上只会表现为"所有店都不再自动同步"，没有任何报错指向它；
- `start()` 幂等、`stop()` 只置事件不 join：进程退出时不该为了等一次平台请求而卡住。

多 worker 部署的重复执行问题在 `core/stores/schedule.py` 的模块注释里写了结论：
只让一个进程开 `STORE_AUTO_SYNC`，或全部关掉改用外部 cron 调同一个入口。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from apps.api import audit
from apps.api.deps import RequestCtx
from core.clock import DbClock
from core.competitors.collect import jobs
from core.config import Settings
from core.db.session import session_scope
from core.ids import ulid
from core.stores import schedule

log = logging.getLogger("wh.store_scheduler")

ACTOR = "system:scheduler"


def system_ctx(session, settings: Settings) -> RequestCtx:
    """调度线程用的"上下文"。

    `role="system"`、`permissions` 为空：它不是某个人的身份，也不该被当成能通过
    权限判定。审计里 `decision_by=system:scheduler` 能让人一眼分出
    "这是定时跑的，不是谁点的"。
    """
    return RequestCtx(
        session=session,
        clock=DbClock(session),
        settings=settings,
        actor=ACTOR,
        role="system",
        trace_id=ulid(),
    )


def run_due(ctx: RequestCtx) -> dict[str, Any]:
    """跑一轮到期同步。路由与线程共用这一个函数。

    审计在 `on_run` 回调里写，与 `POST /{code}/sync` 用同一组 `decision`
    和同一份 evidence 字段：否则审计页把"人点的同步"和"定时跑的同步"
    记录成两种形状，按店铺筛选时会漏掉一半。
    """

    def on_run(store, run: dict[str, Any]) -> None:
        audit.record(
            ctx,
            "store_sync_triggered",
            {
                "store": store.code,
                "run_no": run["run_no"],
                "kind": run["kind"],
                "status": run["status"],
                "rows_in": run["rows_in"],
                "rows_updated": run["rows_updated"],
                "trigger": run["trigger"],
            },
        )
        if run["token_refreshed"]:
            audit.record(
                ctx,
                "store_token_refreshed",
                {"store": store.code, "trigger": "schedule", "run_no": run["run_no"]},
            )

    return schedule.sync_due(
        ctx.session, ctx.clock, ctx.settings, actor=ctx.actor, on_run=on_run
    )


class StoreScheduler:
    """进程内的同步巡检线程。**不保证只跑一次**，见模块注释。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_result: dict[str, Any] | None = None
        self.last_error = ""

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="store-sync-scheduler", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def tick(self) -> dict[str, Any]:
        """跑一轮并提交。异常向外抛，由调用方决定记日志还是返回 500。"""
        with session_scope() as session:
            ctx = system_ctx(session, self.settings)
            result = run_due(ctx)
        self.last_result = result
        if result["attempted"]:
            log.info(
                "定时同步：到期 %s 家，成功 %s，失败 %s，跳过 %s",
                result["attempted"],
                result["synced"],
                result["failed"],
                result["skipped"],
            )
        return result

    def _loop(self) -> None:
        # 第一轮不立刻跑：服务刚启动时 bootstrap 正在收尾，此时并发起平台请求
        # 只会让启动更慢，而"晚一个 tick"对按小时计的同步节奏没有影响。
        while not self._stop.wait(max(self.settings.store_sync_tick_seconds, 10)):
            try:
                self.tick()
                self.last_error = ""
            except Exception as exc:  # noqa: BLE001 - 单轮异常不能让线程死掉
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("定时同步这一轮失败：%s", exc)


# ---- 竞品采集作业 -----------------------------------------------------------
#
# 与店铺调度同一个形状，但**没有复用同一个类**：两者的 tick 间隔、开关、
# 失败后果都不同（店铺同步失败会自愈，采集失败会一直烧配额），共用循环只会
# 让"关掉采集但留着店铺同步"变成一次条件判断。重复这 40 行，换两处独立可关。


def run_collect_due(ctx: RequestCtx) -> dict[str, Any]:
    """跑一轮到期采集作业。路由与线程共用这一个函数。

    审计写在 `on_run` 回调里：定时跑与人点的跑记同一个 decision，区别只在
    `trigger` 字段——否则审计页按作业筛选时，两种触发会各占一半、谁也看不全。
    """

    def on_run(job, run: dict[str, Any]) -> None:
        audit.record(
            ctx,
            "competitor_collect_run",
            {
                "job_no": job.job_no,
                "run_no": run["run_no"],
                "trigger": run["trigger"],
                "status": run["status"],
                "targets_total": run["targets_total"],
                "snapshots_new": run["snapshots_new"],
                "snapshots_existing": run["snapshots_existing"],
                "error": run["error"],
            },
        )

    return jobs.run_due(
        ctx.session, ctx.clock, ctx.settings, actor=ctx.actor, on_run=on_run
    )


class CompetitorCollectScheduler:
    """进程内的采集巡检线程。**默认不启动**（见 Settings 里那段理由）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_result: dict[str, Any] | None = None
        self.last_error = ""

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="competitor-collect-scheduler", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def tick(self) -> dict[str, Any]:
        with session_scope() as session:
            ctx = system_ctx(session, self.settings)
            result = run_collect_due(ctx)
        self.last_result = result
        if result["attempted"]:
            log.info(
                "采集作业：到期 %s 个，成功 %s，部分 %s，失败 %s，新增快照 %s 天",
                result["attempted"],
                result["ok"],
                result["partial"],
                result["failed"],
                result["snapshots_new"],
            )
        return result

    def _loop(self) -> None:
        while not self._stop.wait(max(self.settings.competitor_collect_tick_seconds, 30)):
            try:
                self.tick()
                self.last_error = ""
            except Exception as exc:  # noqa: BLE001 - 单轮异常不能让线程死掉
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("采集作业这一轮失败：%s", exc)
