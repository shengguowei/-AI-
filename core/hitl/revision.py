"""人工修订（HITL Edit）：让业务人员能改 Agent 的结论与动作，而不是只能同意或驳回。

为什么不能直接改 `agent_run.output`：
1. 审计要求原始输出不可变，否则"模型说了什么"这件事就失去了证据价值；
2. 改数必须留依据，否则事后无法判断这个数字是模型算的还是人改的；
3. 并发下两个人同时改，后提交的会静默覆盖前一个。

所以这里做成一次受修订：乐观锁 + 必填理由 + 修订后重新过校验 + 完整前后快照。
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.agents.output import ActionItem, AgentOutput, Evidence, validate_output
from core.db.models import ActionRequest, AgentRun, Approval, OutputRevision
from core.db.sequence import format_code, next_value
from core.errors import ApiError, not_found
from core.ids import ulid

MIN_REASON_LEN = 8
PROTECTED_ACTION_STATUS = ("executed", "succeeded")

SUPPORTED_OPS = (
    "set_conclusion",
    "append_conclusion",
    "update_action",
    "add_action",
    "remove_action",
    "add_evidence",
    "remove_evidence",
    "add_human_confirm",
    "remove_human_confirm",
    "add_risk",
    "update_review_plan",
    "annotate",
)


def current_revision_no(session: Session, run_id: str) -> int:
    value = session.execute(
        select(func.max(OutputRevision.revision_no)).where(OutputRevision.run_id == run_id)
    ).scalar_one()
    return int(value or 0)


def list_revisions(session: Session, run_id: str) -> list[OutputRevision]:
    return list(
        session.execute(
            select(OutputRevision).where(OutputRevision.run_id == run_id).order_by(OutputRevision.revision_no)
        ).scalars().all()
    )


def _bad(message: str, **details: Any) -> ApiError:
    return ApiError(422, "WH-422-REVISION_INVALID", message, details)


def _find_action(actions: list[dict[str, Any]], pointer: dict[str, Any]) -> int:
    if "index" in pointer:
        index = int(pointer["index"])
        if index < 0 or index >= len(actions):
            raise _bad("动作下标越界", index=index, total=len(actions))
        return index
    action_id = pointer.get("action_id")
    if action_id:
        for index, item in enumerate(actions):
            if item.get("action_id") == action_id:
                return index
    raise _bad("动作定位失败：需要 index 或 action_id", pointer=pointer)


def _rebuild_action_request(
    session: Session,
    *,
    run_id: str,
    revision_no: int,
    action: dict[str, Any],
    action_type: str,
    editor: str,
    snapshot_version: str,
    now: datetime,
) -> dict[str, Any]:
    """把人工新增/修改过的动作落成受审批约束的 ActionRequest。

    已执行的动作不允许改（只能追加补偿动作），否则等于篡改已发生的事实。
    """
    from core.gate import approval as approval_gate

    business_key = f"{run_id}:rev{revision_no}:{action_type}"
    key = f"manual:{business_key}:{ulid()[:8]}"
    seq = next_value(session, "action.manual")
    record = ActionRequest(
        id=ulid(),
        action_no=format_code("ACT-M", seq),
        action_type=action_type,
        agent="manual",
        run_id=run_id,
        payload=action,
        status="pending",
        risk_level="medium",
        requires_approval=True,
        idempotency_key=key,
        snapshot_version=snapshot_version,
        created_at=now,
    )
    session.add(record)
    session.flush()
    approval = approval_gate.create_approval(
        session,
        approval_no=format_code("APR-M", seq, middle=now.strftime("%Y%m%d")),
        biz_type=action_type,
        biz_id=record.id,
        requested_by=editor,
        snapshot_version=snapshot_version,
        amount=None,
        currency="USD",
        now=now,
    )
    record.approval_id = approval.id
    session.flush()
    return {
        "action_id": record.id,
        "action_no": record.action_no,
        "approval_no": approval.approval_no,
        "source": "manual",
    }


def _supersede_approval(session: Session, action: ActionRequest, *, editor: str, reason: str, now: datetime) -> str | None:
    """动作参数被人工改过，原审批单必须作废重签——否则审批人批的是旧数字。"""
    if not action.approval_id:
        return None
    approval = session.get(Approval, action.approval_id)
    if approval is None or approval.status != "pending":
        return None
    approval.status = "superseded"
    approval.decided_by = editor
    approval.decided_at = now
    approval.reject_reason = f"人工修订导致重签：{reason}"[:200]
    session.flush()
    return approval.approval_no


def apply_revision(
    session: Session,
    *,
    run_id: str,
    ops: list[dict[str, Any]],
    reason: str,
    editor: str,
    role: str,
    expected_revision: int,
    now: datetime | None = None,
) -> OutputRevision:
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON_LEN:
        raise ApiError(
            400,
            "WH-400-INVALID_ARGUMENT",
            f"修订理由至少 {MIN_REASON_LEN} 个字，便于事后追溯",
            {"field": "reason", "min_length": MIN_REASON_LEN},
        )
    if not ops:
        raise ApiError(400, "WH-400-INVALID_ARGUMENT", "修订内容为空", {"field": "ops"})

    run = session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行记录", run_id)
    if run.status == "running":
        raise ApiError(409, "WH-409-STATE_CONFLICT", "运行尚未结束，不能修订", {"run_id": run_id})

    latest = current_revision_no(session, run_id)
    if int(expected_revision) != latest:
        raise ApiError(
            409,
            "WH-409-VERSION_CONFLICT",
            f"输出已被他人修改（当前版本 r{latest}），请刷新后重试",
            {"expected": expected_revision, "actual": latest},
        )

    before = copy.deepcopy(run.output or {})
    work = copy.deepcopy(before)
    diff: list[dict[str, Any]] = []
    moment = now or datetime.now(UTC)
    revision_no = latest + 1
    affected: list[dict[str, Any]] = []
    cleared_approvals: list[str] = []

    for raw_op in ops:
        op = (raw_op or {}).get("op")
        if op not in SUPPORTED_OPS:
            raise _bad(f"不支持的修订操作：{op}", supported=list(SUPPORTED_OPS))
        payload = raw_op.get("value", raw_op)

        if op == "set_conclusion":
            text = str(payload.get("conclusion", "")).strip()
            if not text:
                raise _bad("结论不能为空")
            diff.append({"op": op, "before": work.get("conclusion"), "after": text})
            work["conclusion"] = text

        elif op == "append_conclusion":
            extra = str(payload.get("text", "")).strip()
            if not extra:
                raise _bad("追加内容不能为空")
            diff.append({"op": op, "before": work.get("conclusion"), "after": f"{work.get('conclusion', '')}\n{extra}"})
            work["conclusion"] = f"{work.get('conclusion', '')}\n{extra}".strip()

        elif op == "update_action":
            index = _find_action(work.get("actions") or [], payload)
            action = work["actions"][index]
            before_action = copy.deepcopy(action)
            for field in ("action", "qty", "arrival_date", "priority", "status"):
                if field in payload:
                    action[field] = payload[field]
            if "cost" in payload:
                cost = payload["cost"]
                if isinstance(cost, dict) and not cost.get("currency"):
                    raise _bad("金额必须带币种", action=action.get("action"))
                action["cost"] = cost
            if str(action.get("status")) in PROTECTED_ACTION_STATUS:
                raise ApiError(
                    409,
                    "WH-409-STATE_CONFLICT",
                    "已执行的动作不能修改，请新增补偿动作",
                    {"action_id": action.get("action_id")},
                )
            action["status"] = "draft"
            diff.append({"op": op, "target": action.get("action_id") or index, "before": before_action, "after": action})
            # 已落库的动作：同步参数并作废原审批
            action_id = before_action.get("action_id")
            if action_id:
                record = session.get(ActionRequest, action_id)
                if record is not None:
                    if record.status in ("executed", "succeeded"):
                        raise ApiError(
                            409,
                            "WH-409-STATE_CONFLICT",
                            "动作已执行，不能修改",
                            {"action_id": action_id, "status": record.status},
                        )
                    record.payload = dict(record.payload or {}) | {
                        k: action.get(k) for k in ("action", "qty", "arrival_date", "priority") if k in action
                    }
                    cleared = _supersede_approval(session, record, editor=editor, reason=reason, now=moment)
                    if cleared:
                        cleared_approvals.append(cleared)
                    affected.append({"action_id": action_id, "change": "updated", "approval_cleared": cleared})

        elif op == "add_action":
            text = str(payload.get("action", "")).strip()
            if not text:
                raise _bad("新增动作必须描述内容")
            item = {
                "action_id": None,
                "priority": int(payload.get("priority", 1)),
                "action": text,
                "qty": payload.get("qty"),
                "arrival_date": payload.get("arrival_date"),
                "cost": payload.get("cost"),
                "cash_occupancy": payload.get("cash_occupancy"),
                "needs_approval": True,
                "status": "draft",
                "source": "manual",
                "created_by": editor,
            }
            created = _rebuild_action_request(
                session,
                run_id=run_id,
                revision_no=revision_no,
                action=item,
                action_type=str(payload.get("action_type", "manual_adjust")),
                editor=editor,
                snapshot_version=run.snapshot_version or "",
                now=moment,
            )
            item["action_id"] = created["action_id"]
            work.setdefault("actions", []).append(item)
            diff.append({"op": op, "target": created["action_id"], "before": None, "after": item})
            affected.append(created)

        elif op == "remove_action":
            index = _find_action(work.get("actions") or [], payload)
            removed = work["actions"].pop(index)
            if str(removed.get("status")) in PROTECTED_ACTION_STATUS:
                raise ApiError(409, "WH-409-STATE_CONFLICT", "已执行的动作不能删除", {"action_id": removed.get("action_id")})
            note = str(payload.get("note", "")).strip()
            if not note:
                raise _bad("删除动作必须说明原因")
            record = session.get(ActionRequest, removed["action_id"]) if removed.get("action_id") else None
            if record is not None and record.status not in ("executed", "succeeded"):
                record.status = "cancelled"
                _supersede_approval(session, record, editor=editor, reason=reason, now=moment)
                affected.append({"action_id": record.id, "change": "cancelled", "note": note})
            diff.append({"op": op, "target": removed.get("action_id") or index, "before": removed, "after": None, "note": note})

        elif op == "add_evidence":
            claim = str(payload.get("claim", "")).strip()
            if not claim:
                raise _bad("新增证据必须描述结论")
            basis = str(payload.get("basis", "")).strip()
            if not basis:
                raise _bad("人工补充的证据必须写明依据（basis），否则无法与模型推断区分")
            item = {
                "id": f"{run_id[:10]}-MAN-{len(work.get('evidence') or []) + 1:03d}",
                "claim": claim,
                "value": payload.get("value"),
                "unit": payload.get("unit"),
                "source_table": str(payload.get("source_table", "manual_entry")),
                "source_pk": str(payload.get("source_pk", f"manual:{editor}")),
                "snapshot_version": str(payload.get("snapshot_version") or run.snapshot_version or ""),
                "as_of": moment.isoformat(),
                "manual": True,
                "basis": basis,
            }
            work.setdefault("evidence", []).append(item)
            diff.append({"op": op, "target": item["id"], "before": None, "after": item})

        elif op == "remove_evidence":
            evidence_id = str(payload.get("id", "")).strip()
            note = str(payload.get("note", "")).strip()
            if not note:
                raise _bad("删除证据必须说明原因")
            items = work.get("evidence") or []
            index = next((i for i, item in enumerate(items) if item.get("id") == evidence_id), None)
            if index is None:
                raise _bad("证据不存在", evidence_id=evidence_id)
            removed = items.pop(index)
            diff.append({"op": op, "target": evidence_id, "before": removed, "after": None, "note": note})

        elif op == "add_human_confirm":
            text = str(payload.get("text", "")).strip()
            if not text:
                raise _bad("待确认项不能为空")
            work.setdefault("human_confirm", []).append(text)
            diff.append({"op": op, "before": None, "after": text})

        elif op == "remove_human_confirm":
            text = str(payload.get("text", "")).strip()
            items = work.get("human_confirm") or []
            if text not in items:
                raise _bad("待确认项不存在", text=text)
            items.remove(text)
            diff.append({"op": op, "before": text, "after": None})

        elif op == "add_risk":
            item = {
                "type": str(payload.get("type", "manual")),
                "detail": str(payload.get("detail", "")).strip(),
                "impact": str(payload.get("impact", "")).strip(),
            }
            if not item["detail"]:
                raise _bad("风险描述不能为空")
            work.setdefault("risks_and_gaps", []).append(item)
            diff.append({"op": op, "before": None, "after": item})

        elif op == "update_review_plan":
            plan = dict(work.get("review_plan") or {})
            for key in ("after_days", "metrics", "owner"):
                if key in payload:
                    plan[key] = payload[key]
            work["review_plan"] = plan
            diff.append({"op": op, "before": work.get("review_plan"), "after": plan})

        elif op == "annotate":
            text = str(payload.get("text", "")).strip()
            if not text:
                raise _bad("备注不能为空")
            notes = list(work.get("extra", {}).get("manual_notes", []))
            notes.append({"by": editor, "at": moment.isoformat(), "text": text})
            work.setdefault("extra", {})["manual_notes"] = notes
            diff.append({"op": op, "before": None, "after": text})

    # 修订后必须重新过七段式校验：人工改出来的东西也得是合规输出
    work["revision_no"] = revision_no
    work["revised_by"] = editor
    work["revised_at"] = moment.isoformat()
    try:
        validated = AgentOutput(**work)
        validate_output(validated)
        after = validated.model_dump(mode="json")
    except Exception as exc:  # noqa: BLE001
        raise _bad(f"修订后不满足输出契约：{exc}", revision_no=revision_no) from exc

    revision = OutputRevision(
        id=ulid(),
        run_id=run_id,
        revision_no=revision_no,
        editor_id=editor,
        editor_role=role,
        reason=reason,
        ops=ops,
        before_output=before,
        after_output=after,
        diff_summary=diff,
        validation={"passed": True, "checked": ["seven_sections", "evidence_traceable", "no_completion_wording"]},
        affected_actions=affected,
        status="applied",
        created_at=moment,
        # 墙钟时间单独记：指标窗口按真实时间统计，业务时钟可被 Mock 拨动
        recorded_at=datetime.now(UTC),
    )
    session.add(revision)
    run.output = after
    session.flush()

    from core.obs.alerts import raise_alert

    if cleared_approvals:
        raise_alert(
            session,
            code="APPROVAL_OVERDUE",
            detail=f"修订 r{revision_no} 作废旧审批单：{', '.join(cleared_approvals)}，需重新审批",
            ref_type="run",
            ref_id=run_id,
            severity="warning",
            title="人工修订导致审批重签",
            dedup_key=f"REVISION_RESIGN:{run_id}:{revision_no}",
        )
    return revision


def diff_between(session: Session, run_id: str, from_no: int, to_no: int) -> dict[str, Any]:
    """取两个版本的字段级差异；to_no=0 表示原始输出。"""
    run = session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行记录", run_id)

    def snapshot(no: int) -> dict[str, Any]:
        if no == 0:
            rows = list_revisions(session, run_id)
            return rows[0].before_output if rows else (run.output or {})
        row = session.execute(
            select(OutputRevision).where(OutputRevision.run_id == run_id, OutputRevision.revision_no == no)
        ).scalar_one_or_none()
        if row is None:
            raise not_found("修订版本", f"r{no}")
        return row.after_output

    left, right = snapshot(from_no), snapshot(to_no)
    changes = []
    for key in ("conclusion", "actions", "evidence", "human_confirm", "risks_and_gaps", "review_plan", "hypotheses"):
        if left.get(key) != right.get(key):
            changes.append({"field": key, "before": left.get(key), "after": right.get(key)})
    return {"run_id": run_id, "from": from_no, "to": to_no, "changes": changes, "changed": bool(changes)}


def to_dict(revision: OutputRevision, *, include_output: bool = False) -> dict[str, Any]:
    data = {
        "run_id": revision.run_id,
        "revision_no": revision.revision_no,
        "editor_id": revision.editor_id,
        "editor_role": revision.editor_role,
        "reason": revision.reason,
        "ops": revision.ops,
        "diff_summary": revision.diff_summary,
        "validation": revision.validation,
        "affected_actions": revision.affected_actions,
        "status": revision.status,
        "created_at": revision.created_at.isoformat(),
    }
    if include_output:
        data["after_output"] = revision.after_output
        data["before_output"] = revision.before_output
    return data


def action_item_from_payload(payload: dict[str, Any]) -> ActionItem:
    return ActionItem(**payload)


def evidence_from_payload(payload: dict[str, Any]) -> Evidence:
    return Evidence(**payload)
