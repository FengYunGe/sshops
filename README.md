# SSHops

[![CI](https://github.com/FengYunGe/sshops/actions/workflows/ci.yml/badge.svg)](https://github.com/FengYunGe/sshops/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> 面向生产的 Web 远程运维平台：通过标准 SSH / Telnet 协议管理目标设备，**不在目标主机安装 Agent**。

SSHops 提供统一的 Web 控制台，用于资产管理、Web 终端、SFTP 文件传输、批量命令执行、脚本库与定时任务，并以 RBAC、凭证加密和全链路审计作为安全底座。

## 核心特性

- **身份认证与 RBAC** — JWT + Refresh Token 轮换与重放检测；角色 × 资产组 × 操作类型的三维授权
- **CMDB 资产管理** — 资产 / 资产组 / 标签 / 关系（防循环）与变更版本记录
- **Web 终端** — WebSocket + xterm.js，多标签、首帧认证、SSH / Telnet 会话、窗口自适应
- **SFTP 文件管理** — 浏览、上传 / 下载、目录与重命名操作，路径穿越防护
- **批量执行** — parallel / serial / rolling 三种策略、失败熔断、并发控制、逐目标结果持久化
- **脚本库** — 版本管理、参数替换，复用批量执行器
- **定时任务** — APScheduler 3.x 单进程调度、Cron 预览、重叠策略、连续失败计数
- **命令风险规则** — block / confirm / warn 服务端判定
- **审计日志** — 认证 / 资产 / 凭证 / 终端 / SFTP / 批量 / 定时 / 规则事件，append-only，敏感字段脱敏
- **凭证安全** — AES-256-GCM 加密存储，解密范围限定在连接边界

## 技术栈

| 层 | 技术 |
|----|------|
| 语言 | Python 3.12 |
| Web 框架 | FastAPI + Uvicorn |
| 数据库 | PostgreSQL 16 + asyncpg（参数化 SQL，无 ORM） |
| 远程协议 | AsyncSSH + telnetlib3 |
| 调度 | APScheduler 3.x（AsyncIOScheduler） |
| 加密 | cryptography（AES-256-GCM）、argon2-cffi、PyJWT |
| 前端 | 原生 HTML / CSS / JavaScript（ES2022）+ 本地 vendor 的 xterm.js |
| 迁移 | Alembic |
| 包管理 | uv |

## 项目结构

```
.
├── docs/                     # 架构、安全、运维、实现状态、ADR
├── sshops/
│   ├── app/
│   │   ├── api/routes/       # HTTP / WebSocket 路由（协议适配层）
│   │   ├── services/         # 业务逻辑、权限、事务边界
│   │   ├── repositories/     # SQL 唯一归属层（参数化查询）
│   │   ├── connectors/       # SSH / Telnet 协议实现
│   │   ├── schemas/          # Pydantic 校验模型
│   │   ├── db/               # 连接池与事务
│   │   └── static/           # 前端静态资源（含本地 vendor 的 xterm.js）
│   ├── migrations/           # Alembic 迁移脚本
│   ├── tests/                # pytest（unit + integration）
│   ├── scripts/              # 运维脚本（如 create_admin.py）
│   ├── Dockerfile
│   ├── compose.yaml
│   ├── pyproject.toml
│   └── uv.lock
├── LICENSE                   # Apache License 2.0
└── NOTICE
```

## 快速开始

### 方式一：Docker Compose

```bash
cd sshops
cp .env.example .env            # 按需填写，或通过 shell 导出环境变量
# 必填：MASTER_KEY、JWT_SECRET、POSTGRES_PASSWORD
docker compose up -d --build
```

访问 `http://127.0.0.1:8000/ui`。

### 方式二：本地开发

```bash
cd sshops

# 1. 安装依赖
uv sync

# 2. 生成并导出环境变量（应用直接读取进程环境，不解析 .env 文件）
export POSTGRES_DSN="postgresql://sshops:your-password@127.0.0.1:5432/sshops"
export MASTER_KEY="$(python3 -c 'import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())')"
export JWT_SECRET="$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')"

# 3. 数据库迁移
uv run alembic upgrade head

# 4. 创建管理员（启动后可用该账号登录）
uv run python scripts/create_admin.py --username admin --password "StrongPass123"

# 5. 启动
APP_ROLE=all uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> ⚠️ `MASTER_KEY` 用于加密存储凭证；**必须持久备份**，重新生成会导致已存凭证无法解密。

### 常用命令

| 命令 | 说明 |
|------|------|
| `uv sync` | 安装依赖 |
| `uv run alembic upgrade head` | 执行数据库迁移 |
| `uv run pytest -q` | 运行测试 |
| `uv run pytest -m "not integration"` | 仅运行不依赖数据库的测试 |
| `uv run ruff check .` | Lint 检查 |
| `uv run ruff format --check .` | 格式检查 |
| `uv run mypy --strict app scripts` | 类型检查 |
| `uv run pip-audit` | 依赖安全审计 |
| `docker compose up -d --build` | Docker 构建并启动 |

## 架构约束

- 严格分层：Router → Service → Repository → PostgreSQL，禁止跨层访问
- Connector 只处理 SSH / Telnet 协议，不直接访问数据库
- 所有 SQL 使用参数化查询，禁止拼接
- 凭证从不明文入库或出现在 API 响应 / 日志中
- 前端仅使用原生技术栈，xterm.js 必须本地 vendor，不依赖 CDN
- 运行时直接依赖控制在 10 个以内

## 文档

| 文档 | 说明 |
|------|------|
| [docs/README.md](docs/README.md) | 文档入口与索引 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 系统架构、分层、状态机、部署架构 |
| [docs/SECURITY.md](docs/SECURITY.md) | 威胁模型、认证授权、加密、RBAC、审计 |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | 安装、配置、TLS 反向代理、迁移、备份恢复 |
| [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md) | 实现进度与验证状态 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 后续规划 |
| [docs/adr/](docs/adr/) | 架构决策记录（ADR） |
| [sshops/README.md](sshops/README.md) | 主应用开发说明 |

## 安全说明

- 默认启用 SSH host key 校验；Telnet 默认关闭，仅在资产显式允许时降级并全程审计。
- 生产部署必须启用 HTTPS / HSTS（见 [docs/OPERATIONS.md](docs/OPERATIONS.md)）。
- 如发现安全问题，请通过仓库 Issue 或私下联系维护者，勿公开披露可利用细节。

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 许可。第三方组件许可见 [NOTICE](NOTICE)。
