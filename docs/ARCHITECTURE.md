# SSHops 架构说明

## 1. 系统概述

SSHops 是一个基于 FastAPI + PostgreSQL 的商业级 Web 远程运维平台。通过标准 SSH/Telnet 协议连接目标设备，不在目标安装 Agent。

## 2. 总体分层架构

```mermaid
graph TB
    Browser[浏览器]
    subgraph Web 层
        direction TB
        Router[FastAPI Router<br/>api/routes/*]
        TerminalAPI[Terminal API<br/>WebSocket handler]
    end
    subgraph 应用层
        direction TB
        Service[Service<br/>services/*]
        SessionManager[SessionManager]
        ExecutionDispatcher[ExecutionDispatcher]
        BulkExecutor[BulkExecutor]
    end
    subgraph 数据访问层
        direction TB
        Repository[Repository<br/>repositories/*]
    end
    subgraph 协议层
        direction TB
        Connector[Connector<br/>connectors/*]
    end
    subgraph 存储
        direction TB
        PG[(PostgreSQL 16)]
    end
    subgraph 目标设备
        direction TB
        Target[SSH/Telnet Targets]
    end
    subgraph 调度
        direction TB
        APSched[APScheduler 3.x]
    end

    Browser -- HTTP API --> Router
    Browser -- WebSocket --> TerminalAPI
    Router --> Service
    TerminalAPI --> SessionManager
    SessionManager --> Connector
    Service --> Repository
    APSched --> Service
    Service --> ExecutionDispatcher
    ExecutionDispatcher --> BulkExecutor
    BulkExecutor --> Connector
    Repository -- 参数化 SQL --> PG
    Connector -- SSH/Telnet --> Target
```

## 3. 调用方向约束

| 层级 | 允许调用 | 禁止调用 |
|------|---------|---------|
| Router | Service、Dependencies（鉴权/权限） | Repository、Connector、直接 SQL |
| Terminal API | terminal_service、Service | Repository、直接写 SSH |
| Service | Repository、Connector（terminal/sftp/bulk）、其他 Service | 直接 SQL、WebSocket IO |
| Repository | PostgreSQL（仅参数化 SQL） | 任何业务逻辑、SSH/Telnet |
| Connector | SSH/Telnet 目标设备 | PostgreSQL、业务逻辑、权限检查 |
| Scheduler | scheduler_jobs / BulkExecutor（进程内调用） | 直接 SSH/Telnet 连接 |

## 4. 目录结构

