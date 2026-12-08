# ADR-003：选择 APScheduler 3.x 稳定版

## 状态
已采纳（2026-12-04）

## 背景
SSHops 需要定时任务能力，包括 Cron 调度、重试、重叠策略、数据库级去重和 Webhook 告警。需要选择调度框架。

## 决策
使用 **APScheduler 3.x 稳定版**（当前最新稳定 3.10.x），使用 `AsyncIOScheduler`。

## 理由

### APScheduler 3.x 优势
1. **成熟稳定**：3.x 系列经过多年生产验证，API 稳定，文档完善。
2. **原生 asyncio 支持**：`AsyncIOScheduler` 与 FastAPI 事件循环无缝集成。
3. **Cron 表达式**：原生支持 5 段 Cron，与需求一致。
4. **丰富的触发器**：支持 Cron、Date、Interval，满足定时任务场景。
5. **轻量**：不依赖 Redis/ZeroMQ/消息队列等外部组件，符合"运行时依赖 ≤ 10"的约束。

### 为什么不用 APScheduler 4.x
4.x 处于 alpha/beta 阶段（2026-12-04），API 仍在变化，缺少生产验证。项目要求 APScheduler 必须为 3.x 稳定版，禁止 4.x。

### 放弃其他方案的原因
1. **Celery Beat**：依赖 Redis/RabbitMQ + Celery，违反"禁止 Redis、Celery"的约束。
2. **Schedule 库**：简单但无 Cron 支持，无重叠策略，无重试。
3. **Dramatiq/RQ**：同样依赖消息队列，违反约束。
4. **系统 crontab**：难以与应用内权限模型、审计日志、状态管理集成。

## 关键设计：APScheduler 不直接执行 SSH 命令

APScheduler 只负责**触发时机**：
1. 到达 Cron 时间 → APScheduler 创建一条 `job_executions` 记录（状态 = pending），写入 PostgreSQL。
2. 独立的 ExecutionDispatcher 进程/协程从 PostgreSQL 领取 pending 记录（使用 `FOR UPDATE SKIP LOCKED` + PostgreSQL advisory lock 防止多实例重复领取）。
3. Dispatcher 调用 BulkExecutor 执行实际的 SSH/Telnet 连接和命令下发。

这样设计的好处：
- 调度与执行解耦
- 多 scheduler 实例安全（数据库锁保证只执行一次）
- 执行可重试、可熔断、可审计
- 执行历史持久化在数据库

## 生产部署建议
同一代码通过 `APP_ROLE=web|scheduler|all` 区分：
- `web`：只启动 FastAPI 应用，不启动 scheduler
- `scheduler`：启动 scheduler + dispatcher
- `all`：单实例模式（仅开发/演示）

生产推荐拆分 `web` 和 `scheduler` 为独立容器，防止 Web 请求高峰影响定时任务。

## 后果
- scheduler 生命周期由 FastAPI lifespan 管理（`app.startup`/`app.shutdown` 或 `lifespan` 上下文）。
- 禁止在 APScheduler job 回调中直接建立 SSH 连接。
- 所有任务状态变迁（pending → running → success/failed/skipped）必须持久化到 PostgreSQL。

## 不考虑的替代方案
- APScheduler 4.x alpha/beta
- Celery + Beat
- schedule 库
- 系统 crontab
