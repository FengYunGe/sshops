# SSHops

> 商业级 Web 远程运维平台：通过标准 SSH/Telnet 协议管理目标设备，不在目标安装 Agent。

## 快速特性

- **身份认证 + RBAC**：JWT + Refresh Token 轮换/重放检测 + 三维权限（角色 × 资产组 × 操作类型）
- **CMDB 资产管理**：资产 CRUD、组、标签、关系（防循环）、版本变更
- **Web 终端**：WebSocket + xterm.js、多标签、首帧认证、SSH/Telnet 会话、窗口 resize
- **SFTP 文件管理**：浏览、上传（10MB）、下载（20MB）、目录/重命名/删除、路径穿越防护
- **Telnet 自动降级**：仅资产显式允许时降级，全程审计明文风险
- **批量执行**：parallel / serial / rolling 三策略、熔断、并发控制、逐目标持久化
- **脚本库**：版本管理、参数替换、复用批量执行器
- **定时任务**：APScheduler 3.x 单进程调度、Cron 预览、重叠策略（skip/queue）、连续失败计数
- **命令风险规则**：block / confirm / warn 服务端判定（批量执行中 confirm 按拦截处理）
- **审计日志**：认证/资产/凭证/终端/SFTP/批量/定时/规则事件、append-only、敏感脱敏

> **V1 未实现能力**（详见 [docs/IMPLEMENTATION_STATUS.md](../docs/IMPLEMENTATION_STATUS.md)）：
> 终端环形缓冲/断线重连/asciicast 录制、CSV 导入、批量结果导出、PostgreSQL Dispatcher、
> 重试退避、Webhook 告警、录制回放。文档与代码不一致时以代码和实现状态文档为准。

## 技术栈

| 层 | 技术 |
|----|------|
| 语言 | Python 3.12 |
| Web 框架 | FastAPI + Uvicorn |
| 数据库 | PostgreSQL 16 + asyncpg（纯参数化 SQL，无 ORM） |
| 协议 | AsyncSSH + telnetlib3 |
| 调度 | APScheduler 3.x AsyncIOScheduler |
| 加密 | cryptography AES-256-GCM |
| 前端 | 原生 HTML/CSS/JS ES2022 + xterm.js（本地 vendor） |
| 迁移 | Alembic |
| 包管理 | uv |

## 项目结构

```
MyProject/
├── docs/                    # 架构、安全、运维、实现状态、ADR
├── sshops/
│   ├── app/                 # FastAPI 应用
│   │   ├── db/              # 数据库连接池 + 事务
│   │   ├── repositories/    # SQL 唯一归属层
│   │   ├── services/        # 业务逻辑 + 权限 + 事务边界
│   │   ├── connectors/      # SSH/Telnet 协议实现
│   │   ├── api/routes/      # FastAPI Router（协议适配层）
│   │   ├── schemas/         # Pydantic 校验模型
│   │   └── static/          # 前端静态文件（含本地 vendor 的 xterm.js）
│   ├── migrations/          # Alembic 迁移
│   ├── tests/               # pytest（unit + integration）
│   ├── scripts/             # create_admin.py
│   ├── storage/             # 运行时数据目录（录制等）
│   ├── pyproject.toml
│   ├── uv.lock
│   ├── Dockerfile
│   └── compose.yaml
└── docs/                    # 架构、安全、运维、实现状态、ADR
```

## 快速开始

```bash
# 进入项目
cd sshops

# 安装依赖
uv sync

# 配置环境变量（应用直接读取进程环境，不解析 .env 文件）
# 可参考 .env.example，在 shell 中 export，或使用 docker compose 的 environment
export POSTGRES_DSN="postgresql://sshops:密码@127.0.0.1:5432/sshops"
export MASTER_KEY="$(python3 -c 'import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())')"
export JWT_SECRET="$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')"

# 注意：生产环境必须持久保存 MASTER_KEY；重新生成会导致已存凭证无法解密。

# 数据库迁移
uv run alembic upgrade head

# 创建管理员
uv run python scripts/create_admin.py --username admin --password "StrongPass123"

# 启动
APP_ROLE=all uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 常用命令

| 命令 | 说明 |
|------|------|
| `uv sync` | 安装依赖 |
| `uv run alembic upgrade head` | 执行数据库迁移 |
| `uv run python scripts/create_admin.py` | 创建管理员 |
| `uv run uvicorn app.main:app` | 启动应用 |
| `uv run pytest -q` | 运行测试 |
| `uv run ruff check .` | Lint 检查 |
| `uv run ruff format --check .` | 格式检查 |
| `uv run mypy --strict app scripts` | 类型检查 |
| `uv run pytest -m "not integration"` | 仅运行不依赖数据库的测试 |
| `uv run pip-audit` | 依赖安全审计 |
| `docker compose run --rm migrate` | 容器内执行数据库迁移（含 Alembic） |
| `docker compose up -d --build` | Docker 构建并启动 |

## 架构约束

- Router → Service → Repository → PostgreSQL（严格分层，禁止跨层）
- Connector 只做 SSH/Telnet 协议，不直接读写数据库
- Scheduler 只创建待执行记录，不直接 SSH
- 所有 SQL 参数化；凭证从不明文入库/出户
- 运行时直接依赖 **10 个**（硬限制）

## 文档

| 文档 | 说明 |
|------|------|
| [docs/README.md](../docs/README.md) | 文档入口 |
| [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) | 架构、分层、状态机、部署 |
| [docs/SECURITY.md](../docs/SECURITY.md) | 威胁模型、加密、RBAC、审计 |
| [docs/OPERATIONS.md](../docs/OPERATIONS.md) | 安装、配置、迁移、备份恢复 |
| [docs/IMPLEMENTATION_STATUS.md](../docs/IMPLEMENTATION_STATUS.md) | 实现进度、验证状态 |
| [docs/ROADMAP.md](../docs/ROADMAP.md) | 后续建议 |
| [docs/adr/](../docs/adr/) | 架构决策记录（4 篇） |

## 许可证

本项目采用 [Apache License 2.0](../LICENSE) 许可。
