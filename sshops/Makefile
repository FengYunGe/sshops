# =============================================================================
# SSHops Makefile
# =============================================================================
#
# 使用前：export PATH="$HOME/.local/bin:$PATH"（uv 所在目录）
# 所有命令在 sshops/ 目录下执行
# =============================================================================

SHELL := /bin/bash

PYTHON := python3
UV := uv
ALEMBIC := $(UV) run alembic
PYTEST := $(UV) run pytest
RUFF := $(UV) run ruff
MYPY := $(UV) run mypy
PIP_AUDIT := $(UV) run pip-audit

.PHONY: help install lock install-dev sync migrate upgrade downgrade \
        create-admin run test test-cov test-integration soak drill verify-docs \
        lint format-check typecheck audit verify \
        clean docker-build docker-up docker-down

help: ## 显示帮助
	@awk 'BEGIN {FS = ":.*##"; printf "\n用法:\n"} /^[a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2 } /^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) } ' $(MAKEFILE_LIST)

# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------

##@ 依赖管理

install: ## 安装运行时依赖
	$(UV) sync --no-dev

install-dev: ## 安装全部依赖（含 dev）
	$(UV) sync --group dev

sync: install-dev ## 等价于 install-dev

lock: ## 刷新并检查 uv.lock
	$(UV) lock --group dev
	$(UV) lock --check

# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------

##@ 数据库

migrate: ## 执行 Alembic 迁移（升级到最新）
	$(ALEMBIC) upgrade head

upgrade: migrate ## 同 migrate

downgrade: ## 回退一个版本
	$(ALEMBIC) downgrade -1

##@ 管理员

create-admin: ## 创建管理员账号：make create-admin USER=admin PASS=Pass123
	@if [ -z "$(USER)" ] || [ -z "$(PASS)" ]; then \
		echo "用法: make create-admin USER=yourname PASS=yourpass [EMAIL=email@example.com]"; exit 1; fi
	$(UV) run python scripts/create_admin.py --username $(USER) --password $(PASS) $(if $(EMAIL),--email $(EMAIL),)

# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------

##@ 运行

run: ## 启动应用（开发单实例）
	APP_ROLE=all $(UV) run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --reload

run-web: ## 仅启动 Web（生产角色）
	APP_ROLE=web $(UV) run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

run-scheduler: ## 仅启动调度器（生产角色）
	APP_ROLE=scheduler $(UV) run python -m app.main

# ---------------------------------------------------------------------------
# 质量检查
# ---------------------------------------------------------------------------

##@ 质量检查

test: ## 运行全部测试
	$(PYTEST) -q

test-cov: ## 运行单元测试并输出覆盖率（低于阈值时失败）
	$(PYTEST) -q -m "not integration" \
		--cov=app --cov-report=term-missing --cov-report=xml:coverage.xml --cov-fail-under=40

test-ssh: ## 运行 SSH 相关测试
	$(PYTEST) -q -m ssh

test-integration: ## 运行集成测试（需要真实 PostgreSQL）
	$(PYTEST) -q -m integration

soak: ## 生产级 soak 负载（需要运行中的服务与 SOAK_* 环境变量）
	$(UV) run python scripts/run_soak.py

drill: ## 生产级故障演练（SCENARIO=cancel|unreachable|db-restart|overlap）
	@if [ -z "$(SCENARIO)" ]; then echo "用法: make drill SCENARIO=cancel"; exit 1; fi
	$(UV) run python scripts/production_drill.py --scenario $(SCENARIO)

verify-docs: ## 校验文档命令/配置与实现一致
	$(UV) run python scripts/verify_docs_consistency.py

lint: ## ruff lint 检查
	$(RUFF) check .

lint-fix: ## ruff 自动修复
	$(RUFF) check . --fix

format: ## ruff 格式化
	$(RUFF) format .

format-check: ## 格式检查（不修改）
	$(RUFF) format --check .

typecheck: ## mypy strict 类型检查
	$(MYPY) --strict app

audit: ## pip-audit 依赖安全检查
	$(PIP_AUDIT)

# ---------------------------------------------------------------------------
# 完整验证
# ---------------------------------------------------------------------------

##@ 完整验证

verify: lock lint format-check typecheck test audit ## 执行全部验证并汇总退出码
	@echo ""
	@echo "=== 验证完成 ==="

# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------

##@ Docker

docker-build: ## 构建 Docker 镜像
	docker build -t sshops:latest .

docker-up: ## 启动 Compose
	docker compose up -d --build

docker-down: ## 停止 Compose
	docker compose down

docker-logs: ## 查看应用日志
	docker compose logs -f sshops-app

# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

##@ 清理

clean: ## 清理缓存和临时文件
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .mypy_cache .pytest_cache .ruff_cache .coverage htmlcov dist build
	rm -rf storage/recordings/*.cast
	@echo "清理完成"
