"""豁免基线本身的测试。

基线是门禁的一部分，它自己写歪（格式错、日期过、没理由）时应该立刻红，
而不是等到某次发布才发现"这些漏洞早该复核了"。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from scripts.audit import BASELINE, check_expiry, load_baseline


def test_repo_baseline_parses() -> None:
    """仓库里的基线必须能被解析——格式错等于门禁静默失效。"""
    entries = load_baseline(BASELINE)
    for item in entries:
        assert item.vuln_id
        assert item.package
        assert item.reason.strip()


def test_repo_baseline_has_no_expired_exemption() -> None:
    """到期的豁免必须重新判断：过期即失败，这是"期限"二字的全部意义。"""
    entries = load_baseline(BASELINE)
    expired = check_expiry(entries)
    assert not expired, "以下豁免已过期，请复核后更新日期或删除条目：\n" + "\n".join(expired)


def test_bad_column_count_is_rejected(tmp_path) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text("GHSA-aaaa-bbbb-cccc pyyaml 6.0.1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="需要 5 列"):
        load_baseline(path)


def test_bad_date_is_rejected(tmp_path) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text("GHSA-aaaa-bbbb-cccc pyyaml 6.0.1 2026/01/01 未修\n", encoding="utf-8")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        load_baseline(path)


def test_comments_and_blank_lines_are_ignored(tmp_path) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text("# 注释\n\n   \n", encoding="utf-8")
    assert load_baseline(path) == []


def test_expired_entry_is_reported(tmp_path) -> None:
    today = date(2026, 11, 29)
    path = tmp_path / "baseline.txt"
    path.write_text(
        f"GHSA-old  pyyaml  6.0.1  {(today - timedelta(days=1)).isoformat()}  上游未发版\n"
        f"GHSA-new  pyyaml  6.0.1  {(today + timedelta(days=1)).isoformat()}  上游未发版\n",
        encoding="utf-8",
    )
    expired = check_expiry(load_baseline(path), today=today)
    assert len(expired) == 1
    assert "GHSA-old" in expired[0]
