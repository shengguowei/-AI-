"""演示站三道护栏的单测：不启浏览器，几百毫秒跑完。

闸门自己错了比没有闸门更糟——要么放行坏数据，要么把好数据拦下来。所以这里只测
判定逻辑（纯函数与纯校验），不测"能不能跑通"：跑通靠 CI 的实跑步骤。

三道护栏对应 `demo/PITFALLS.md` 里的三类失效：
1. `record_snapshot.snapshot_problem` —— 坏录制不许覆盖好快照（坑 1）；
2. `build_demo.normalize_base` —— 被 Git Bash 转换的 base 直接报错（坑 3）；
3. `check_snapshot.validate` —— 已提交的快照本身要过体检（坑 1/4 的后果）。
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "demo"
SNAPSHOT = DEMO / "api-snapshot.json"

if not DEMO.exists():
    pytest.skip("主仓没有 demo/ 目录，跳过演示站护栏用例", allow_module_level=True)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"_demo_{name}", DEMO / f"{name}.py")
    assert spec and spec.loader, f"加载 demo/{name}.py 失败"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_snapshot = _load("check_snapshot")
record_snapshot = _load("record_snapshot")
build_demo = _load("build_demo")


@pytest.fixture()
def snapshot() -> dict:
    """真实快照的深拷贝：用例在它上面做破坏，不碰原文件。"""
    if not SNAPSHOT.exists():
        pytest.skip("没有 demo/api-snapshot.json")
    return copy.deepcopy(json.loads(SNAPSHOT.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------
# 护栏 2：base 归一化
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expect"),
    [("/", "/"), ("/repo", "/repo/"), ("/repo/", "/repo/"), ("  /repo/  ", "/repo/"), ("/a/b", "/a/b/")],
)
def test_base_归一化(raw: str, expect: str) -> None:
    assert build_demo.normalize_base(raw) == expect


@pytest.mark.parametrize(
    "raw",
    [
        "D:/repo",  # Git Bash 转换后的典型形态
        "D:\\repo",
        "C:",
        "repo",  # 少了前导 /
        "file:///repo",
        "",  # 空串
    ],
)
def test_base_被转换或写错时报错(raw: str) -> None:
    with pytest.raises(ValueError):
        build_demo.normalize_base(raw)


def test_base_报错信息给出修法() -> None:
    with pytest.raises(ValueError) as exc:
        build_demo.normalize_base("D:/workbudy/WorkBuddy/resources/vendor/PortableGit/")
    assert "MSYS_NO_PATHCONV" in str(exc.value)


# --------------------------------------------------------------------------
# 护栏 1：录制写盘前的判断
# --------------------------------------------------------------------------


def test_条数正常时允许写盘() -> None:
    assert record_snapshot.snapshot_problem(139, 139) is None


def test_条数跌破下限时拒绝() -> None:
    reason = record_snapshot.snapshot_problem(9, 139)
    assert reason and "低于下限" in reason
    assert "PITFALLS.md" in reason


def test_首版录制不受缩水规则影响() -> None:
    assert record_snapshot.snapshot_problem(139, 0) is None


def test_缩水超过两成时拒绝() -> None:
    # 105 / 139 = 75.5%，超过 20% 的缩水线
    reason = record_snapshot.snapshot_problem(105, 139)
    assert reason and "少了" in reason


def test_小幅波动放行() -> None:
    assert record_snapshot.snapshot_problem(130, 139) is None


def test_allow_shrink_只跳过缩水检查() -> None:
    assert record_snapshot.snapshot_problem(105, 139, allow_shrink=True) is None
    # 但绝对下限仍然生效：不能拿 allow_shrink 把 9 条写进去
    assert record_snapshot.snapshot_problem(9, 139, allow_shrink=True) is not None


def test_两个闸门的条数下限必须一致() -> None:
    """check_snapshot 与 record_snapshot 各有一个 MIN_ROUTES，漂移了就是一个松一个紧。"""
    assert check_snapshot.MIN_ROUTES == record_snapshot.MIN_ROUTES


# --------------------------------------------------------------------------
# 护栏 3：已提交快照的体检
# --------------------------------------------------------------------------


def test_真实快照通过体检(snapshot: dict) -> None:
    assert check_snapshot.validate(snapshot) == []


def test_条数塌陷会被拦(snapshot: dict) -> None:
    routes = dict(list(snapshot["routes"].items())[:8])
    snapshot["routes"] = routes
    problems = check_snapshot.validate(snapshot)
    assert any("低于阈值" in p for p in problems)


def test_缺店铺端点会被拦(snapshot: dict) -> None:
    snapshot["routes"].pop("GET /api/v1/stores", None)
    problems = check_snapshot.validate(snapshot)
    assert any("GET /api/v1/stores" in p for p in problems)


def test_母钥未配会被拦(snapshot: dict) -> None:
    snapshot["routes"]["GET /api/v1/stores/credentials"]["body"]["data"]["master_key_ready"] = False
    problems = check_snapshot.validate(snapshot)
    assert any("master_key_ready" in p for p in problems)


def test_本机路径泄露会被拦(snapshot: dict) -> None:
    snapshot["routes"]["GET /api/v1/_probe"] = {
        "status": 200,
        "body": {"path": "G:\\repo\\data\\wh.db"},
    }
    problems = check_snapshot.validate(snapshot)
    assert any("泄露" in p for p in problems)


def test_错误状态码会被拦(snapshot: dict) -> None:
    snapshot["routes"]["GET /api/v1/_probe"] = {"status": 500, "body": {"detail": "boom"}}
    problems = check_snapshot.validate(snapshot)
    assert any("status" in p for p in problems)


def test_缺_body_会被拦(snapshot: dict) -> None:
    snapshot["routes"]["GET /api/v1/_probe"] = {"status": 200}
    problems = check_snapshot.validate(snapshot)
    assert any("body" in p for p in problems)


def test_顶层结构不对时给出人话() -> None:
    assert check_snapshot.validate([])[0].startswith("顶层不是对象")
    assert check_snapshot.validate({"routes": []}) == ["缺少 routes 对象（快照结构不对）"]