```text
sshops/
├── app/
│   ├── main.py                 # FastAPI 应用入口、lifespan、健康检查、静态挂载
│   ├── config.py               # 配置加载（标准库，不解析 .env）
│   ├── logging_config.py       # JSON 结构化日志
│   ├── exceptions.py           # 统一异常体系
│   ├── middleware.py           # CORS、安全头、请求日志、trace_id、体积限制
│   ├── db/
│   │   ├── pool.py             # asyncpg 连接池管理
│   │   └── transaction.py      # 事务辅助、advisory lock
│   ├── repositories/           # 纯 SQL，无业务逻辑
│   │   ├── users.py            # 用户、角色、权限
│   │   ├── refresh_tokens.py
│   │   ├── assets.py
│   │   ├── credentials.py
│   │   ├── command_rules.py
│   │   ├── command_logs.py
│   │   ├── bulk_jobs.py        # job_executions / job_execution_targets
│   │   ├── scheduled_jobs.py
│   │   ├── scripts.py          # 脚本库与版本
│   │   └── audit_logs.py
│   ├── services/               # 业务逻辑、事务边界、权限前置
│   │   ├── auth.py             # 登录、JWT、Refresh 轮换、限流
│   │   ├── asset_service.py
│   │   ├── credential_service.py
│   │   ├── credential_management.py
│   │   ├── terminal_service.py
│   │   ├── sftp_service.py
│   │   ├── command_engine.py
│   │   ├── bulk_executor.py
│   │   ├── scheduler_service.py
│   │   ├── scheduler_jobs.py   # 重叠策略、失败计数
│   │   └── __init__.py
│   ├── connectors/
│   │   ├── base.py             # Connector 抽象基类
│   │   ├── factory.py          # SSH/Telnet 选择与降级
│   │   ├── ssh.py              # AsyncSSH 实现 + 连接池
│   │   └── telnet.py           # telnetlib3 实现
│   ├── api/
│   │   ├── deps.py             # 鉴权/权限依赖
│   │   └── routes/
│   │       ├── auth.py
│   │       ├── users.py        # 用户、角色、权限
│   │       ├── assets.py
│   │       ├── credentials.py
│   │       ├── command_rules.py
│   │       ├── scripts.py
│   │       ├── bulk.py
│   │       ├── scheduled.py
│   │       ├── terminal.py     # WebSocket 终端
│   │       ├── sftp.py
│   │       └── audit.py
│   ├── schemas/                # Pydantic 校验模型
│   │   ├── auth.py
│   │   ├── cmdb.py
│   │   ├── credentials.py
│   │   ├── commands.py
│   │   ├── bulk.py
│   │   ├── scheduled.py
│   │   └── scripts.py
│   └── static/
│       ├── css/app.css
│       ├── js/app.js、api.js、ui.js、pages/*.js
│       └── js/vendor/          # xterm.js 5.3.0 / addon-fit 0.10.0
├── migrations/                 # Alembic 迁移
├── tests/
│   ├── unit/
│   └── integration/            # 需真实 PostgreSQL
├── scripts/create_admin.py
├── storage/recordings/         # 录制目录（录制功能尚未实现）
├── Dockerfile
└── compose.yaml
```

## 5. 核心组件设计

### 5.1 身份认证与 RBAC

```mermaid
graph LR
    Login[POST /api/auth/login] --> Verify[argon2 校验密码]
    Verify --> GenToken[签发 Access JWT 15min + Refresh 7d]
    GenToken --> StoreRefresh[(写入 refresh_tokens 表)]
    Request[每次请求] --> DepAuth[HTTP Bearer Token / WebSocket 首帧]
    DepAuth --> Parse[PyJWT 解析]
    Parse --> CheckPerm[服务端 RBAC 校验]
    CheckPerm --> Allow[允许 / 拒绝]
```

**RBAC 三维度**：角色（role）+ 资产组范围（asset_group_id，支持通配全部）+ 操作类型（operation_type）

**操作类型枚举**：
`terminal`、`bulk_command`、`bulk_script`、`script_manage`、`schedule_manage`、`asset_manage`、`credential_manage`、`audit_view`、`user_manage`、`read_only_command`、`config_change`、`asset_view`、`group_view`、`script_view`、`rule_view`、`schedule_view`、`job_view`

### 5.2 SSH 连接池

```mermaid
graph TB
    App[应用请求 SSH 连接] --> Pool{按目标 asset_id 查池}
    Pool -- 已存在且健康 --> Reuse[复用连接]
    Pool -- 不存在 --> Lock[目标级 asyncio.Lock]
    Lock --> Establish[AsyncSSH.connect]
    Establish --> Store[存入池中]
    Store --> Reuse
    Pool -- 存在但失效 --> Close[关闭]
    Close --> Establish
    Timer[5分钟空闲驱逐定时器] --> Cleanup[清理空闲连接]
```

**并发控制**：同一目标的连接建立有独立 asyncio.Lock（避免并发重复握手），不同目标之间完全并发。

**健康检查**：复用前检查底层连接未关闭且 `peername` 存在；连接池有后台清理循环按空闲 TTL 驱逐。

**错误分类**：`connect_failed`、`auth_failed`、`timeout`、`host_key_failed`、`protocol_error`、`remote_nonzero_exit`

### 5.3 WebSocket 终端会话

当前实现（V1）：

```mermaid
stateDiagram-v2
    [*] --> Accepted: WebSocket /api/terminal/{asset_id}
    Accepted --> Authenticated: 15s 内首帧 auth（JWT）
    Accepted --> Rejected: 超时 / 无效凭证 / 权限不足
    Authenticated --> Connected: 建立 SSH/Telnet 会话
    Connected --> Closed: 客户端断开 / SSH 关闭 / 服务端关闭
    Closed --> [*]
```

