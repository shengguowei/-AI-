"""K8s 清单自检：渲染 → 静态断言，不需要集群。

`kubectl apply --dry-run=client` 只能证明 YAML 语法对、字段名对；
它不关心"这个 Pod 会不会因为没探针被当成永远就绪"、"副本只有 1 个时
滚动更新会不会整站断流"。这里补的就是后一类：apply 得上去、线上会出事的东西。

用法：python scripts/k8s_check.py [staging|prod]（默认两个都查）
任何一条不通过即退出码 1，可以直接挂进发布流水线。
"""

from __future__ import annotations

import base64
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
K8S = ROOT / "deploy" / "k8s"
OVERLAYS = ("staging", "prod")

# 应用真实存在的健康检查路径。/ready 需要鉴权，探针拿不到令牌，
# 所以就绪探针只能用 /api/v1/health（它自己会查库）。
KNOWN_PROBE_PATHS = {
    "/api/v1/health",
    "/api/v1/observability/health/live",
    "/api/v1/observability/health/ready",
}
# PG 默认 max_connections=100，留 20 给备份 / 迁移 / DBA。
PG_CONNECTION_BUDGET = 80


def render(overlay: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["kubectl", "kustomize", str(K8S / "overlays" / overlay)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"[{overlay}] 渲染失败：\n{result.stderr.strip()}")
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def by_kind(docs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    index: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        index.setdefault(doc.get("kind", "?"), []).append(doc)
    return index


def _b64(value: str) -> str:
    """secretGenerator 会把值做 base64；不解码就永远匹配不到占位符。

    kustomize 输出的长值会折行（base64 里混进换行），所以先去掉空白再解，
    否则 validate=True 会把整串判成非法，占位符检查静默失效——正是这次踩到的坑。
    """
    compact = "".join(value.split())
    try:
        return base64.b64decode(compact, validate=True).decode("utf-8", "replace")
    except (ValueError, UnicodeDecodeError):
        return value


def _env_map(docs: list[dict[str, Any]]) -> dict[str, str]:
    """把 configMap / secret 里的值摊平成 key → value，用于容量与占位符检查。"""
    merged: dict[str, str] = {}
    for doc in docs:
        kind = doc.get("kind")
        if kind not in {"ConfigMap", "Secret"}:
            continue
        for key, value in (doc.get("data") or {}).items():
            merged[str(key)] = _b64(str(value)) if kind == "Secret" else str(value)
        merged.update({str(k): str(v) for k, v in (doc.get("stringData") or {}).items()})
    return merged


def check(overlay: str, docs: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """返回 (必须修的问题, 该提醒但不阻断的事项)。"""
    problems: list[str] = []
    warnings: list[str] = []
    kinds = by_kind(docs)

    def need(kind: str, count: int = 1) -> None:
        got = len(kinds.get(kind, []))
        if got < count:
            problems.append(f"缺少 {kind}（需要 {count} 个，实际 {got} 个）")

    for kind in ("Deployment", "Service", "Ingress", "HorizontalPodAutoscaler", "PodDisruptionBudget", "Job"):
        need(kind)
    if len(kinds.get("NetworkPolicy", [])) < 2:
        problems.append("NetworkPolicy 至少要有 default-deny + 放通规则两份")

    # ---- Deployment / Job 的 Pod 模板 ----
    for workload in kinds.get("Deployment", []) + kinds.get("Job", []):
        name = workload["metadata"]["name"]
        is_job = workload["kind"] == "Job"
        spec = workload["spec"]["template"]["spec"]

        if spec.get("hostNetwork") or spec.get("hostPID"):
            problems.append(f"{name}: 用了 hostNetwork / hostPID，Pod 逃逸后直接拿到宿主机网络")
        pod_sc = spec.get("securityContext") or {}
        if pod_sc.get("runAsNonRoot") is not True:
            problems.append(f"{name}: pod 级 securityContext 没写 runAsNonRoot: true")

        for volume in spec.get("volumes") or []:
            if "hostPath" in volume:
                problems.append(f"{name}: volume {volume.get('name')} 用了 hostPath")

        for container in spec.get("containers") or []:
            cname = container.get("name")
            where = f"{name}/{cname}"

            image = container.get("image", "")
            if not image:
                problems.append(f"{where}: 没有 image")
            elif image.endswith(":latest") or ":" not in image.split("/")[-1]:
                problems.append(f"{where}: 镜像 {image} 不是不可变 tag，回滚时无法确定版本")
            if container.get("ports"):
                for port in container["ports"]:
                    if port.get("hostPort"):
                        problems.append(f"{where}: 用了 hostPort，调度会互相排斥")

            resources = container.get("resources") or {}
            for field in ("requests", "limits"):
                block = resources.get(field) or {}
                for unit in ("cpu", "memory"):
                    if not block.get(unit):
                        problems.append(f"{where}: resources.{field}.{unit} 未设置")

            sc = container.get("securityContext") or {}
            if sc.get("allowPrivilegeEscalation") is not False:
                problems.append(f"{where}: allowPrivilegeEscalation 未显式关闭")
            if sc.get("readOnlyRootFilesystem") is not True:
                problems.append(f"{where}: 根文件系统可写，容器内落地文件会被带进镜像层")
            if sc.get("privileged"):
                problems.append(f"{where}: privileged: true")
            drops = ((sc.get("capabilities") or {}).get("drop") or [])
            if "ALL" not in drops:
                problems.append(f"{where}: capabilities.drop 未包含 ALL")

            # ---- 探针（Job 是一次性任务，没有"就绪"概念，不要求）----
            if is_job:
                continue
            startup = container.get("startupProbe")
            live = container.get("livenessProbe")
            ready = container.get("readinessProbe")
            if not (startup and live and ready):
                problems.append(f"{where}: startup/liveness/readiness 三种探针不全")
                continue
            for probe_name, probe in (("startup", startup), ("liveness", live), ("readiness", ready)):
                path = (probe.get("httpGet") or {}).get("path")
                if path and path not in KNOWN_PROBE_PATHS:
                    problems.append(f"{where}: {probe_name}Probe 指向不存在的路径 {path}")
            # 存活探针查库 = 库抖一下就整批重启，把小故障放大成全站雪崩。
            if (live.get("httpGet") or {}).get("path"):
                problems.append(f"{where}: livenessProbe 用了 HTTP 查库路径，库抖动会引发全量重启")

    # ---- Deployment 容量：只有生产要求多副本，预发单副本是刻意的 ----
    env = _env_map(docs)
    for deploy in kinds.get("Deployment", []):
        name = deploy["metadata"]["name"]
        replicas = deploy["spec"].get("replicas", 1)
        if overlay == "prod" and replicas < 2:
            problems.append(f"{name}: 副本数 {replicas}，滚动更新期间会整站断流")

    hpa_list = kinds.get("HorizontalPodAutoscaler", [])
    for hpa in hpa_list:
        maximum = hpa["spec"].get("maxReplicas", 0)
        pool = int(env.get("DB_POOL_SIZE", "0") or 0)
        overflow = int(env.get("DB_MAX_OVERFLOW", "0") or 0)
        if pool and overflow:
            worst = maximum * (pool + overflow)
            if worst > PG_CONNECTION_BUDGET:
                problems.append(
                    f"HPA maxReplicas={maximum} × 连接池({pool}+{overflow}) = {worst} 条连接，"
                    f"超过预算 {PG_CONNECTION_BUDGET}（PG 默认 100）"
                )

    # ---- Service 与容器端口必须对得上 ----
    ports_by_deploy: dict[str, set[int]] = {}
    for deploy in kinds.get("Deployment", []):
        ports: set[int] = set()
        for container in deploy["spec"]["template"]["spec"].get("containers") or []:
            for port in container.get("ports") or []:
                ports.add(int(port["containerPort"]))
        ports_by_deploy[deploy["metadata"]["name"]] = ports
    for service in kinds.get("Service", []):
        target = service["spec"]["ports"][0].get("targetPort")
        if isinstance(target, int) and not any(target in ports for ports in ports_by_deploy.values()):
            problems.append(f"Service {service['metadata']['name']}: targetPort {target} 没有容器在监听")

    # ---- PDB ----
    for pdb in kinds.get("PodDisruptionBudget", []):
        if not pdb["spec"].get("minAvailable") and not pdb["spec"].get("maxUnavailable"):
            problems.append(f"PDB {pdb['metadata']['name']}: minAvailable / maxUnavailable 都没设，等于没有约束")

    # ---- 生产专属：占位符没换掉只告警，--strict 下才阻断 ----
    # 默认不拦是为了让「刚克隆下来就能跑自检」；发布流水线必须带 --strict，
    # 否则带着 CHANGE_ME 的密钥也能一路推上去。
    if overlay == "prod":
        placeholders = [key for key, value in _env_map(docs).items() if "CHANGE_ME" in value]
        if placeholders:
            warnings.append(f"prod 里还有占位符未替换：{', '.join(sorted(placeholders))}")

        problems.extend(_prod_persistence_problems(kinds, env))

    return problems, warnings


def _prod_persistence_problems(kinds: dict[str, list[dict[str, Any]]], env: dict[str, str]) -> list[str]:
    """生产的数据持久性与备份闭环。

    这一组断言来自一个具体的失真：base 里 data 是 emptyDir，注释写"走 PG 时只放附件，
    丢了可重建"。前半句对，后半句不成立——附件是理赔与税务回查的凭证，库里有记录、
    文件没了等于证据链断掉。而多副本 + emptyDir 还多一个症状：A 副本收的文件 B 副本
    读不到，表现为"上传成功、点开 404"，且只在部分请求上复现。

    所以生产必须满足三件事：附件卷是 PVC、有独立备份卷、有定时备份任务。
    """
    problems: list[str] = []

    for deploy in kinds.get("Deployment", []):
        name = deploy["metadata"]["name"]
        volumes = deploy["spec"]["template"]["spec"].get("volumes") or []
        data = next((volume for volume in volumes if volume.get("name") == "data"), None)
        if data is None:
            problems.append(f"{name}: 没有名为 data 的卷，附件与路由状态无处落盘")
        elif "persistentVolumeClaim" not in data:
            problems.append(
                f"{name}: data 卷不是 PVC（当前 {sorted(data)}）——多副本下附件互不可见，"
                "Pod 重建后历史文件丢失"
            )

    pvcs = {item["metadata"]["name"] for item in kinds.get("PersistentVolumeClaim", [])}
    if not any("data" in name for name in pvcs):
        problems.append("缺少数据 PVC：附件需要 ReadWriteMany 卷跨副本共享")

    cronjobs = kinds.get("CronJob", [])
    backup = [item for item in cronjobs if "backup" in item["metadata"]["name"]]
    if not backup:
        problems.append("缺少备份 CronJob：发布前手工备份挡不住两次发版之间的事故")
    for job in backup:
        where = f"CronJob/{job['metadata']['name']}"
        spec = job["spec"]
        if not spec.get("schedule"):
            problems.append(f"{where}: 没有 schedule")
        if spec.get("concurrencyPolicy") != "Forbid":
            problems.append(f"{where}: concurrencyPolicy 不是 Forbid，两次备份可能同时跑并写满备份卷")
        pod = spec["jobTemplate"]["spec"]["template"]["spec"]
        pod_labels = spec["jobTemplate"]["spec"]["template"].get("metadata", {}).get("labels") or {}
        if (pod.get("securityContext") or {}).get("runAsNonRoot") is not True:
            problems.append(f"{where}: pod 级 securityContext 没写 runAsNonRoot: true")
        mounts = {
            mount.get("name")
            for container in pod.get("containers") or []
            for mount in container.get("volumeMounts") or []
        }
        volumes = {volume.get("name"): volume for volume in pod.get("volumes") or []}
        if "data" not in mounts:
            problems.append(f"{where}: 没挂 data 卷，附件不会被备份")
        backup_volume = next((vol for name, vol in volumes.items() if "backup" in str(name)), None)
        if backup_volume is None or "persistentVolumeClaim" not in backup_volume:
            problems.append(f"{where}: 备份产物没有落到独立的 PVC 上，Pod 结束就一起消失")
        # 备份 Pod 需要自己的出站规则，否则 default-deny 下连 DNS 都解析不了
        selector_name = pod_labels.get("app.kubernetes.io/name")
        covered = any(
            (policy["spec"].get("podSelector") or {}).get("matchLabels", {}).get("app.kubernetes.io/name")
            == selector_name
            for policy in kinds.get("NetworkPolicy", [])
        )
        if selector_name and not covered:
            problems.append(f"{where}: 没有匹配标签 {selector_name} 的 NetworkPolicy，default-deny 下连不上数据库")

    # 生产档位必须显式写死在覆盖层，不能靠代码默认值（默认是 local + 内存限流）
    if env.get("APP_ENV") != "prod":
        problems.append(f"prod 覆盖层没有把 APP_ENV 设为 prod（当前 {env.get('APP_ENV', '未设置')}），生产硬校验不会生效")
    if env.get("RATE_LIMIT_BACKEND") != "redis":
        problems.append(
            f"prod 的 RATE_LIMIT_BACKEND 是 {env.get('RATE_LIMIT_BACKEND', '未设置')}："
            "多副本下进程内限流的真实上限 = 配置值 × 副本数"
        )
    if env.get("WH_DEMO_HINTS") != "0":
        problems.append("prod 没有设 WH_DEMO_HINTS=0，登录页会列出演示账号")
    return problems


def main(argv: list[str]) -> int:
    args = argv[1:]
    strict = "--strict" in args
    targets = [a for a in args if a in OVERLAYS] or list(OVERLAYS)
    failed = 0
    for overlay in targets:
        docs = render(overlay)
        problems, warnings = check(overlay, docs)
        if strict:
            problems = problems + warnings
            warnings = []
        counts = {kind: len(items) for kind, items in by_kind(docs).items()}
        summary = " ".join(f"{kind}×{n}" for kind, n in sorted(counts.items()))
        if problems:
            failed += 1
            print(f"FAIL {overlay}  ({len(docs)} 份资源: {summary})")
            for item in problems:
                print(f"  - {item}")
        else:
            suffix = f"  ⚠ {len(warnings)} 项提醒" if warnings else ""
            print(f"PASS {overlay}  ({len(docs)} 份资源: {summary}){suffix}")
        for item in warnings:
            print(f"  ! {item}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
