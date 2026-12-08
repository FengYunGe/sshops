# 贡献指南

感谢参与 SSHops！提交前请阅读以下约定，它们保证代码库的一致性。

## 开发环境

```bash
cd sshops

# 安装依赖（含开发依赖）
uv sync

# 数据库迁移（需要本地 PostgreSQL 16）
uv run alembic upgrade head
```

## 提交前必须通过本地验证

在 `sshops/` 目录下执行（与 CI 完全一致）：

```bash
make lint          # ruff check
make format-check  # ruff format --check
make typecheck     # mypy --strict
make test          # pytest（集成测试无数据库时自动跳过）
```

或一条命令执行全部：`make verify`

## 架构约定（PR 审查硬标准）

1. **分层严格**：Router → Service → Repository → PostgreSQL，禁止跨层；SQL 只出现在 `repositories/`
2. **所有 SQL 参数化**，禁止拼接用户输入
3. **异步边界**：所有 I/O 必须异步；事件循环内禁止阻塞调用
4. **权限校验在服务端**：新增用户可见功能必须带后端权限判断
5. **运行时直接依赖 ≤ 10 个**：新增依赖必须先在 Issue 中讨论并记录 ADR
6. **异常必须记录上下文**：禁止裸 `except:`、禁止吞异常
7. **不留下未实现代码**：禁止占位函数、`TODO` 伪实现、硬编码成功返回

## 测试要求

- 新功能必须带单元测试；涉及数据库的行为优先用真实 PostgreSQL 的集成测试（`tests/integration/`）
- 远程协议测试使用本地 AsyncSSH 测试服务器，不依赖真实主机
- 不得通过跳过或弱化现有测试来让 CI 变绿

## 提交规范

- Commit Message 用英文祈使句，如 `fix: prevent telnet downgrade on host key mismatch`
- PR 标题与 Commit 一致；描述中说明动机、方案与验证方式
- 保持 PR 聚焦：一个 PR 解决一个问题

## 文档同步

修改 API、数据表、配置项、权限、状态机或部署方式时，请同步更新 `docs/` 对应文档。CI 之外可运行 `make verify-docs` 校验文档与实现一致。
