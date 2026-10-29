"""扩展性验收：新模块「只加不改」。

判据不是口头承诺，而是三条可执行的检查：
1. core/ 下没有任何文件 import 上层（modules / apps / mock）；
2. 占位模块能在不改 core 的前提下被注册，并以 enabled=false 暴露；
3. 每个 Agent 的 prompt 与工具白名单都存在，缺一个就装配失败。
"""

from __future__ import annotations

import ast
from pathlib import Path

import modules as modules_pkg
from core.agents.registry import list_agents
from core.tools.registry import catalog

ROOT = Path(__file__).resolve().parent.parent
SEVEN_SECTIONS = (
    "conclusion",
    "evidence",
    "hypotheses",
    "collaboration",
    "actions",
    "human_confirm",
    "risks_and_gaps",
    "review_plan",
)
UPPER_LAYERS = ("modules", "apps", "mock")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found


def test_core_never_imports_upper_layers():
    offenders = []
    for path in (ROOT / "core").rglob("*.py"):
        hit = _imports(path) & set(UPPER_LAYERS)
        if hit:
            offenders.append(f"{path.relative_to(ROOT)} → {sorted(hit)}")
    assert not offenders, "core 依赖了上层，扩展性被破坏：" + "; ".join(offenders)


def test_placeholder_module_is_registered_without_touching_core():
    names = {module.__name__.split(".")[-1] for module in modules_pkg.MODULES}
    assert "_example_inbound_forecast" in names

    agents = {item["name"]: item for item in list_agents()}
    assert "inbound_forecast" in agents, "占位模块的 Agent 未注册"
    assert agents["inbound_forecast"]["enabled"] is False, "占位模块默认必须关闭"


def test_every_agent_has_prompt_and_allowed_tools():
    """prompt 必须自己声明七段式结构与三条以上硬边界，否则等于没约束。"""
    catalog_names = {item["name"] for item in catalog()}
    for meta in list_agents():
        if not meta["enabled"]:
            continue
        name = meta["name"]
        prompt = ROOT / "modules" / name / "prompts" / "v1.md"
        assert prompt.exists(), f"{name} 缺少 prompt"
        text = prompt.read_text(encoding="utf-8")
        assert "七段" in text, f"{name} 的 prompt 未声明七段式结构"
        for section_cn in ("证据", "建议动作", "待人工确认", "风险与缺失", "复盘计划"):
            assert section_cn in text, f"{name} 的 prompt 未提到「{section_cn}」"
        # 每个 Agent 的禁区不同（A1 禁算数、A2 禁定性），但都必须有硬边界
        assert text.count("不得") + text.count("禁止") >= 3, f"{name} 的 prompt 边界不足三条"
        assert meta["allowed_tools"], f"{name} 没有工具白名单"
        missing = set(meta["allowed_tools"]) - catalog_names
        assert not missing, f"{name} 白名单里有未注册工具：{missing}"


def test_module_layout_is_discoverable():
    """新模块只要按 modules/<name>/{__init__,tools,agent}.py + prompts/v1.md 摆放即可接入。"""
    for module in modules_pkg.MODULES:
        base = Path(module.__file__).resolve().parent
        assert (base / "__init__.py").exists(), f"{base} 缺少 __init__.py"
    for meta in list_agents():
        if not meta["enabled"]:
            continue
        base = ROOT / "modules" / meta["name"]
        assert (base / "agent.py").exists(), f"{base} 缺少 agent.py"
        assert (base / "tools.py").exists(), f"{base} 缺少 tools.py"
