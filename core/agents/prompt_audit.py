"""提示词变更审计。

**要解决的问题。** 提示词是文件，改它用的是编辑器和 git，不经过任何 API。
于是"这次结论为什么变了"里最关键的三个问题没有答案：

1. 线上这一版提示词，是什么时候换上去的？
2. 换成之前是什么样？
3. 是谁换的、有没有人批准？

`action_log` 里已有 `prompt_version` 和 `prompt_digest`，能证明"某次运行用的是哪个版本"，
但那是**运行侧**的记录。当 `v1.md` 被原地改掉、版本号仍是 `v1` 时，
两边的 `v1` 指向的是两段不同的文字，而库里没有任何一行能说明这次替换发生过。

**为什么不用 `ai_release` 解决。** 台账记的是"人主动登记：我要上线这一版，依据是某次评测"。
它是**声明**，不是**事实**：没人登记时它不会自己长出来。`AiRelease` 的注释里就写着
"没有独立的发布流水线可拦"。这里补的是另一半——文件层面的事实记录，
再和台账对账：**文件变了但没有对应发布记录**，才是真正该报警的信号。

**归属的三级来源**（按可信度降序），以及为什么必须显式区分：

1. `git`：`git log -1` 拿到该文件最后一次提交的作者与时间。开发机、CI 上有。
2. `git-dirty`：文件内容与该提交里的内容**不一致**——说明改完没提交。
   这和"已提交的 v2"是两件事，混在一起会让人以为改动经过评审。
3. `env`：镜像里没有 `.git`（Dockerfile 只 COPY 源码），由发布流水线注入
   `WH_DEPLOY_ACTOR`。
4. `unknown`：都没有。**明确写 unknown 而不是留空**——空值在对账时会被当成
   "没有记录"，而 unknown 是"记了一条：不知道谁改的"。这两件事必须分得开。
"""

from __future__ import annotations

import difflib
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.agents import prompts as prompts_mod
from core.agents.prompts import PromptTemplate, all_templates
from core.db.models import ActionLog, AiRelease, PromptSnapshot
from core.db.sequence import next_code
from core.ids import ulid

# diff 进 evidence 的上限。审计要能看出"改了哪几句"，不是要把整份提示词存两遍——
# 全文已经在 prompt_snapshot 里，这里超了就截断并注明去哪里看完整内容。
DIFF_LIMIT = 2000
DIFF_LINES = 40

DECISION_OF = {
    "registered": "prompt_registered",
    "changed": "prompt_changed",
    "added_version": "prompt_version_added",
}

KIND_OF_DECISION = {v: k for k, v in DECISION_OF.items()}


def _run_git(args: list[str]) -> str:
    """跑一条 git 命令，失败一律返回空串。

    审计不能因为"没装 git"或"仓库不在"就让启动失败：它是个旁路观察者，
    不是业务链路的一部分。查不到就退化成 unknown，这是设计好的降级，不是意外。
    """
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def attribute(template: PromptTemplate) -> tuple[str, str | None]:
    """返回 (来源, 归属人)。来源取值见模块文档的四级。

    先确认工作区内容是不是那次提交的内容：`git log -1` 给的是"最后一次涉及该文件的提交"，
    如果改完没提交，它会把上一次提交的作者算到这次改动头上——**记错人比记不到人更糟**，
    因为错的记录看起来同样可信。
    """
    # 走模块属性而不是导入时就绑定常量：测试要能把整个 modules 目录指到临时目录，
    # 单点可替换比"每个引用处都记得改"可靠。
    root = prompts_mod.MODULES_DIR.parent
    # 不能只判断 `root/.git` 是否存在：wh-agent 常常是上层仓库的一个子目录，
    # 那样项目根没有 .git，但文件确实被 git 管着——按 `.git` 判断会把整片归属
    # 都降级成 unknown，而 unknown 看起来和"真的查不到"一模一样。
    toplevel = _run_git(["-C", str(root), "rev-parse", "--show-toplevel"])
    if toplevel:
        repo = Path(toplevel)
        # git 要的是相对仓库根的路径；直接用相对项目根的路径，在嵌套仓库里会找不到文件
        try:
            path = (root / template.path).relative_to(repo).as_posix()
        except ValueError:
            path = template.path
        head = _run_git(["-C", str(repo), "log", "-1", "--format=%H|%an|%ae|%aI", "--", path])
        if head:
            parts = head.split("|", 3)
            if len(parts) == 4:
                commit, name, email, iso = parts
                person = f"{name} <{email}>"
                committed_blob = _run_git(["-C", str(repo), "rev-parse", f"{commit}:{path}"])
                worktree_blob = _run_git(["-C", str(repo), "hash-object", str(root / template.path)])
                if committed_blob and worktree_blob and committed_blob != worktree_blob:
                    return "git-dirty", f"{person} @ {iso}（提交后又被改过）"
                return "git", f"{person} @ {iso}"
    deploy_actor = os.environ.get("WH_DEPLOY_ACTOR", "").strip()
    if deploy_actor:
        return "env", deploy_actor
    return "unknown", None


