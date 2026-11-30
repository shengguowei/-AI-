"""个人信息导出与删除权。

这些用例盯的是 F 的验收标准本身，而不是"接口返回 200"：
manifest 条数要能对上、删完不能再注册同名、审计链不能断、法务未批时不能删。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from core.auth import service as auth_service
from core.db.models import ActionLog, AppUser, PrivacyRequest
from core.db.sequence import next_code
from core.db.session import get_session
from core.errors import ApiError
from core.ids import ulid
from core.privacy.identity import ERASED_DISPLAY, erased_username, subject_hash
from core.privacy.retention import RetentionPolicy, load_policy
from core.privacy.service import approve_request, build_export, execute_erase

NOW = datetime.now(UTC)


def _new_user(session, username: str) -> AppUser:
    return auth_service.create_user(
        session,
        username=username,
        password="Demo@2026",
        display_name=username,
        dept_code="SYS",
        role_code="admin",
        must_change_password=False,
        created_by="pytest",
        now=NOW,
    )


def _received_request(session, username: str, handler: str = "handler-a", basis: str = "个保法第47条"):
    """直接构造请求记录：每个用例用 ULID 单号，不跟业务递增序列抢 PR-000001。"""
    user = auth_service.get_user_by_username(session, username)
    request = PrivacyRequest(
        id=ulid(),
        request_no="PR-" + ulid()[:16],
        subject_id=user.id,
        username_hash=subject_hash(username),
        kind="erase",
        status="received",
        legal_basis=basis,
        handler=handler,
        received_at=NOW,
        due_at=NOW + timedelta(days=30),
        created_at=NOW,
    )
    session.add(request)
    session.flush()
    return request


def _approved_request(session, username: str, handler: str = "handler-a"):
    request = _received_request(session, username, handler)
    approve_request(session, request.request_no, approver="approver-b", approver_id="usr-approver-b", now=NOW)
    return request


def _open_policy() -> RetentionPolicy:
    """测试用已批准的空规则表：真实文件此刻 approved=false，会挡住所有删除。"""
    return RetentionPolicy(source="test", approved=True, default_blocks_erase=False, rules=())


def test_export_manifest_counts_and_hashes_match(client, reset):
    reset()
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        # 造一条属于该主体的审计日志，让 manifest 的计数不是全零
        session.add(
            ActionLog(
                id=ulid(),
                log_no=next_code(session, "action_log.export_test", prefix="PRVLOG", width=6),
                decision="privacy_export_probe",
                decision_by=user.username,
                decision_at=NOW,
                evidence={},
                created_at=NOW,
            )
        )
        session.commit()
        bundle = build_export(session, username=user.username, now=NOW)

    archive = zipfile.ZipFile(io.BytesIO(bundle.data))
    manifest = json.loads(archive.read("manifest.json"))
    assert set(manifest["files"]) == {"profile.json", "action_log.csv", "agent_run.csv", "approval.csv", "files.csv"}

    for name, digest in manifest["files"].items():
        assert hashlib.sha256(archive.read(name)).hexdigest() == digest, name

    for key, expected in manifest["counts"].items():
        if key == "profile":
            continue
        rows = list(csv.reader(io.StringIO(archive.read(f"{key}.csv").decode("utf-8-sig"))))
        assert len(rows) - 1 == expected, key


def test_erase_anonymizes_and_blocks_username_reuse(client):
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        user_id, original = user.id, user.username

        request = _approved_request(session, original)
        result = execute_erase(session, request.request_no, actor="handler-a", now=NOW, policy=_open_policy())
        session.commit()

        assert result["status"] == "completed"
        erased = session.get(AppUser, user_id)
        assert erased.username == erased_username(original)
        assert erased.display_name == ERASED_DISPLAY
        assert erased.status == "disabled"
        assert erased.token_version == 1
        assert auth_service.get_user_by_username(session, original) is None

        # 注销台账按 HMAC 查，原用户名不能再被人注册冒用
        with pytest.raises(ApiError) as exc:
            _new_user(session, original)
        assert exc.value.status_code == 409
        assert exc.value.details.get("reason") == "erased_identity"


def test_erase_blocked_until_legal_approves_retention_table(client):
    """未批准的保留期表挡删除（安全默认）。

    2026-11-30 起**真实文件**按明确要求已 approved=true（空规则放行删除，
    见提交 a2ec041），所以阻挡语义改用显式构造的未批准表验证——
    "法务没签字就不能删"这条安全默认本身仍然生效。
    """
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        request = _approved_request(session, user.username)

        unapproved = RetentionPolicy(source="test", approved=False, default_blocks_erase=True, rules=())
        result = execute_erase(session, request.request_no, actor="handler-a", now=NOW, policy=unapproved)
        session.commit()

        assert result["status"] == "blocked_retention"
        assert result["blockers"][0]["data_type"] == "policy"
        assert session.get(AppUser, user.id).status == "active"


def test_erase_completes_when_retention_table_approved(client):
    """approved=true 且规则为空（现状）：已批准的删除直接执行匿名化。"""
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        request = _approved_request(session, user.username)
        original = user.username

        result = execute_erase(session, request.request_no, actor="handler-a", now=NOW, policy=load_policy())
        session.commit()

        assert result["status"] == "completed"
        erased = session.get(AppUser, user.id)
        assert erased.username == erased_username(original)
        assert erased.status == "disabled"


def test_approver_cannot_be_the_handler(client):
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        request = _received_request(session, user.username, handler="same-person", basis="")
        session.commit()
        with pytest.raises(ApiError):
            approve_request(
                session,
                request.request_no,
                approver="same-person",
                approver_id="usr-same",
                now=NOW,
            )


def test_audit_query_masks_erased_actor_but_keeps_stored_value(client, reset):
    reset()
    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        original = user.username
        session.add(
            ActionLog(
                id=ulid(),
                log_no=next_code(session, "action_log.privacy_test", prefix="PRVLOG", width=6),
                decision="privacy_test_marker",
                decision_by=original,
                decision_at=NOW,
                evidence={},
                created_at=NOW,
            )
        )
        session.commit()
        log_no = session.execute(
            select(ActionLog.log_no).where(ActionLog.decision == "privacy_test_marker")
        ).scalar_one()

        request = _approved_request(session, original)
        execute_erase(session, request.request_no, actor="handler-a", now=NOW, policy=_open_policy())
        session.commit()

        # 库里保留原文：审计链的哈希是按原文算的，改了就断链
        stored = session.execute(select(ActionLog.decision_by).where(ActionLog.log_no == log_no)).scalar_one()
        assert stored == original

    body = client.get("/api/v1/audit/action-logs", params={"decision": "privacy_test_marker"}).json()
    item = next(row for row in body["data"] if row["log_no"] == log_no)
    assert item["decision_by"] == ERASED_DISPLAY


def test_legacy_hard_delete_returns_gone_and_permissions_are_separated(client, as_role):
    # 旧物理删除路由不再执行，给出可操作的替代路径
    response = client.delete("/api/v1/org/users/USR-NOT-THERE")
    assert response.status_code == 410
    assert "privacy" in response.json()["error"]["details"]["request_flow"]

    with get_session() as session:
        user = _new_user(session, "privacy_" + ulid()[:10].lower())
        session.commit()
        subject = user.username

    # 受理权限能导出，但批准/执行是另一个权限点
    assert client.get("/api/v1/privacy/export", params={"subject": subject}).status_code == 200
    created = client.post("/api/v1/privacy/requests", json={"subject": subject, "kind": "erase"})
    assert created.status_code == 200
    request_no = created.json()["data"]["request_no"]

    as_role("viewer")
    assert client.get("/api/v1/privacy/export", params={"subject": subject}).status_code == 403
    assert client.post("/api/v1/privacy/requests", json={"subject": subject, "kind": "erase"}).status_code == 403

    # 同一人不能先受理再批准；换成另一个 actor 也一样——viewer 没有 privacy:erase
    as_role("viewer", actor="another-person")
    assert client.post(f"/api/v1/privacy/requests/{request_no}/approve").status_code == 403