**协议消息类型（当前实现）**：
| 方向 | 消息类型 | 说明 |
|------|---------|------|
| C→S | `auth` | 首帧认证，携带 JWT 与 cols/rows |
| C→S | `input` | 用户键盘输入（JSON 文本帧） |
| C→S | `resize` | 终端尺寸变更 |
| C→S | `ping` | 心跳 |
| S→C | 二进制帧 | 终端原始输出（**二进制传输，非 Base64**） |
| S→C | `ready` | 会话建立，含 protocol/insecure/asset |
| S→C | `error` | 错误信息 |
| S→C | `pong` | 心跳响应 |

**关闭码**：4401 认证失败、4403 无权限、4408 握手超时、4502 连接目标失败。

**Token 传输**：只在 WebSocket 消息中传输，不放在 URL 或查询字符串。

**未实现（V1 范围外）**：2MiB 环形缓冲、断线 detached 保留、重连 replay、管理员强制结束、asciicast v2 录制/回放、单用户并发会话数限制。

**部署约束**：V1 默认单进程、单 Uvicorn worker。WebSocket 活会话为**进程内内存态**。多实例部署需会话粘性，进程故障会丢失会话。**这不是跨节点高可用方案**。

### 5.4 批量执行

```mermaid
flowchart TD
    User[用户提交批量任务] --> Preview[目标预览 + 权限检查]
    Preview --> Rules[命令规则匹配<br/>block/confirm/warn]
    Rules --> Store[写入 job_executions + job_execution_targets]
    Store --> Exec[执行器按策略调度]
    Exec --> Parallel[parallel: 并发 Semaphore]
    Exec --> Serial[serial: 逐台串行]
    Exec --> Rolling[rolling: 批次 + 熔断]
    Parallel --> Result[逐目标结果持久化]
    Serial --> Result
    Rolling --> Result
```

**错误策略**：`stop_on_error` / `continue_on_error`

**Rolling 熔断**：连续失败比例 ≥ `batch_failure_threshold` → 触发熔断 → 未执行目标标记 `skipped`

**并发上限**：默认 `max_concurrency=20`（Semaphore 控制），可配置

**结果读取**：通过 `GET /api/bulk/jobs/{id}/targets` 逐目标查询；JSON/CSV 导出接口**未实现**。

### 5.5 定时任务（当前实现：进程内 APScheduler）

```mermaid
flowchart TD
    Job[(scheduled_jobs)] --> APSched[APScheduler 3.x AsyncIOScheduler<br/>按 Cron 触发]
    APSched --> Overlap[重叠策略检查<br/>skip / queue<br/>asyncio.Lock + DB running 查询]
    Overlap --> Create[创建 job_execution 记录]
    Create --> Exec[进程内调用 BulkExecutor]
    Exec --> Result[逐目标结果写回]
    Result --> Failure[更新 consecutive_failures]
    Failure --> Threshold{≥ failure_threshold?}
    Threshold --> Yes[记录告警日志]
    Threshold --> No[结束]
```

**已实现**：
- Cron 最近 5 次运行时间预览（支持 5/6 段 Cron 与 IANA 时区）
- 重叠策略 `skip`（默认）与 `queue`
- 连续失败计数，达到阈值写告警日志
- `APP_ROLE=web` 不启动调度；`scheduler`/`all` 启动

**未实现（V1 范围外）**：
- PostgreSQL Dispatcher（`FOR UPDATE SKIP LOCKED` 领取队列）、advisory lock 跨进程互斥
- 失败重试、指数退避与 jitter
- Webhook 告警与 SSRF 防护

**部署约束**：Scheduler 只能启动 1 个实例。多实例同时运行 `APP_ROLE=all/scheduler` 会导致重复调度（当前无跨进程锁）。

## 6. 数据库核心设计