def _diff(old: str, new: str, version: str) -> tuple[str | None, int, int]:
    """返回 (diff 文本, 新增行数, 删除行数)。"""
    lines = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"{version} 旧内容",
            tofile=f"{version} 新内容",
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    if not lines:
        # 指纹不同但 diff 为空：只可能是首尾空白差异。如实记下来，
        # 否则会出现"报告说变了、diff 是空的"这种自相矛盾。
        return "（仅空白差异，无可见行变化）", 0, 0
    text = "\n".join(lines[:DIFF_LINES])
    if len(lines) > DIFF_LINES or len(text) > DIFF_LIMIT:
        text = text[:DIFF_LIMIT] + "\n…（已截断，完整内容见 prompt_snapshot）"
    return text, added, removed


def _approved_release(session: Session, agent: str, version: str) -> str | None:
    """该版本有没有登记过发布。有就返回发布单号，没有返回 None。"""
    return session.execute(
        select(AiRelease.release_no)
        .where(
            AiRelease.agent == agent,
            AiRelease.prompt_version == version,
            AiRelease.status == "approved",
        )
        .order_by(AiRelease.created_at.desc(), AiRelease.id.desc())
        .limit(1)
    ).scalar()


def _write_audit(
    session: Session,
    template: PromptTemplate,
    kind: str,
    previous: PromptSnapshot | None,
    origin: str,
    who: str | None,
    scanned_by: str,
    now: datetime,
    release_no: str | None,
) -> None:
    diff_text: str | None = None
    added = removed = 0
    if previous is not None:
        diff_text, added, removed = _diff(previous.text, template.text, template.version)

    evidence: dict[str, Any] = {
        "agent": template.agent,
        "version": template.version,
        "path": template.path,
        "digest": template.digest,
        "previous_digest": previous.digest if previous else None,
        "size": len(template.text),
        "size_delta": len(template.text) - len(previous.text) if previous else None,
        "lines_added": added,
        "lines_removed": removed,
        "diff": diff_text,
        "origin": origin,
        "attribution": who,
        # 有变更、但台账里没有该版本的发布记录 —— 这才是真正要人看一眼的那一格
        "unregistered": bool(previous is not None and not release_no),
        "release_no": release_no,
        "scanned_by": scanned_by,
    }
    # `decision_by` 记的是"改了提示词的人"，不是"点了扫描按钮的人"（后者在 evidence 里）。
    # 查不到归属时才退回扫描发起人，并用 system: 前缀表明这是代记而不是本人操作。
    actor = (who or f"system:{scanned_by}")[:64]
    session.add(
        ActionLog(
            id=ulid(),
            log_no=next_code(session, "action_log", prefix="ALOG", width=6),
            decision=DECISION_OF[kind],
            decision_by=actor,
            decision_at=now,
            evidence=evidence,
            agent=template.agent,
            prompt_version=template.version,
            created_at=now,
        )
    )


