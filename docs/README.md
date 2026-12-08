# SSHops 文档

欢迎阅读 SSHops 项目文档。本文档集旨在帮助开发者理解系统架构、安全设计、运维方式和实现状态。

## 文档索引

| 文档 | 说明 |
|------|------|
| [../sshops/README.md](../sshops/README.md) | 项目概览、快速启动、配置说明 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 系统架构、分层设计、核心组件、状态机、部署架构 |
| [SECURITY.md](SECURITY.md) | 威胁模型、认证授权、凭证加密、SSH 安全、审计、网络安全 |
| [OPERATIONS.md](OPERATIONS.md) | 安装、配置、TLS 反向代理、迁移、备份恢复、故障排查 |
| [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) | 实现进度清单、验证状态、环境限制 |
| [ROADMAP.md](ROADMAP.md) | 本次范围外的后续建议 |

## ADR（架构决策记录）

| 编号 | 标题 | 日期 | 状态 |
|------|------|------|------|
| [001](adr/001-fastapi-vs-django.md) | 选择 FastAPI 而非 Django | 2026-12-04 | 已采纳 |
| [002](adr/002-asyncpg-direct-sql.md) | asyncpg 直接 SQL 而非 ORM | 2026-12-04 | 已采纳 |
| [003](adr/003-apscheduler-3x.md) | APScheduler 3.x 稳定版 | 2026-12-04 | 已采纳 |
| [004](adr/004-native-frontend.md) | 原生前端而非前端框架 | 2026-12-04 | 已采纳 |

## 技术速查

- **Python**: 3.12
- **Web**: FastAPI + Uvicorn
- **数据库**: PostgreSQL 16 + asyncpg（纯参数化 SQL，无 ORM）
- **SSH**: AsyncSSH
- **Telnet**: telnetlib3
- **调度**: APScheduler 3.x（AsyncIOScheduler）
- **加密**: cryptography AES-256-GCM
- **密码哈希**: argon2-cffi
- **JWT**: PyJWT
- **校验**: Pydantic 2.x
- **前端**: 原生 HTML/CSS/JS ES2022 + xterm.js（本地 vendor）
- **迁移**: Alembic
- **包管理**: uv

## 关键约束

> 以下约束在 `docs/IMPLEMENTATION_STATUS.md` 中有对应的状态跟踪。

1. 运行时直接依赖 ≤ 10 个
2. APScheduler 必须为 3.x 稳定版
3. 业务代码**禁止**使用 ORM
4. xterm.js 必须本地 vendor，禁止 CDN
5. 前端**禁止** React/Vue/Angular/jQuery/Bootstrap/Tailwind/构建工具
6. SSH host key 校验**默认开启**
7. Telnet **默认关闭**
8. 凭证 AES-256-GCM 加密，日志中脱敏
9. RBAC 服务端强制，前端隐藏按钮不等于授权
10. 审计日志 append-only，不可篡改
