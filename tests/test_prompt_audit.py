"""提示词变更审计：登记、幂等、内容变更、新增版本、发布对账、归属降级。

这一层要回答的问题和运行侧留痕（`agent_run.prompt_digest`）不一样：
运行侧记的是"这次跑的是哪份内容"，这里记的是"这份内容是什么时候出现的、谁带来的"。
缺了它，`v1.md` 被原地改掉时，库里只会存在两个都叫 `v1` 的指纹，没有任何一行说明替换发生过。
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from core.agents import prompt_audit
from core.agents import prompts as prompts_mod
from core.db.models import ActionLog, AiRelease, PromptSnapshot
from core.db.sequence import next_code
from core.db.session import get_session
from core.ids import ulid

SOURCE = Path(__file__).resolve().parent.parent / "modules" / "inventory_risk" / "prompts"


@pytest.fixture(autouse=True)
def _fresh_snapshots(client):
    """每个用例从空登记表开始。

    依赖 `client` 不是为了用它，而是为了让建表先跑完——否则这里会在
    `prompt_snapshot` 还不存在时执行 delete。
    """
    _clear_snapshots()


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """把 modules 目录指到临时目录，只放一个 Agent 的提示词。

    直接改真实 `modules/` 会让用例之间互相污染（并行跑时更明显），
    而且一旦中途失败，仓库里就留下一份被改过的提示词。
    """
    dest = tmp_path / "inventory_risk" / "prompts"
    dest.mkdir(parents=True)
    # 刻意只复制 v1：新增版本类用例要从一个"只有 v1 的旧状态"出发，
    # 否则把真实目录的 v2 也拷进来，"再加一个 v2"会被当成同版本内容变更。
    for name in ("v1.md", "v1.meta.json"):
        shutil.copy(SOURCE / name, dest / name)
    monkeypatch.setattr(prompts_mod, "MODULES_DIR", tmp_path)
    prompts_mod.invalidate_cache()
    yield dest
    # 缓存是模块级的：不清会把临时目录的模板留给后面的用例
    prompts_mod.invalidate_cache()


def _scan(session, **kwargs):
    return prompt_audit.scan(session, actor="tester", **kwargs)


def _clear_snapshots() -> None:
    """清空登记表，让每个用例从"第一次扫描"开始。

    只清 `prompt_snapshot`，**不动 `action_log`**：那里有哈希链，删行会让后续
    链路校验报断链，把无关用例拖红。所以审计断言一律用"本次新增了多少"或
    "包含哪一类"，不去数总数——数总数在共享库上永远不可靠。
    """
    with get_session() as session:
        session.execute(delete(PromptSnapshot))
        session.commit()


def test_first_scan_registers_versions(reset):
    """首次扫描：每个模板登记一行，并各写一条 prompt_registered。"""
    reset()
    with get_session() as session:
        report = _scan(session)
        session.commit()
        assert report["registered"], report
        assert report["changed"] == []
        # 六个 Agent 各有 v1 / v2 两版：首次扫描既有"首次登记"，也有"新增版本"，
        # 两者都要写审计。只按 registered 计数会漏掉一半。
        assert report["audited"] == len(report["registered"]) + len(report["added_version"])
        assert session.execute(select(PromptSnapshot)).scalars().all()


def test_second_scan_is_idempotent(reset):
    """内容没变时只刷新 last_seen_at，不重复写审计。

    启动扫描会随每次部署跑。如果它每次都记一遍账，审计页会被"每天六条无关记录"淹掉，
    真出事那天反而没人愿意翻。
    """
    reset()
    with get_session() as session:
        _scan(session)
        session.commit()
        first = session.execute(select(ActionLog)).scalars().all()
        report = _scan(session)
        session.commit()
        second = session.execute(select(ActionLog)).scalars().all()
    assert report["registered"] == []
    assert report["unchanged"] == report["scanned"]
    assert report["audited"] == 0
    assert len(second) == len(first)


def test_content_change_is_detected_with_diff(reset, sandbox):
    """版本号不变、正文变了：必须识别为 changed，并留下可读的 diff。"""
    reset()
    with get_session() as session:
        _scan(session)
        session.commit()

        target = sandbox / "v1.md"
        original = target.read_text(encoding="utf-8")
        target.write_text(original + "\n6. **不得替客户承诺赔付**。\n", encoding="utf-8")
        prompts_mod.invalidate_cache()

        report = _scan(session)
        session.commit()
        assert [item["version"] for item in report["changed"]] == ["v1"]
        changed = report["changed"][0]
        assert changed["previous_digest"] != changed["digest"]
        assert changed["unregistered"] is True, "没有发布记录时必须标出来"

        log = session.execute(
            select(ActionLog).where(ActionLog.decision == "prompt_changed")
        ).scalar_one()
        evidence = log.evidence
        assert "不得替客户承诺赔付" in evidence["diff"]
        assert evidence["lines_added"] >= 1
        assert evidence["previous_digest"] == changed["previous_digest"]


def test_new_version_is_not_reported_as_change(reset, sandbox):
    """加一个 v2.md 是新版本，不是"v1 被改了"——两者混为一谈会让变更数虚高。"""
    reset()
    with get_session() as session:
        _scan(session)
        session.commit()

        (sandbox / "v2.md").write_text(
            "# v2\n\n" + (sandbox / "v1.md").read_text(encoding="utf-8"), encoding="utf-8"
        )
        prompts_mod.invalidate_cache()

        report = _scan(session)
        session.commit()
    assert report["changed"] == []
    assert [item["version"] for item in report["added_version"]] == ["v2"]


def test_unregistered_flag_clears_when_release_exists(reset, sandbox):
    """台账里有该版本的发布记录时，unregistered 必须变成 false。

    这条是整套机制的价值所在：文件变了但没人登记发布，才是真正要人解释的那一行。
    如果这个标记永远是 true，它就成了噪音，没人会再看。
    """
    reset()
    with get_session() as session:
        _scan(session)
        session.commit()

        session.add(
            AiRelease(
                id=ulid(),
                release_no=next_code(session, "ai_release", prefix="REL", width=6),
                agent="inventory_risk",
                prompt_version="v1",
                model="deepseek-chat",
                eval_run_no=None,
                verdict="pass",
                status="approved",
                reason="测试用发布",
                requested_by="tester",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

        (sandbox / "v1.md").write_text(
            (sandbox / "v1.md").read_text(encoding="utf-8") + "\n补充一句。\n", encoding="utf-8"
        )
        prompts_mod.invalidate_cache()
        report = _scan(session)
        session.commit()

    assert report["changed"][0]["release_no"] is not None
    assert report["changed"][0]["unregistered"] is False


def test_deleted_version_is_reported_not_silent(reset, sandbox):
    """文件被删掉时列进 missing_in_files：静默消失是审计最不该有的行为。"""
    reset()
    with get_session() as session:
        _scan(session)
        session.commit()

        (sandbox / "v2.md").write_text("# v2\n", encoding="utf-8")
        prompts_mod.invalidate_cache()
        _scan(session)
        session.commit()

        (sandbox / "v2.md").unlink()
        prompts_mod.invalidate_cache()
        report = _scan(session)
        session.commit()

    assert [
        (item["agent"], item["version"]) for item in report["missing_in_files"]
    ] == [("inventory_risk", "v2")]


def test_digest_normalizes_line_endings():
    """同一份提示词在 Windows(CRLF) 与 Linux(LF) 上必须算出同一个指纹。

    不归一化的后果不是"少一条审计"，而是每次跨环境部署都报一次"内容被改"，
    而实际一个字符都没动。误报比漏报更伤：它会让第一个值班的人把审计关掉。
    """
    from core.agents.prompts import DIGEST_ALGO, digest_of

    assert DIGEST_ALGO
    lf = "# 标题\n\n正文一\n正文二\n"
    crlf = lf.replace("\n", "\r\n")
    assert digest_of(lf) == digest_of(crlf)
    assert digest_of(lf) != digest_of(lf + "多一句\n")
    # 首尾空白不算内容：末尾多一个换行不值得记一条"提示词变更"
    assert digest_of(lf) == digest_of(lf + "\n\n")


def test_attribution_degrades_to_env_then_unknown(tmp_path, monkeypatch):
    """没有 git 时必须如实降级：先看部署注入的 actor，再退到 unknown。

    `unknown` 和空值是两件事：前者是"记了一条：不知道谁改的"，后者在对账时
    会被读成"没有这条记录"。混在一起，等于把一个已知的缺口藏起来。
    """
    template = prompts_mod.all_templates()[0]
    monkeypatch.setattr(prompts_mod, "MODULES_DIR", tmp_path)
    monkeypatch.delenv("WH_DEPLOY_ACTOR", raising=False)
    # 临时目录不在任何仓库里，rev-parse 会失败——这正是镜像里的情形
    assert prompt_audit.attribute(template) == ("unknown", None)

    monkeypatch.setenv("WH_DEPLOY_ACTOR", "ci-runner #42")
    assert prompt_audit.attribute(template) == ("env", "ci-runner #42")


def test_scan_endpoint_and_changes_endpoint(client, reset):
    """接口层：扫描能触发，变更历史能按 kind 读出来，且带 diff。"""
    reset()
    response = client.post("/api/v1/ai/prompts/scan")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["registered"], data

    changes = client.get("/api/v1/ai/prompts/changes")
    assert changes.status_code == 200, changes.text
    body = changes.json()["data"]
    assert body["items"], body
    # 共享库里还留着前面用例写的历史记录，所以只断言"包含登记类"，
    # 不去数总数——数总数在共享库上永远不可靠。
    assert "registered" in {item["kind"] for item in body["items"]}

    snapshots = client.get("/api/v1/ai/prompts/snapshots")
    assert snapshots.status_code == 200, snapshots.text
    summary = snapshots.json()["data"]["summary"]
    assert summary["contents"] >= 6
    assert summary["rewritten"] == []


def test_scan_requires_ai_govern(client, reset, as_role):
    """扫描是写动作，不能给只读角色开。"""
    reset()
    as_role("cs_agent")
    assert client.post("/api/v1/ai/prompts/scan").status_code == 403
