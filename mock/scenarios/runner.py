"""场景执行器：YAML 声明 → 真实 HTTP 调用 → 断言。

一份场景三处用：pytest 输入、答辩演示脚本、回归基线。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

SCENARIO_DIR = Path(__file__).resolve().parent
# 场景执行器是运维视角：默认以 admin 调用，避免所有用例都要手写一遍角色头
ADMIN_HEADERS = {"X-Actor-Id": "scenario_runner", "X-Role": "admin"}


def load_all() -> list[dict[str, Any]]:
    items = []
    for path in sorted(SCENARIO_DIR.glob("S*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["file"] = path.name
        items.append(data)
    return items


def load(scenario_id: str) -> dict[str, Any]:
    for item in load_all():
        if item.get("id") == scenario_id:
            return item
    raise KeyError(f"场景不存在：{scenario_id}")


def _resolve(payload: Any, path: str) -> Any:
    current = payload
    for part in path.split("."):
        if isinstance(current, list):
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _assert(actual: Any, rule: dict[str, Any]) -> tuple[bool, str]:
    if "eq" in rule and actual != rule["eq"]:
        return False, f"期望 {rule['eq']}，实际 {actual}"
    if "ne" in rule and actual == rule["ne"]:
        return False, f"期望不等于 {rule['ne']}，实际 {actual}"
    if "gte" in rule and (actual is None or actual < rule["gte"]):
        return False, f"期望 ≥ {rule['gte']}，实际 {actual}"
    if "lte" in rule and (actual is None or actual > rule["lte"]):
        return False, f"期望 ≤ {rule['lte']}，实际 {actual}"
    if "contains" in rule:
        text = str(actual or "")
        for token in rule["contains"]:
            if token not in text:
                return False, f"文本缺少「{token}」，实际：{text[:120]}"
    if rule.get("truthy") and not actual:
        return False, f"期望为真，实际 {actual}"
    if rule.get("falsy") and actual:
        return False, f"期望为假，实际 {actual}"
    return True, "ok"


def _fmt(value: Any, variables: dict[str, Any]) -> Any:
    """把 "{act.data.action_id}" 这样的占位符替换成前面步骤的结果。

    支持任意深度（act.data.approval_id / risk.meta.run_id），也支持嵌在长字符串里的占位符。
    """
    if isinstance(value, str):
        whole = re.fullmatch(r"\{([A-Za-z0-9_.]+)\}", value)
        if whole:
            found = _resolve(variables, whole.group(1))
            return found if found is not None else value

        def replace(match: re.Match[str]) -> str:
            found = _resolve(variables, match.group(1))
            return str(found) if isinstance(found, (str, int, float)) else match.group(0)

        return re.sub(r"\{([A-Za-z0-9_.]+)\}", replace, value)
    if isinstance(value, dict):
        return {key: _fmt(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [_fmt(item, variables) for item in value]
    return value


def run(scenario: dict[str, Any], client) -> dict[str, Any]:
    variables: dict[str, Any] = {}
    last: Any = None
    last_error: str | None = None
    checks: list[dict[str, Any]] = []
    failure: str | None = None

    for step in scenario.get("steps", []):
        op = step["op"]
        name = step.get("save_as")
        if op == "reset":
            response = client.post(
                "/api/v1/mock/reset", json={"dataset": step.get("dataset", "sku_a_v1")}, headers=ADMIN_HEADERS
            )
            last = response.json()
        elif op == "clock":
            response = client.put(
                "/api/v1/mock/clock",
                json={"target": step["target"], "mode": "replay", "step_days": step.get("step_days", 1)},
                headers=ADMIN_HEADERS,
            )
            last = response.json()
        elif op == "faults":
            response = client.put("/api/v1/mock/faults", json={"faults": step.get("items", [])}, headers=ADMIN_HEADERS)
            last = response.json()
        elif op == "run_agent":
            response = client.post(
                f"/api/v1/agents/{step['agent']}/run",
                json={
                    "input": _fmt(step.get("input", {}), variables),
                    "trigger": step.get("trigger", "test"),
                    "options": _fmt(step.get("options", {}), variables),
                },
                headers=ADMIN_HEADERS,
            )
            last = response.json()
        elif op in ("get", "post", "put", "patch"):
            kwargs: dict[str, Any] = {"headers": _fmt(step.get("headers", ADMIN_HEADERS), variables)}
            if "json" in step:
                kwargs["json"] = _fmt(step["json"], variables)
            path = _fmt(step["path"], variables)
            if isinstance(path, str) and "{" in path:
                hint = f"（上一步失败：{last_error}）" if last_error else "（前一步可能没有返回该字段）"
                failure = failure or f"步骤 {op} 的路径占位符未解析：{path}{hint}"
                checks.append(
                    {
                        "step": op,
                        "path": f"{op}.path",
                        "passed": False,
                        "detail": f"占位符未解析：{path}",
                        "actual": path,
                    }
                )
                break
            response = getattr(client, op)(path, **kwargs)
            last = response.json()
        else:
            raise ValueError(f"未知操作 {op}")

        # 步骤本身失败（429 限流 / 400 参数错 / 500）必须当场说清楚。
        # 不检查状态码的话，后面会拿着一个 error 封套去解析 run_id，
        # 最后报出"replayable 期望 True 实际 None"这种谁也看不懂的错。
        # 4xx 可能是**预期内的拦截**（S05/S07/S08 就是靠 422/409 证明闸门生效），
        # 所以不能一律当失败：先记下来，等真有步骤因为拿不到数据而卡住时再一起报。
        # 5xx 没有任何场景期待，直接判失败。
        if response.status_code >= 400:
            payload = last if isinstance(last, dict) else {}
            error = payload.get("error") or {}
            code = error.get("code") or f"HTTP-{response.status_code}"
            message = error.get("message") or (response.text or "")[:120]
            last_error = f"{op} → {code} {message}"
            if response.status_code >= 500:
                failure = failure or f"步骤 {op} 返回 {response.status_code}：{code} {message}"
                checks.append(
                    {
                        "step": op,
                        "path": f"{op}.status",
                        "passed": False,
                        "detail": f"{code} {message}",
                        "actual": response.status_code,
                    }
                )
                break

        if name:
            variables[name] = last
        for rule in step.get("expect", []):
            rule = _fmt(rule, variables)
            path = rule["path"]
            prefix = path.split(".")[0]
            if prefix in variables:
                actual = _resolve(variables[prefix], ".".join(path.split(".")[1:]))
            else:
                actual = _resolve(last, path)
            passed, detail = _assert(actual, rule)
            checks.append({"step": op, "path": path, "passed": passed, "detail": detail, "actual": actual})
            if not passed and rule.get("required", True):
                failure = failure or f"{path} 断言失败：{detail}"

    for rule in scenario.get("expect", []):
        rule = _fmt(rule, variables)
        path = rule["path"]
        prefix = path.split(".")[0]
        if prefix in variables:
            actual = _resolve(variables[prefix], ".".join(path.split(".")[1:]))
        else:
            actual = _resolve(last, path)
        passed, detail = _assert(actual, rule)
        checks.append({"step": "scenario", "path": path, "passed": passed, "detail": detail, "actual": actual})
        if not passed and rule.get("required", True):
            failure = failure or f"{path} 断言失败：{detail}"

    return {
        "id": scenario["id"],
        "name": scenario.get("name", ""),
        "case": scenario.get("case", ""),
        "passed": failure is None,
        "failure": failure,
        "checks": checks,
        "variables": {key: value for key, value in variables.items()},
    }


def run_by_id(scenario_id: str, client) -> dict[str, Any]:
    return run(load(scenario_id), client)
