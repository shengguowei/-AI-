"""意图判定：把"这次调用在干什么"变成一个可用的管控维度。

为什么必须有这一层
------------------
按应用分额度只能回答"谁在花钱"，回答不了"钱花在哪件事上"。跨境电商里
一次客服回复约 300 token，一次选品分析能到 3 万 token，两者共用一个日额度时：

- 出事时无法归因（是文案生成循环了，还是客服量涨了？）
- 无法分别设闸（想限长文生成，又不想动客服）
- 超额降档会误伤质量敏感场景（分析类降成小模型，输出的是看起来对的废话）

所以意图不是"打标签做报表"，它有三处硬用途（见 policy）：
1. 单请求 token 天花板——挡住"一个 bug 循环把日额度一次烧光"；
2. 降档豁免——质量敏感的意图宁可报错也不给降档结果；
3. 意图日预算——单个业务烧超只掐它自己，不影响其他业务。

判定来源的信条：**宁可说"我不确定"，也不要猜一个高置信度**
----------------------------------------------------------------
四档来源，置信度递减，且必须全部落库（`intent_source` / `intent_confidence`
/ `intent_evidence`）。月底有人问"为什么这条算 analysis"，要能一句话答出来。

| source   | 依据                    | 置信度 |
|----------|-------------------------|--------|
| header   | `X-Hub-Intent` 显式声明 | 1.0    |
| mapping  | `X-Hub-Agent` → 意图表  | 0.9    |
| rule     | payload 结构与关键词    | 0.3–0.9|
| fallback | 无信号，归 chat         | 0.2    |

为什么不在这里上小模型分类器：分类器本身要花 token 和 50–200ms，还会引入
"判定器自己也可能挂"的故障面。规则命中率不够时再换，但要先用数据证明不够。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from apps.hub.db import Database

# 意图全集。顺序即控制台展示顺序。
INTENTS: tuple[str, ...] = (
    "classify",
    "extract",
    "reply",
    "translate",
    "copy",
    "analysis",
    "tool_use",
    "chat",
)

# 意图 → (中文名, 单请求 token 上限, 日预算, 预算超限动作, 是否允许降档)
#
# 两个默认值的方向是刻意选的，改之前先读理由：
#
# 1. budget_action 全部默认 `warn` 而不是 `reject`：意图预算第一天上线时没人知道
#    该给多少，直接 reject 会在业务高峰掐断正常调用。先观测一周，看清每个意图的
#    真实用量再改成 reject——这一步是运维动作，不该由默认值替人决定。
#
# 2. allow_downgrade 只对 `copy` 关掉。降档的代价是"质量降一档"，不降档的代价是
#    "额度耗尽即停摆"，后者更贵——所以分析类允许降档，靠响应头 `X-Hub-Overage:
#    degraded` 告诉调用方"这次结果不可信，别直接拿去用"。但 listing 文案是直接
#    发到平台上的，降档产出会当着买家的面出现，这类必须拦。
DEFAULT_POLICIES: dict[str, dict] = {
    # 打标：输入可能是一段评论，输出只有几个字。给 2000 已经非常宽松。
    "classify": {"label": "打标/分类", "cap": 2_000, "budget": 500_000, "action": "warn", "downgrade": 1},
    # 抽取：要输出结构化 JSON，比打标长，但不该超过 4000。
    "extract": {"label": "结构化抽取", "cap": 4_000, "budget": 1_000_000, "action": "warn", "downgrade": 1},
    # 客服回复：多语言 + 语气要求，中等长度。允许降档——买家在等，失败比平庸更糟。
    "reply": {"label": "客服/邮件回复", "cap": 4_000, "budget": 1_500_000, "action": "warn", "downgrade": 1},
    # 翻译：长文进来长文出去，上限要放宽。
    "translate": {"label": "翻译/本地化", "cap": 8_000, "budget": 1_000_000, "action": "warn", "downgrade": 1},
    # 文案：唯一不允许降档的意图——产出直接面对买家。
    "copy": {"label": "文案/listing", "cap": 8_000, "budget": 800_000, "action": "warn", "downgrade": 0},
    # 分析：本项目最贵的一类（风险/补货/选品），上下文长、要推理。
    "analysis": {"label": "风险/选品分析", "cap": 32_000, "budget": 1_200_000, "action": "warn", "downgrade": 1},
    # Agent 工具循环：一轮里可能带工具结果回灌，给 16000。
    "tool_use": {"label": "Agent 工具调用", "cap": 16_000, "budget": 1_000_000, "action": "warn", "downgrade": 1},
    # 通用问答：兜底档，不设太紧，否则误判会把正常请求挡在外面。
    "chat": {"label": "通用问答", "cap": 8_000, "budget": 1_000_000, "action": "warn", "downgrade": 1},
}

# agent 名 → 意图。
#
# 前 7 条是主系统 `modules/*` 里真实注册的 agent（`core/agents/registry.py`）。
# 它们全归 `analysis` 不是偷懒，而是刻意的：
#
# 意图描述的是**任务形态**（长上下文？要推理？输出长？），不是**业务归属**。
# 这 7 个 agent 的形态完全一样——都要把一批 SKU/单据喂进去、都要推理、输出都是
# 结构化结论，所以它们该受同一个单请求上限约束。想知道"哪个业务在烧钱"，
# 看 `hub_request.agent` 字段，那里有精确的区分度。
#
# 把意图做成业务维度的复制品，会导致 8 个意图变成 30 个，每个都要单独调参数——
# 那是把治理成本转嫁给运维，不是治理。
DEFAULT_AGENT_MAP: dict[str, str] = {
    # 主系统已注册的 7 个业务 agent
    "inventory_risk": "analysis",
    "aging_disposition": "analysis",
    "discrepancy": "analysis",
    "profit_attribution": "analysis",
    "returns_grading": "analysis",
    "sales_diagnosis": "analysis",
    "inbound_forecast": "analysis",
    # 通用调用方标识
    "assistant": "chat",
    "customer_service": "reply",
    "listing": "copy",
    "copywriter": "copy",
    "translator": "translate",
    "extractor": "extract",
    "classifier": "classify",
}

# 关键词表。刻意保持"短、可解释"：命中哪个词就是证据，要能给人看。
# 不做同义词扩展——扩得越多，误判越难解释。
KEYWORDS: dict[str, tuple[str, ...]] = {
    "classify": ("分类", "打标", "标签", "归类", "属于哪", "是否属于", "classify", "label", "category"),
    "extract": ("抽取", "提取", "解析出", "结构化", "字段名", "输出json", "extract", "parse"),
    "reply": ("回复", "客服", "买家", "邮件", "话术", "投诉", "退款", "reply", "customer service"),
    "translate": ("翻译", "译成", "译为", "本地化", "translate", "localization"),
    "copy": ("文案", "标题", "卖点", "详情页", "listing", "seo", "促销语", "广告语", "copywriting"),
    "analysis": ("分析", "风险", "预测", "补货", "选品", "建议", "评估", "趋势", "forecast", "risk"),
}

# 结构性信号：只有 `tools` 算硬证据——字段存在就是 Agent 循环，没有别的解释。
# 长度类信号（长上下文、大 max_tokens）刻意给低权重：它们只能提示"可能贵"，
# 提示不了"在干什么"。给了高权重会让"翻译 3000 条短句"被判成分析。
STRUCT_WEIGHTS: dict[str, float] = {
    "tool_use": 10.0,
}
HINT_WEIGHT = 0.5

# 一句话里命中多个词时，取分最高者；分差小于这个值就认为"判不准"，降到 chat。
AMBIGUITY_MARGIN = 0.5


@dataclass
class IntentResult:
    intent: str
    source: str
    confidence: float
    evidence: str = ""
    # 命中的全部候选，给排障用（只进日志，不进库）
    candidates: dict[str, float] = field(default_factory=dict)

    @property
    def header_value(self) -> str:
        return f"{self.intent};{self.source};{self.confidence:.2f}"


def _text_of(payload: dict) -> tuple[str, str]:
    """返回 (system 文本, 全部文本)。小写化，供关键词匹配。"""
    system_parts: list[str] = []
    all_parts: list[str] = []
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            text = " ".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        else:
            text = str(content or "")
        if message.get("role") == "system":
            system_parts.append(text)
        all_parts.append(text)
    return " ".join(system_parts).lower(), " ".join(all_parts).lower()


def classify(
    payload: dict,
    *,
    declared: str | None = None,
    agent: str | None = None,
    agent_map: dict[str, str] | None = None,
) -> IntentResult:
    """纯函数：给定请求与元信息，返回意图。

    顺序即优先级：显式声明 > agent 映射 > 结构/关键词规则 > 兜底。
    高优先级一旦命中就短路——不因为"关键词更强烈"而推翻调用方的显式声明，
    否则声明就失去意义（调用方会开始猜"我该怎么写才不被改判"）。
    """
    if declared:
        name = declared.strip().lower()
        if name in INTENTS:
            return IntentResult(name, "header", 1.0, f"header:{name}")
        # 声明了不认识的值：不报错、不静默套用。降级到规则，但证据里留痕，
        # 否则调用方会以为自己声明生效了。
        declared_note = f"unknown-header:{name}"
    else:
        declared_note = ""

    if agent and agent_map:
        mapped = agent_map.get(agent.strip().lower())
        if mapped in INTENTS:
            return IntentResult(mapped, "mapping", 0.9, f"agent:{agent}")

    system_text, all_text = _text_of(payload)
    chars = len(all_text)
    scores: dict[str, float] = {}
    evidence: list[str] = []

    # 1) 结构性信号：最硬，直接决定上限
    if payload.get("tools") or payload.get("tool_choice"):
        scores["tool_use"] = scores.get("tool_use", 0) + STRUCT_WEIGHTS["tool_use"]
        evidence.append("tools")

    # 2) 输出长度：要长输出的只可能是 copy 或 analysis。弱提示，不压过关键词。
    max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens")
    if isinstance(max_tokens, int) and max_tokens >= 2_000:
        scores["copy"] = scores.get("copy", 0) + HINT_WEIGHT
        scores["analysis"] = scores.get("analysis", 0) + HINT_WEIGHT
        evidence.append(f"max_tokens={max_tokens}")

    # 3) 长上下文：同样是弱提示。它说明"输入很贵"，不说明"在做什么"。
    if chars > 6_000:
        scores["analysis"] = scores.get("analysis", 0) + HINT_WEIGHT
        evidence.append(f"chars={chars}")

    # 4) 关键词：每命中一个词 +1，同一词重复命中不重复加分（避免刷分）
    for intent, words in KEYWORDS.items():
        hits = [word for word in words if word in all_text]
        if hits:
            scores[intent] = scores.get(intent, 0) + len(hits)
            evidence.append(f"{intent}:{'|'.join(hits[:3])}")

    if not scores:
        return IntentResult("chat", "fallback", 0.2, declared_note or "no-signal", {})

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    top_intent, top_score = ranked[0]
    # 分差太小说明这句话同时像两件事：这时候硬判一个，错得还有自信。
    # 归到 chat（不设太紧的档位）比归错到 analysis 安全。
    if len(ranked) > 1 and top_score - ranked[1][1] < AMBIGUITY_MARGIN:
        return IntentResult("chat", "rule", 0.35, f"ambiguous:{top_intent}/{ranked[1][0]}", dict(ranked))

    confidence = min(0.9, 0.35 + 0.12 * top_score)
    note = declared_note + (";" if declared_note and evidence else "") + ";".join(evidence[:3])
    return IntentResult(top_intent, "rule", round(confidence, 2), note, dict(ranked))


class IntentService:
    """策略与映射的读取入口，带短 TTL 缓存。

    为什么缓存：策略表几乎不变，但每请求查一次 SQLite 会与写队列争读者；
    30 秒的陈旧窗口对"改限额"完全可接受——改完 30 秒内生效，比每请求查库便宜。
    """

    def __init__(self, db: Database, *, ttl_seconds: float = 30.0) -> None:
        self.db = db
        self.ttl = ttl_seconds
        self._policies: dict[str, dict] = {}
        self._agent_map: dict[str, str] = {}
        self._loaded_at = 0.0

    def _load(self, *, force: bool = False) -> None:
        if not force and self._policies and (time.monotonic() - self._loaded_at) < self.ttl:
            return
        self._policies = self.db.get_intent_policies()
        self._agent_map = self.db.get_intent_map()
        self._loaded_at = time.monotonic()

    def invalidate(self) -> None:
        """管理端改完策略后立刻清缓存，免得运维改完看不到效果又改一遍。"""
        self._policies = {}
        self._loaded_at = 0.0

    def policies(self) -> dict[str, dict]:
        self._load()
        return self._policies

    def agent_map(self) -> dict[str, str]:
        self._load()
        return self._agent_map

    def policy_of(self, intent: str) -> dict:
        """未知意图回落到 chat 档：新增意图名但没配策略时，不能放行到"无限额"。"""
        policies = self.policies()
        return policies.get(intent) or policies.get("chat") or {}

    def resolve(self, payload: dict, *, declared: str | None, agent: str | None) -> IntentResult:
        result = classify(payload, declared=declared, agent=agent, agent_map=self.agent_map())
        policy = self.policy_of(result.intent)
        # 策略被停用（enabled=0）时视同未知意图：仍然记账，但不施加该意图的限额。
        if policy and not int(policy.get("enabled", 1)):
            return IntentResult("chat", result.source, result.confidence, f"{result.evidence};disabled->chat")
        return result
