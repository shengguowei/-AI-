"""LLM 出口的热路由：中台 ↔ 直连，不重启切换。

背景：`.env` 里的 `LLM_BASE_URL` 一旦指向中台，中台故障时唯一的止损手段就是
"改配置 + 重启"。故障现场改配置再重启，既慢又容易改错（而且重启会打断正在跑的
Agent）。这里把出口做成**运行时可切**的：

- `hub`    —— 只走中台；
- `direct` —— 只走供应商直连（中台维护/故障时用）；
- `auto`   —— 默认。中台健康就走中台；连续失败到阈值自动切直连，恢复后自动切回。

三条刻意的约束：
1. **没有配直连地址就不假装有降级**。`auto` 在缺少 `LLM_DIRECT_BASE_URL` 时退化为
   "只走中台"，并在状态里写明原因——一个假的 fallback 比没有 fallback 更危险。
2. **切回比切走更难**。切走要 3 次失败，切回要连续 6 次成功。故障恢复期通常伴随
   抖动，用对称阈值会让出口在两个模式之间来回跳。
3. **状态落文件**。重启后沿用上次的模式，而不是默默回到 auto——否则"手工切到直连
   排查问题"会被一次重启悄悄撤销。

注意这一层只管**出口地址**，不碰模型选择：选哪个模型仍由 `routing.py` 决定。
两者混在一起会让"为什么这次用了便宜模型"变成两个原因叠加，排查时说不清。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from core.config import Settings

log = logging.getLogger("wh.route")

MODES = ("auto", "hub", "direct")
DEFAULT_STATE_FILE = Path("data") / "llm_route.json"

# 探测节奏与迟滞参数。20s 一轮：比中台自身的 60s 对账快，又不至于把健康检查变成负担。
PROBE_SECONDS = 20
FAIL_THRESHOLD = 3
RECOVER_THRESHOLD = 6
PROBE_TIMEOUT = 2.0


@dataclass
class RouteState:
    mode: str = "auto"
    active: str = "hub"
    reason: str = "初始状态"
    changed_at: str = ""
    hub_failures: int = 0
    hub_successes: int = 0
    last_probe_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def health_url(base_url: str) -> str:
    """`http://host:8088/v1` → `http://host:8088/healthz`。

    中台的 OpenAI 兼容前缀是 `/v1`，健康检查在根上。这里按后缀推，而不是要求
    再配一个 `LLM_HEALTH_URL`：能少一个必须填对的字段，就少一处配错的机会。
    """
    trimmed = base_url.rstrip("/")
    if trimmed.endswith("/v1"):
        trimmed = trimmed[: -len("/v1")]
    return trimmed + "/healthz"


class LlmRoute:
    def __init__(self, settings: Settings) -> None:
        self.hub_base = (settings.llm_base_url or "").rstrip("/")
        self.hub_key = settings.llm_api_key or ""
        self.direct_base = (getattr(settings, "llm_direct_base_url", "") or "").rstrip("/")
        self.direct_key = getattr(settings, "llm_direct_api_key", "") or ""
        self.state_file = Path(getattr(settings, "llm_route_state_file", "") or DEFAULT_STATE_FILE)
        self._lock = threading.RLock()
        self._probe_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.state = self._load()
        # 没配直连时，把 mode 归一到 hub，避免状态里出现一个永远无法生效的 auto
        if self.state.mode in ("auto", "direct") and not self.direct_base:
            self.state.mode = "hub"
            self.state.active = "hub"
            self.state.reason = "未配置 LLM_DIRECT_BASE_URL，只能走中台"

    # ---- 持久化 -------------------------------------------------------
    def _load(self) -> RouteState:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            configured = os.getenv("LLM_ROUTE_MODE", "auto").strip().lower()
            mode = configured if configured in MODES else "auto"
            return RouteState(mode=mode, active="hub" if mode != "direct" else "direct", reason="配置文件不存在，按环境变量初始化")
        state = RouteState()
        for key, value in raw.items():
            if hasattr(state, key):
                setattr(state, key, value)
        if state.mode not in MODES:
            state.mode = "auto"
        return state

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(self.state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:  # 落盘失败不能挡住业务，但必须留痕
            log.warning("路由状态落盘失败（不影响本次调用）：%s", exc)

    # ---- 解析 ---------------------------------------------------------
    def resolve(self) -> tuple[str, str]:
        """返回 (base_url, api_key)。"""
        with self._lock:
            if self.state.mode == "direct" and self.direct_base:
                return self.direct_base, self.direct_key
            if self.state.mode == "auto" and self.state.active == "direct" and self.direct_base:
                return self.direct_base, self.direct_key
            return self.hub_base, self.hub_key

    def is_direct(self) -> bool:
        base, _ = self.resolve()
        return bool(self.direct_base) and base == self.direct_base

    def snapshot(self) -> dict:
        with self._lock:
            data = self.state.to_dict()
        data["hub_base"] = self.hub_base
        data["direct_configured"] = bool(self.direct_base)
        data["can_fallback"] = bool(self.hub_base and self.direct_base)
        data["probe_interval_s"] = PROBE_SECONDS
        data["fail_threshold"] = FAIL_THRESHOLD
        data["recover_threshold"] = RECOVER_THRESHOLD
        return data

    # ---- 人工切换 -----------------------------------------------------
    def set_mode(self, mode: str, *, actor: str = "", reason: str = "") -> dict:
        mode = (mode or "").strip().lower()
        if mode not in MODES:
            raise ValueError(f"mode 只能是 {'/'.join(MODES)}")
        if mode == "direct" and not self.direct_base:
            raise ValueError("未配置 LLM_DIRECT_BASE_URL，无法切到直连")
        with self._lock:
            previous = self.state.mode
            self.state.mode = mode
            # 手工切到 auto 时从"当前出口"继续，避免立刻打一次不必要的抖动
            if mode == "auto" and not self.direct_base:
                self.state.active = "hub"
            self.state.reason = f"人工切换：{reason or '未说明'}" + (f"（{actor}）" if actor else "")
            self.state.changed_at = _now()
            self.state.hub_failures = 0
            self.state.hub_successes = 0
            self._save()
            log.warning("LLM 出口切换：%s → %s（%s）", previous, mode, actor or "unknown")
            # 切到 auto 必须把探测线程拉起来。进程启动时如果锁定在 hub / direct，
            # 线程根本没起过；不在这里补启，PUT auto 之后会得到一个"声明能自动降级、
            # 实际上永远不降级"的出口——比没有这个功能更难查。
            if mode == "auto":
                self.start_probe_loop()
            return self.snapshot()

    # ---- 自动探测 -----------------------------------------------------
    def record_probe(self, ok: bool) -> str | None:
        """记录一次中台健康探测结果；发生切换时返回新的 active，否则 None。

        测试直接调它，不需要真的起一个中台——探测逻辑的正确性不该依赖网络。
        """
        with self._lock:
            self.state.last_probe_at = _now()
            if self.state.mode != "auto" or not self.direct_base:
                return None
            if ok:
                self.state.hub_failures = 0
                self.state.hub_successes += 1
                if self.state.active == "direct" and self.state.hub_successes >= RECOVER_THRESHOLD:
                    self.state.active = "hub"
                    self.state.reason = f"中台连续 {self.state.hub_successes} 次探测正常，切回中台"
                    self.state.changed_at = _now()
                    self._save()
                    log.warning("LLM 出口自动切回中台")
                    return "hub"
                return None
            self.state.hub_successes = 0
            self.state.hub_failures += 1
            if self.state.active == "hub" and self.state.hub_failures >= FAIL_THRESHOLD:
                self.state.active = "direct"
                self.state.reason = f"中台连续 {self.state.hub_failures} 次探测失败，切到直连"
                self.state.changed_at = _now()
                self._save()
                log.error("LLM 中台不可用，自动切到直连：%s", self.state.reason)
                return "direct"
            return None

    def probe_once(self) -> bool:
        """同步探一次中台健康。异常一律视为不健康——探测本身不该抛出。"""
        url = health_url(self.hub_base)
        if not url or url == "/healthz":
            return False
        try:
            with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as response:
                if response.status != 200:
                    return False
                body = json.loads(response.read().decode("utf-8") or "{}")
                return bool(body.get("ok", False))
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def start_probe_loop(self) -> None:
        """启动后台探测线程（幂等）。只有 auto + 配了直连才需要。"""
        with self._lock:
            if self._probe_thread is not None and self._probe_thread.is_alive():
                return
            if self.state.mode != "auto" or not self.direct_base:
                return
            self._stop.clear()
            self._probe_thread = threading.Thread(target=self._loop, name="llm-route-probe", daemon=True)
            self._probe_thread.start()

    def stop_probe_loop(self) -> None:
        self._stop.set()

    def probe_running(self) -> bool:
        """探测线程是否在跑。判断"自动降级到底生效了没有"靠这个，不靠 `mode`。"""
        thread = self._probe_thread
        return thread is not None and thread.is_alive()

    def _loop(self) -> None:
        while not self._stop.wait(PROBE_SECONDS):
            try:
                self.record_probe(self.probe_once())
            except Exception as exc:  # 单轮异常不能让线程死掉
                log.warning("路由探测异常：%s", exc)


_ROUTE: LlmRoute | None = None
_ROUTE_KEY: tuple[str, str] | None = None
_ROUTE_LOCK = threading.Lock()


def get_route(settings: Settings) -> LlmRoute:
    """按 (中台地址, 直连地址) 取单例。

    用配置内容而不是对象身份做 key：测试会反复构造 Settings，
    按 id 缓存会拿到上一次的实例；按内容缓存则"配置一样就复用"。
    """
    global _ROUTE, _ROUTE_KEY
    key = ((settings.llm_base_url or "").rstrip("/"), (getattr(settings, "llm_direct_base_url", "") or "").rstrip("/"))
    with _ROUTE_LOCK:
        if _ROUTE is None or _ROUTE_KEY != key:
            _ROUTE = LlmRoute(settings)
            _ROUTE_KEY = key
        return _ROUTE


def reset_route() -> None:
    """测试用：丢掉单例，避免用例之间共享路由状态。"""
    global _ROUTE, _ROUTE_KEY
    with _ROUTE_LOCK:
        if _ROUTE is not None:
            _ROUTE.stop_probe_loop()
        _ROUTE = None
        _ROUTE_KEY = None
