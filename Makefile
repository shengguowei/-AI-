# 仓储模块 AI Agent —— 单一入口
# 说明：Windows 下若没有 make，用等价命令 `python scripts/dev.py <target>`，见 README。

PY ?= .venv/Scripts/python.exe
API ?= .venv/Scripts/python.exe -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000

.PHONY: help install start stop status dev seed reset migrate test verify lint invariants demo web build-web scan alerts obs backup ci eval-gate eval-schedule clean k8s-check k8s-check-strict k8s-render preflight preflight-strict

help:
	@echo "start       一键启动（自检环境 + 端口避让 + 打开浏览器），等同双击 启动.bat"
	@echo "stop        停止服务"
	@echo "status      查看运行状态"
	@echo "k8s-check   渲染 K8s 清单并做上线前静态自检（探针/资源/权限/容量）"
	@echo "preflight   上线前自检：运行档位 / 母钥 / 备份新鲜度 / 磁盘 / K8s 清单"
	@echo "preflight-strict  同上，按生产口径（--expect-prod --strict），WARN 也算失败"
	@echo "install     创建 .venv 并安装依赖"
	@echo "migrate     初始化/升级数据库结构"
	@echo "seed        导入演示数据集 sku_a_v1（含 SKU-A/SKU-B）"
	@echo "reset       清库并重新 seed"
	@echo "dev         启动 API（默认 127.0.0.1:8000，含前端静态托管）"
	@echo "test        单测 + 集成测试"
	@echo "verify      C1–C12 全量验收 + 不变量检查（DoD 判据）"
	@echo "invariants  只跑不变量检查"
	@echo "demo        CLI 跑 4 个 Agent，打印七段式结论"
	@echo "web         前端开发服务器（Vite，5173）"
	@echo "build-web   构建前端到 apps/web/dist 由 API 托管"
	@echo "scan        手动触发告警巡检（超期审批 / 不变量）"
	@echo "alerts      列出未确认告警"
	@echo "obs         打印黄金指标（成功率 / P95 / 工具失败率）"
	@echo "backup      备份数据库到 data/backups（附带完整性校验与 manifest）"
	@echo "ci          本地跑一遍完整 CI（ruff + 契约 + 测试 + 验收 + 前端构建）"
	@echo "eval-gate   AI 评测门禁：跑样本集并与基线对比，block 时退出 1（CI 用）"
	@echo "eval-schedule 定时评测：trigger=schedule 落库，block 时发告警"
	@echo "drill       用最近一份备份演练迁移（补列/补索引/回填 + 行数核对 + 幂等）"
	@echo "push-alerts 推送未外发的告警到企业微信（独立于 API 进程）"
	@echo "metrics     打印两个 /metrics 端点的前 20 行，确认抓取正常"

start:
	$(PY) scripts/launcher.py start

stop:
	$(PY) scripts/launcher.py stop

status:
	$(PY) scripts/launcher.py status

install:
	python -m venv .venv
	$(PY) -m pip install --no-cache-dir -U pip
	$(PY) -m pip install --no-cache-dir -e ".[dev,stores]"
	cd apps/web && npm install

migrate:
	$(PY) scripts/init_db.py

seed:
	$(PY) scripts/seed.py --dataset sku_a_v1

reset:
	$(PY) scripts/reset.py --dataset all

dev:
	$(API)

test:
	$(PY) -m pytest -q

verify:
	$(PY) -m pytest -q
	$(PY) scripts/verify.py

lint:
	$(PY) -m ruff check .
	$(PY) -m lint_imports 2>/dev/null || $(PY) -c "import subprocess,sys; sys.exit(subprocess.call([r'.venv/Scripts/lint-imports.exe']))"

invariants:
	$(PY) scripts/check_invariants.py

demo:
	$(PY) scripts/demo.py

web:
	cd apps/web && npm run dev

build-web:
	cd apps/web && npm run build

scan:
	$(PY) scripts/scan_alerts.py --scan

alerts:
	$(PY) scripts/scan_alerts.py --list

obs:
	$(PY) scripts/scan_alerts.py --summary

backup:
	$(PY) scripts/backup.py --out data/backups

ci:
	$(PY) scripts/ci.py

eval-gate:
	$(PY) scripts/eval_gate.py

eval-schedule:
	$(PY) scripts/eval_schedule.py

drill:
	$(PY) scripts/migrate_drill.py

push-alerts:
	$(PY) scripts/alert_push.py --once

metrics:
	@echo '--- api :8000 ---'
	@curl -s --max-time 3 http://127.0.0.1:8000/metrics | head -20 || echo "（未启动）"
	@echo '--- hub :8088 ---'
	@curl -s --max-time 3 http://127.0.0.1:8088/metrics | head -20 || echo "（未启动）"

clean:
	rm -rf .venv data apps/web/dist apps/web/node_modules .pytest_cache

# K8s 自检：不需要集群，渲染 + 静态断言。发布前必须过 --strict。
k8s-check:
	$(PY) scripts/k8s_check.py

k8s-check-strict:
	$(PY) scripts/k8s_check.py --strict

k8s-render:
	kubectl kustomize deploy/k8s/overlays/prod

# 上线前自检：档位 / 母钥 / 备份新鲜度 / 磁盘 / K8s 清单。
# 与 make test 的分工：test 回答"代码对不对"，preflight 回答"这套部署能不能接客"。
preflight:
	$(PY) scripts/preflight.py

preflight-strict:
	$(PY) scripts/preflight.py --expect-prod --strict
