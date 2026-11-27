"""定时/CI 评测：判定必须一致，基线与 trigger 不能有歧义。"""

from __future__ import annotations

import sys
from pathlib import Path

from core.agents.eval_schedule import choose_baseline, run_gate_eval
from core.clock import DbClock
from core.config import get_settings
from core.db.models import AiEvalRun
from core.db.session import session_scope
from core.ids import ulid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def test_baseline_skips_blocked_runs(client, reset):
    """block 的历史不能当基线——拿坏结果当基准，门禁会永远显示正常。"""
    reset("all")
    with session_scope() as session:
        now = DbClock(session).now()
        session.add(
            AiEvalRun(
                id=ulid(), run_no="EV-000901", trigger="ci",
                actor="t", snapshot_version="x", llm_model="null", llm_mode="null",
                case_total=1, case_passed=0, case_failed=1, duration_ms=1,
                cost_usd=0, degraded_count=0, provenance={}, verdict="block",
                created_at=now,
            )
        )
        # status 字段不存在时用合法值；verdict 才是门禁判定
        session.flush()
        assert choose_baseline(session) is None, "block 的评测被选成了基线"

        session.add(
            AiEvalRun(
                id=ulid(), run_no="EV-000902", trigger="manual",
                actor="t", snapshot_version="x", llm_model="null", llm_mode="null",
                case_total=1, case_passed=1, case_failed=0, duration_ms=1,
                cost_usd=0, degraded_count=0, provenance={}, verdict="pass",
                created_at=now,
            )
        )
        session.flush()
        assert choose_baseline(session) == "EV-000902"


def test_gate_eval_records_trigger_and_verdict(client, reset):
    reset("all")
    with session_scope() as session:
        report = run_gate_eval(session, DbClock(session), get_settings(), trigger="ci", actor="ci:test")
        assert report["trigger"] == "ci"
        assert report["actor"] == "ci:test"
        assert report["verdict"] in {"pass", "warn", "block"}
        assert report["single_verdict"] in {"pass", "warn", "block"}
        assert report["baseline_run_no"] is None, "首次评测不该有基线"

        row = session.execute(
            __import__("sqlalchemy").select(AiEvalRun).where(AiEvalRun.run_no == report["run_no"])
        ).scalar_one()
        assert row.trigger == "ci", "落库的 trigger 不是 ci，治理页会把自动评测算成人工"


def test_api_accepts_schedule_trigger_and_rejects_arbitrary(client, reset):
    reset("all")
    ok = client.post("/api/v1/ai/eval/run", json={"trigger": "schedule"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["trigger"] == "schedule"

    bad = client.post("/api/v1/ai/eval/run", json={"trigger": "whatever"})
    assert bad.status_code == 422 or bad.status_code == 400, bad.text


def test_ci_gate_exit_code_on_block(client, reset, monkeypatch, tmp_path):
    """CI 门禁必须在 block 时退出非 0，否则流水线拦不住。"""
    reset("all")
    import scripts.eval_gate as gate

    called: dict = {}

    def fake_run(session, clock, settings, **kwargs):
        called.update(kwargs)
        return {
            "run_no": "EV-000999", "baseline_run_no": "EV-000998", "trigger": "ci", "actor": "ci:gate",
            "single_verdict": "block", "comparison_verdict": "block", "verdict": "block",
            "case_total": 9, "case_passed": 6, "case_failed": 3, "degraded_count": 0,
            "reasons": ["新增失败用例 3 条"], "regressions": [], "recent_runs": [],
        }

    monkeypatch.setattr(gate, "run_gate_eval", fake_run)
    monkeypatch.setattr(gate, "boot", lambda: None)  # 测试库已由 client 夹具建好，不必再建表/seed
    monkeypatch.setattr(sys, "argv", ["eval_gate.py", "--json", str(tmp_path / "r.json")])
    assert gate.main() == 1
    assert (tmp_path / "r.json").exists()
    assert called["trigger"] == "ci"