### 6.1 连接与事务
- asyncpg 连接池，默认 `DB_POOL_MIN=2` / `DB_POOL_MAX=20`
- `db/pool.py` 管理连接池生命周期
- `db/transaction.py` 提供事务上下文和 advisory lock 封装
- 所有业务写入必须在事务中完成

### 6.2 状态机设计

**job_executions 状态**：`pending → running → (success | failed | partial_success | cancelled | skipped)`

**scheduled_jobs 状态**：`enabled | disabled`（运行时状态在 job_executions 中）

### 6.3 软删除
- 业务表（assets、credentials、roles 等）支持软删除（`deleted_at` 字段）
- 审计日志、命令日志、执行历史为 append-only，**禁止更新或删除**

### 6.4 时间处理
- 所有时间字段使用 `timestamptz`（UTC）
- 定时任务的 Cron 预览接受 IANA 时区参数；其余界面统一按浏览器本地时区显示（无用户级时区设置）

### 6.5 关键索引
- `assets(group_id)`、`assets(ci_type)`、`assets` 的 tags GIN 索引
- `command_logs(asset_id, executed_at)`
- `job_executions(scheduled_job_id, started_at)`
- `audit_logs(user_id, created_at)`
- `scheduled_jobs(enabled, next_run_at)`

## 7. 错误处理

### 7.1 统一错误响应格式
```json
{
  "error_code": "RULE_BLOCKED",
  "message": "命令被风险规则阻止",
  "detail": { "rule_id": 5, "matched_at": "block" },
  "trace_id": "abc-123-def"
}
```

### 7.2 错误码分类
| 类别 | 示例 | HTTP 状态码 |
|------|------|-------------|
| 认证 | AUTH_INVALID_CREDENTIALS | 401 |
| 权限 | RBAC_FORBIDDEN | 403 |
| 参数 | VALIDATION_ERROR | 422 |
| 业务 | ASSET_NOT_FOUND | 404 |
| 业务 | RULE_BLOCKED | 400 |
| 业务 | CONNECT_FAILED | 502 |
| 系统 | INTERNAL_ERROR | 500 |

## 8. 部署架构

```mermaid
graph TB
    subgraph Production
        direction TB
        subgraph web-instance[Web 实例 × N]
            direction TB
            Web[FastAPI<br/>APP_ROLE=web<br/>Uvicorn, 1 worker]
        end
        subgraph scheduler-instance[Scheduler 实例 × 1]
            direction TB
            Scheduler[APScheduler<br/>APP_ROLE=scheduler]
        end
        subgraph pg[PostgreSQL 16]
            direction TB
            PG[(主库)]
        end
        subgraph recorder[录制存储（规划，未实现）]
            direction TB
            FS[/storage/recordings/]
        end
    end
    Nginx[Nginx 反向代理<br/>TLS 终止] --> Web
    Web --> PG
    Scheduler --> PG
    Web --> FS
    Scheduler --> FS
    Browser[浏览器] --> Nginx
```

**关键约束**：
- 每个 Web 实例**只有 1 个 Uvicorn worker**（WebSocket 会话为进程内内存态）
- Scheduler **只能有 1 个实例**：当前没有跨进程锁，多实例会重复调度
- 使用 Nginx 做 TLS 终止和 WebSocket 代理，设置 `proxy_read_timeout` 等参数

## 9. 已知限制（诚实声明）

| 限制 | 说明 | 缓解措施 |
|------|------|---------|
| 交互式终端命令规则不可靠 | PTY 字节流无法可靠还原 shell 语义 | 文档诚实声明，真正的强制限制依赖目标主机权限 |
| WebSocket 会话不跨进程 | 单进程内存态，进程故障丢失 | 单 worker + 进程守护；多实例需会话粘性 |
| 无 Redis/消息队列 | 不使用 Celery/Redis | 调度在进程内执行；未实现 Dispatcher 与跨进程锁，scheduler 只能单实例 |
| 无 Agent | 不在目标设备安装任何东西 | SSH/Telnet 原生协议覆盖大部分场景 |
| 无高可用方案 | V1 无多数据中心 HA | 文档说明单实例边界 |
