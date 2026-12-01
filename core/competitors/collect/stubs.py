"""两个桩适配器：`http_api`（官方/第三方数据 API）与 `rpa`（浏览器自动化）。

**只出形状，不出实现**。仓库里放一份能跑的抓取脚本，等于把 ToS 风险固化进版本历史，
而它跟"指标口径能不能站住"这件事毫无关系——实现要等法务与官方 API 的口径都清楚。

两条不可越的线（写在这里，因为最容易被"先跑通再说"越过）：
- 不放任何"看起来能跑"的占位实现（读本地样本 / 返回假数据）：假数据会顺着指标
  一路进报告，而报告是要签字的；
- 不提供伪造 UA、打码、代理轮换的钩子：绕过的不是技术门槛，是对方明确的拒意。
"""

from __future__ import annotations

from core.competitors.collect.base import (
    COLLECTOR_UNCONFIGURED,
    CollectorHealth,
    CollectRequest,
    CollectResult,
)
from core.errors import collect_not_implemented


class _StubCollector:
    """桩的共同行为：探活如实说"没配"，真调用就 501。"""

    name = ""
    requires_network = True

    def probe(self) -> CollectorHealth:
        return CollectorHealth(
            name=self.name,
            status=COLLECTOR_UNCONFIGURED,
            detail="P2 实现：官方 API 与合规口径确认后接（01_方案.md §4.1）",
            requires_network=True,
        )

    def collect(self, request: CollectRequest) -> CollectResult:
        raise collect_not_implemented(self.name)


class HttpApiCollector(_StubCollector):
    """走官方或第三方数据 API。优先实现这一个：有合同与配额，失败方式可枚举。"""

    name = "http_api"


class RpaCollector(_StubCollector):
    """浏览器自动化（影刀 / Playwright）。

    排在 API 之后不是技术原因：RPA 的每一次运行都在对方页面上留下痕迹，
    属于"对端明确不欢迎"的那一类，只在拿不到 API 且法务放行时才考虑。
    """

    name = "rpa"