def scan(
    session: Session,
    *,
    actor: str = "prompt-scan",
    write_audit: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """比对文件与登记表，登记新内容并为变化写审计。

    幂等：同一份内容扫第二次只刷新 `last_seen_at`，不重复写审计。
    这一点是硬要求——启动扫描会随每次部署跑，重复记账会把审计页淹掉，
    真出事那天反而没人愿意翻。

    时间用墙上时间而不是业务时钟：业务时钟可以时间旅行到上个月做演示，
    审计时间跟着它走，一次演示就能把"提示词是上周改的"写成"一个月前改的"。
    """
    now = now or datetime.now(UTC)
    # **必须先清缓存。** 扫描的语义是"以磁盘为准"，而 `resolve()` 为了不给每次运行
    # 加 IO 把模板缓存在进程里。不清缓存，运行期改完文件再调 `/ai/prompts/scan`，
    # 拿到的还是上次读到的正文——自己和自己比，永远 unchanged。
    # 这个坑只在"服务不重启"时出现，而手动扫描存在的理由恰恰就是不重启。
    prompts_mod.invalidate_cache()
    templates = all_templates()
    existing = list(session.execute(select(PromptSnapshot)).scalars())
    by_key = {(row.agent, row.version, row.digest): row for row in existing}

    history: dict[tuple[str, str], list[PromptSnapshot]] = {}
    for row in existing:
        history.setdefault((row.agent, row.version), []).append(row)

    report: dict[str, Any] = {
        "scanned": len(templates),
        "registered": [],
        "changed": [],
        "added_version": [],
        "unchanged": 0,
        "audited": 0,
        "missing_in_files": [],
    }

    for template in templates:
        key = (template.agent, template.version, template.digest)
        if key in by_key:
            row = by_key[key]
            row.last_seen_at = now
            # 同指纹说明两种算法对这份内容等价（比如它本来就没有 CRLF）。
            # 顺手把算法标记升上来：留着空值会让这一行在下次真实变更时被判定为
            # "不可比"，于是把一次改动记成"首次登记"——真变更反而漏掉了。
            if row.algo != prompts_mod.DIGEST_ALGO:
                row.algo = prompts_mod.DIGEST_ALGO
            report["unchanged"] += 1
            continue

        same_version = history.get((template.agent, template.version)) or []
        # 只有同一套指纹算法算出来的行才能用来判断"内容是否变了"。
        # 算法升级后（例如加了行尾归一化）旧行的指纹不可比，硬比会伪造出
        # 一批"提示词被偷改"的审计——那比不记录更糟，因为它会让人不再相信这张表。
        comparable = [row for row in same_version if row.algo == prompts_mod.DIGEST_ALGO]
        if comparable:
            kind = "changed"
            previous = max(comparable, key=lambda row: row.last_seen_at)
        elif same_version:
            kind = "registered"
            previous = None
        elif any(pair[0] == template.agent for pair in history):
            # 该 Agent 有别的版本，只是这一版没见过：新增版本，不是"内容被改"
            kind = "added_version"
            previous = None
        else:
            kind = "registered"
            previous = None

        origin, who = attribute(template)
        release_no = _approved_release(session, template.agent, template.version)
        row = PromptSnapshot(
            id=ulid(),
            agent=template.agent,
            version=template.version,
            digest=template.digest,
            text=template.text,
            size=len(template.text),
            path=template.path,
            origin=origin,
            origin_actor=(who or "")[:64] or None,
            first_seen_at=now,
            last_seen_at=now,
            algo=prompts_mod.DIGEST_ALGO,
        )
        session.add(row)
        history.setdefault((template.agent, template.version), []).append(row)

        report[kind].append(
            {
                "agent": template.agent,
                "version": template.version,
                "digest": template.digest,
                "previous_digest": previous.digest if previous else None,
                "origin": origin,
                "attribution": who,
                "release_no": release_no,
                "unregistered": bool(previous is not None and not release_no),
            }
        )
        if write_audit:
            _write_audit(session, template, kind, previous, origin, who, actor, now, release_no)
            report["audited"] += 1

    # 库里有、文件里没有：可能是正常回退（删掉 v2.md），也可能是有人把版本删了。
    # 不写审计（删文件本身没有"内容"可记），但要列出来——静默消失是审计的大忌。
    current_pairs = {(template.agent, template.version) for template in templates}
    for (agent, version), rows in sorted(history.items()):
        if (agent, version) not in current_pairs:
            report["missing_in_files"].append(
                {"agent": agent, "version": version, "digests": [row.digest for row in rows]}
            )

    session.flush()
    return report
