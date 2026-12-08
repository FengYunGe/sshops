# SSHops 运维文档

## 1. 系统要求

- **操作系统**: Linux（Ubuntu 22.04+、CentOS 8+、Debian 12+）
- **Python**: 3.12
- **PostgreSQL**: 16
- **内存**: 最低 1GB，推荐 2GB+（取决于并发终端会话数）
- **磁盘**: 视录制文件保留策略而定，建议 ≥ 20GB
- **网络**: 能访问目标设备的 SSH/Telnet 端口

## 2. 快速启动（开发模式）

```bash
# 克隆或进入项目目录
cd /path/to/MyProject/sshops

# 创建虚拟环境并安装依赖
uv sync

# 初始化 PostgreSQL 数据库（开发模式可使用本地）
export POSTGRES_DSN="postgresql://user:pass@localhost:5432/sshops"
export MASTER_KEY="base64-encoded-32-byte-key"
export JWT_SECRET="a-strong-secret"

# 执行数据库迁移
uv run alembic upgrade head

# 创建管理员账号
uv run python scripts/create_admin.py --username admin --password "StrongPass123" --email admin@example.com

# 启动应用（开发单实例模式）
APP_ROLE=all uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --log-level info
```

启动后访问：http://localhost:8000/ui （`/` 会 302 跳转到 `/ui`）

## 3. Docker 部署（推荐）

```bash
cd /path/to/MyProject/sshops

# 1. 准备环境变量
cp .env.example .env
# 编辑 .env，设置所有必需变量

# 2. 构建并启动数据库与迁移容器
docker compose up -d --build postgres
docker compose run --rm migrate   # 使用含 Alembic 的 migrator 镜像执行 migration

# 3. 启动应用并创建管理员（运行镜像内无 uv，直接使用 venv python）
docker compose up -d --no-build sshops-app
docker compose exec sshops-app \
  /app/.venv/bin/python scripts/create_admin.py \
  --username admin \
  --password "StrongPass123" \
  --email admin@example.com

# 4. 查看状态
docker compose ps
docker compose logs -f sshops-app
```

### 生产部署架构

```yaml
# compose.yaml（生产建议）
services:
  postgres:
    # ... PostgreSQL 16 配置
  
  sshops-web:
    # APP_ROLE=web，单 worker
    # 对外不暴露，由 Nginx 反代
  
  sshops-scheduler:
    # APP_ROLE=scheduler，单独启动
    # 只启动 scheduler + dispatcher
    # 必须且只能启动 1 个实例
```

独立 scheduler 进程入口：`APP_ROLE=scheduler python -m app.main`（等价于 `make run-scheduler`）。
默认监听 `127.0.0.1:8001`（可用 `SCHEDULER_HOST` / `SCHEDULER_PORT` 覆盖），仅供本机健康检查，不对外暴露。

**不要**在生产环境用 `APP_ROLE=all` + 多 Compose 实例，这会导致多个 scheduler 运行，虽然数据库锁能防重复执行，但浪费资源且难以排查问题。

**启动对账按角色隔离**：`job_executions.executor_role` 记录创建该执行记录的进程角色（`web` / `scheduler` / `all`）。
拆分部署时，每个进程启动只把**本角色**遗留的 `pending/running` 作业标记为 `interrupted`，不会误伤另一进程正在执行的作业；
`APP_ROLE=all` 对账全部遗留行。该字段由迁移 `0014` 引入。
切换部署角色（如从 `all` 改为 `web` + `scheduler`）前，建议先用 `APP_ROLE=all` 启动一次完成遗留作业对账，再切换角色。

## 4. TLS 反向代理

SSHops 应用本身监听 HTTP，**生产必须通过 TLS 反向代理**。

浏览器默认使用 HttpOnly Cookie 会话（`sshops_at` / `sshops_rt` / `sshops_csrf`）。反向代理必须：
- 传递 `X-Forwarded-Proto: $scheme`，否则应用无法判断 HTTPS，Cookie 不会带 `Secure`；
- 原样转发 `Cookie` 与 `Set-Cookie` 头，不得改写 Cookie Path；
- 保持 `Host` 与浏览器访问域名一致，否则 Cookie 模式的 Origin 校验会拒绝写请求；
- 不要缓存 `/api/*`、`/`、`/ui`（应用已返回 `Cache-Control: no-store`）。

### Nginx 示例

```nginx
server {
    listen 443 ssl http2;
    server_name sshops.example.com;

    ssl_certificate     /etc/letsencrypt/live/sshops.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/sshops.example.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;

    client_max_body_size 100M;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    location /api/terminal/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 1800s;  # 30 分钟，匹配 detached 会话过期
        proxy_send_timeout 1800s;
    }
}
```

### Caddy 示例

```caddyfile
sshops.example.com {
    reverse_proxy /api/terminal/ localhost:8000 {
        transport http {
            read_timeout  1800s
            write_timeout 1800s
        }
    }
    reverse_proxy localhost:8000
}
```

## 5. 配置参考

### 必需环境变量

| 变量 | 说明 | 格式 | 示例 |
|------|------|------|------|
| `MASTER_KEY` | 凭证加密主密钥 | Base64 编码的 32 字节 | `aGVsbG93b3JsZA==` |
| `JWT_SECRET` | JWT 签名密钥 | 任意长字符串 | `super-secret-random-string` |
| `POSTGRES_DSN` | PostgreSQL 连接串 | `postgresql://user:pass@host:port/db` | `postgresql://sshops:***@pg:5432/sshops` |
| `APP_ROLE` | 应用角色 | `web` / `scheduler` / `all` | `web` |

### 可选环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `SSH_KNOWN_HOSTS` | 空 | known_hosts 文件路径（生产必须设置） |
| `TELNET_ALLOWED_GLOBALLY` | `false` | 是否全局允许 Telnet |
| `TERMINAL_BUFFER_BYTES` | `2097152` | 每终端输出缓冲大小（字节） |
| `TERMINAL_DETACHED_TTL` | `1800` | detached 会话保留时间（**字段已预留，断线重连未实现**） |
| `TERMINAL_MAX_SESSIONS_PER_USER` | `10` | 单用户并发终端会话上限（资源保护） |
| `TERMINAL_MAX_SESSIONS_TOTAL` | `100` | 全进程并发终端会话总量上限（对齐 Ansible forks；`0`=不限制） |
| `TERMINAL_RECORDINGS_DIR` | `storage/recordings` | 终端录制目录（当前录制功能未实现；配额维护已就绪） |
| `TERMINAL_RECORD_INPUT` | `false` | 是否录制键盘输入（默认关闭） |
| `TERMINAL_RECORDINGS_QUOTA_BYTES` | `10737418240` | 录制目录磁盘配额（10GiB）；超出后按 mtime 删除最旧文件，`0`=不限制 |
| `BULK_MAX_CONCURRENCY` | `20` | **全局**并发上限：所有批量作业共享（对齐 Ansible forks 语义） |
| `BULK_MAX_RUNNING_JOBS` | `50` | 同时运行中的批量作业上限（`0`=不限制）；超限提交立即返回 429，避免作业无限堆积 |
| `BULK_TARGET_PREVIEW_LIMIT` | `500` | 单作业最大目标数；目标清单全量分页解析，超出上限整体拒绝 |
| `BULK_JOB_MAX_RUNTIME_SECONDS` | `3600` | 作业最大运行时长；超过后未开始的目标标记 `skipped(job_runtime_exceeded)`，保证作业到达终态 |
| `BULK_WATCHDOG_INTERVAL_SECONDS` | `30` | 慢任务看门狗扫描间隔 |
| `BULK_WATCHDOG_GRACE_SECONDS` | `60` | 超过运行时限后的宽限；仍存活则告警、置位停止信号、把未完成目标标记 `skipped`，并强制父作业写入 `failed` 终态（防止执行器卡死导致永久 `running`） |
| `SCHEDULER_MAX_INSTANCES` | `1` | APScheduler 单任务并发实例上限（默认不允许重叠） |
| `SCHEDULER_COALESCE` | `true` | 停机恢复后错过的触发点只补跑一次，避免瞬间补跑多次 |
| `SCHEDULER_MISFIRE_GRACE_SECONDS` | `60` | 允许的 misfire 宽限（秒）；超过则跳过并记日志 |
| `SCHEDULER_OVERLAP_QUEUE_TIMEOUT_SECONDS` | `3600` | `overlap_policy=queue` 等待前一次执行的最长时间（秒，`0`=无限等待）；超时跳过本次触发 |
| `SCHEDULER_HOST` / `SCHEDULER_PORT` | `127.0.0.1` / `8001` | 独立 scheduler 进程监听地址（仅本机健康检查，不对外暴露） |
| `SFTP_MAX_UPLOAD_BYTES` | `10485760` | 单文件上传上限；按流式累计字节校验，不信任 Content-Length |
| `SFTP_MAX_DOWNLOAD_BYTES` | `20971520` | 单文件下载上限；先 stat 预检，再按 64KB 分块累计读取，实际超限立即中止 |
| `RETENTION_JOB_DAYS` | `30` | 作业历史保留天数（`0`=不清理）；只删除已进入终态的作业 |
| `RETENTION_JOB_MAX_ROWS` | `200000` | 作业历史最大行数（`0`=不限制），按创建时间保留最新行 |
| `RETENTION_AUDIT_DAYS` | `180` | 审计日志保留天数（`0`=不清理） |
| `RETENTION_AUDIT_MAX_ROWS` | `1000000` | 审计日志最大行数（`0`=不限制） |
| `RETENTION_CLEANUP_INTERVAL_HOURS` | `24` | 维护任务执行间隔（小时）；多实例由 advisory lock 选主 |
| `SSH_CONNECT_TIMEOUT` | `15` | SSH 建连超时（秒） |
| `SSH_COMMAND_TIMEOUT` | `300` | 单条命令执行超时（秒）；超时后终止远端进程 |
| `SSH_IDLE_EVICTION` | `300` | 空闲 SSH 连接回收（秒）；有活跃操作的连接不会被回收 |
| `SSH_POOL_MAX_CONNECTIONS` | `256` | SSH 连接池上限；超出后回收最久未使用的空闲连接 |
| `SSH_EXEC_OUTPUT_LIMIT_BYTES` | `10485760` | 单条命令 stdout/stderr 各自的读取上限（10MB）；超出截断并在 stderr 注明 |
| `DB_POOL_MIN` / `DB_POOL_MAX` | `2` / `20` | asyncpg 连接池范围 |
| `DB_STATEMENT_TIMEOUT_MS` | `30000` | 每条 SQL 的 statement_timeout（毫秒，0=不限制）；防止慢查询占满连接池 |
| `HTTP_MAX_BODY_BYTES` | `104857600` | 请求体上限（流式逐块校验，chunked 也无法绕过） |
| `HTTP_BODY_READ_TIMEOUT_SECONDS` | `30` | 请求体单次读取超时，防 slowloris 长期占用连接 |
| `WS_MAX_MESSAGE_BYTES` | `1048576` | WebSocket 单条消息上限（1MB），超限丢弃 |
| `CORS_ORIGINS` | 空 | 逗号分隔的 HTTPS 域名；留空仅允许同源，禁止与 `*` 混用凭证 |
| `ENABLE_API_DOCS` | `false` | 是否开放 `/docs`、`/redoc`、`/openapi.json`；生产保持关闭 |
| `SSH_KNOWN_HOSTS` | 空 | 目标主机 known_hosts 文件；为空时使用 AsyncSSH 默认文件，未知主机将被拒绝 |
| `ALLOW_INSECURE_HOST_KEY` | `false` | 仅测试环境可设 `true` 以允许资产 `host_key=""` 跳过校验；生产禁止 |
| `HTTP_MAX_BODY_BYTES` | `104857600` | HTTP 请求体上限（100MB） |
| `LOGIN_RATE_LIMIT_PER_IP_PER_MINUTE` | `5` | 登录失败限流（进程内，IP 维度）；同一用户名 5 次失败锁定 15 分钟。不建议调高，生产应在反向代理层叠加限流 |

### MASTER_KEY 生成

```bash
# 生成 32 字节随机密钥并 Base64 编码
python3 -c "import secrets, base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

## 6. 数据库管理

### 迁移

```bash
# 升级到最新版本
uv run alembic upgrade head

# 降级一个版本（有安全 downgrade 时）
uv run alembic downgrade -1

# 查看当前版本
uv run alembic current

# 生成新迁移
uv run alembic revision --autogenerate -m "描述"
```

**迁移 0015（assets 端点唯一）**：升级前先检查是否存在重复端点，若存在需人工合并（迁移不会自动删除数据）：

```sql
SELECT lower(coalesce(nullif(hostname,''), host(ip))), port, count(*)
FROM assets WHERE deleted_at IS NULL
GROUP BY 1, 2 HAVING count(*) > 1;
```

### 备份

```bash
# PostgreSQL 全量备份
pg_dump -U sshops -h localhost sshops > backup_$(date +%Y%m%d_%H%M%S).sql

# 录制功能未实现；当前 storage/recordings/ 为空，无需备份
```

**一致性说明**：录制功能（asciicast）尚未实现，因此 V1 只需备份 PostgreSQL。未来实现录制后，需同时备份 `storage/recordings/` 与数据库元数据。

### 恢复

```bash
# 恢复数据库
psql -U sshops -h localhost sshops < backup_20261204.sql

# 恢复录制文件（当前无录制功能，可跳过）
# tar xzf recordings_20261204.tar.gz -C /path/to/storage/
```

## 7. 密钥轮换（当前不支持在线轮换）

**现状**：应用启动时只加载一个 `MASTER_KEY`；`scripts/rotate_keys.py` **不存在**；`credentials.key_version` 仅预留字段。

```bash
# ❌ 不要直接替换 MASTER_KEY 后重启：已有凭证将全部无法解密
# 当前可行方式只有：
#   1) 停机
#   2) 解密全部凭证并用新密钥重新加密（需自建迁移脚本，V1 未提供）
#   3) 或清空/重新录入全部凭证
```

单个凭证更新密码/私钥可使用 `POST /api/credentials/{id}/rotate`（用当前 MASTER_KEY 重新加密，不是轮换 MASTER_KEY）。

**因此：必须长期备份 MASTER_KEY，并与数据库备份分开安全保存。**

## 8. 升级与回滚

```bash
# 升级（备份先做）
docker compose build
docker compose run --rm migrate   # 新代码可能需要新迁移
docker compose up -d --no-build

# 回滚
docker compose down
# 恢复旧镜像/代码
docker compose run --rm migrate downgrade -1  # 如有需要
docker compose up -d --no-build
```

## 9. 日志定位

SSHops 输出 JSON 结构化日志，包含 `trace_id`、`user_id`（如适用）、资产/作业 ID。

```bash
# 按 trace_id 过滤
grep '"trace_id":"abc-123"' /var/log/sshops/app.log

# 按用户过滤
grep '"user_id":42' /var/log/sshops/app.log

# 按资产过滤
grep '"asset_id":123' /var/log/sshops/app.log

# 查看审计日志（数据库内）
psql -U sshops -c "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT 50;"
```

## 10. 健康检查

| 端点 | 说明 | 失败响应 |
|------|------|---------|
| `GET /health/live` | Liveness，**不查数据库** | 200 OK |
| `GET /health/ready` | Readiness，检查数据库连接、迁移版本、scheduler 运行状态 | 503 任一不满足 |

## 11. 故障排查

### 问题：Scheduler 不执行任务

1. 检查 `APP_ROLE` 是否为 `scheduler` 或 `all`
2. 查看 scheduler 日志是否有启动/停止记录
3. 检查 `scheduled_jobs.enabled` 是否为 `true`
4. 检查 `scheduled_jobs.next_run_at` 是否已过
5. 检查 PostgreSQL advisory lock 是否被占用：
   ```sql
   SELECT * FROM pg_locks WHERE locktype = 'advisory';
   ```

### 问题：定时任务反复失败

1. `scheduled_jobs.consecutive_failures` 记录连续失败次数；达到 `failure_threshold`（>0）时任务自动停用，
   并写 `scheduler.auto_disabled` 审计（目标资产被删除、命令为空等永久性错误同样计数）。
2. `retry_count` / `retry_backoff_base` / `retry_jitter` 已生效：单目标失败后按指数退避重试；
   认证失败、host key 不匹配、规则拦截、取消或运行时限到达时不会重试。
3. 重试仍失败时检查 `job_execution_targets.error_reason`，确认是网络、权限还是命令退出码问题。

### 问题：SSH 连接失败

1. 检查 `SSH_KNOWN_HOSTS` 是否配置、目标 host key 是否已写入该文件
2. 检查资产的 `credential_id` 是否正确
3. 检查凭证加密是否正常（MASTER_KEY 是否正确）
4. 检查目标设备网络连通性和 SSH 服务状态
5. 查看审计日志中的 `error_reason` 字段

### 问题：批量执行部分失败

1. 查看 `job_execution_targets` 表逐目标结果
2. 检查并发上限是否足够（`BULK_MAX_CONCURRENCY`）
3. 检查是否触发了 rolling 熔断
4. 检查 `error_reason` 分类定位问题

### 问题：WebSocket 频繁断开

1. 检查 Nginx/Caddy 的 `proxy_read_timeout` 是否足够（≥ 1800s）
2. 检查 uvicorn worker 数量（必须 1）
3. 检查应用日志中的 WebSocket 断开原因

### 问题：数据库连接耗尽

1. 检查 `db/pool.py` 中的池大小配置
2. 检查是否有连接泄漏（关闭应用后连接是否释放）
3. 检查 PostgreSQL `max_connections` 配置

## 12. 安全检查清单

- [ ] MASTER_KEY 已设置且不硬编码在代码中
- [ ] JWT_SECRET 足够长且随机
- [ ] SSH_KNOWN_HOSTS 在生产环境已配置
- [ ] TELNET_ALLOWED_GLOBALLY=false（除非明确需要）
- [ ] 所有资产的 `allow_telnet` 显式配置
- [ ] HTTPS/WSS 已通过反向代理启用
- [ ] 反向代理传递 `X-Forwarded-Proto`、`Cookie`/`Set-Cookie`，且 `Host` 与访问域名一致
- [ ] 审计日志定期归档/清理（保留策略已定义）
- [ ] 录制文件磁盘空间监控已配置
- [ ] Docker 镜像非 root 运行
- [ ] `.env` 文件已加入 `.gitignore` 且未提交
- [ ] 定期运行 `pip-audit` 检查依赖漏洞

## 13. 稳定性加固（2026-12-06 第二轮）与已知边界

### 已生效的保护

| 场景 | 行为 |
|------|------|
| 跨进程取消 | 取消接口先写 DB `cancelled`，执行器每 2s 轮询 DB；`scheduler` 角色执行的作业也能被 `web` 取消，终态不会被覆盖为 `success` |
| 目标结果重复上报 | `update_job_target_result` 仅在目标仍为 `pending/running` 时写入并计数，重复回调不会让计数超过 `total_targets` |
| 作业创建原子性 | `job_executions` 与 `job_execution_targets` 在同一事务写入；不再产生 `total_targets=0` 的 pending 孤儿 |
| 启动对账 | 遗留 `pending/running` 作业标记 `interrupted`，未完成目标置 `skipped(server_restarted)`，并从目标行重算四类计数 |
| 优雅停机 | 先停 scheduler，再置位运行中作业的停止信号；最多等待 25s，超时取消任务但用 shield 写入 `interrupted` 终态 |
| 连接失败重试 | 仅连接类错误重试（默认可配置指数退避 + jitter）；认证/host key/规则/取消/时限不重试 |
| SSH 半开连接 | 执行异常或超时淘汰池条目；目标锁在握手失败后回收，避免锁表无界增长 |
| 命令输出 | SSH stdout/stderr 各限 10MB；Telnet 输出同样有上限；读取流与进程等待都受命令时限约束 |
| 目标选择器 | 批量执行、预览、定时任务必须显式指定 `asset_ids/group_ids/tags/ci_type`，空选择器直接拒绝，避免误对全量资产执行 |
| 配置校验 | 池大小、并发、超时、输出上限等非法值在启动时立即失败，不会运行期才暴露 |
| DB 连接 | 空闲连接 5 分钟主动轮换，降低数据库重启后复用半开连接的概率 |
| MASTER_KEY 自检 | 启动时解密一条活跃凭证；失败不阻断启动，但 `/health/ready` 返回 503 `degraded`，避免"能登录但所有连接必然失败"的静默故障 |
| 不可达统计 | 连接/超时类失败标记 `error_class=unreachable` 并计入 `unreachable_count`（`failed_count` 的子集），与认证/规则/执行失败区分 |
| 尝试次数 | 每个目标记录实际 `attempts`（1=未重试），便于判断失败是首次即失败还是重试耗尽 |
| 提交幂等 | 批量命令/脚本支持 `Idempotency-Key`，同用户同键重复提交返回既有作业，不重复执行 |

### 批量提交幂等（Idempotency-Key）

`POST /api/bulk/commands` 与 `POST /api/bulk/scripts` 支持可选请求头：

```bash
curl -X POST https://sshops.example.com/api/bulk/commands \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: deploy-20261206-001" \
  -d '{"command":"uptime","targets":{"asset_ids":[1,2]}}'
```

- 同一用户 + 同一键的重复请求返回**同一个 job id**（HTTP 200），不会重复下发命令；
- 键长度上限 255 字符，超长返回 400；
- 不传该头则保持原有行为（每次提交创建新作业）；
- 该头只影响创建阶段，不改变作业执行/取消语义。

### MASTER_KEY 自检与就绪降级

启动时服务会用当前 `MASTER_KEY` 尝试解密一条活跃凭证：

- 成功：`/health/ready` 正常返回 200；
- 失败（密钥更换或数据损坏）：进程**继续运行**，但 `/health/ready` 返回
  `503 {"status":"degraded","reason":"master_key_decryption_failed"}`，日志记录 ERROR（不含明文/密文）。
  此时应恢复正确的 `MASTER_KEY` 并重启，或重新录入受影响凭证。

## 14. 运维指标、历史保留与故障演练

### 14.1 只读指标端点

`GET /api/ops/metrics`（需要 `user_manage` 权限，即管理员）返回：

| 字段 | 含义 |
|------|------|
| `bulk.running_jobs` / `running_job_ids` | 当前进程真正在执行中的作业数与 ID |
| `bulk.admission_slots_used` / `max_running_jobs` | 准入槽位占用与上限（`BULK_MAX_RUNNING_JOBS`） |
| `bulk.background_tasks` | 已登记但尚未结束的批量后台任务数 |
| `bulk.watchdog_alerts_total` | 看门狗累计强制收尾作业数 |
| `jobs.by_status` | 数据库中各状态作业计数 |
| `jobs.unreachable_targets_last_24h` | 最近 24h 网络类不可达目标数（`error_class=unreachable`） |
| `db_pool` | asyncpg 池 size / idle / min / max |
| `ssh_pool` | SSH 连接池 entries / active / target_locks |
| `scheduler` | 调度器是否运行、已注册任务数、重叠/misfire 配置 |
| `terminal.active_sessions` | 当前进程活跃终端会话数 |
| `recordings` | 录制目录文件数、体积与配额 |
| `retention` | 当前生效的历史保留策略 |

指标端点不返回凭证、命令正文或用户隐私字段。

### 14.2 历史保留与录制配额（后台维护）

启动后按 `RETENTION_CLEANUP_INTERVAL_HOURS`（默认 24h）执行一次维护：

1. 删除超过 `RETENTION_JOB_DAYS` 的**终态**作业（`job_execution_targets` 级联删除），
   再按 `RETENTION_JOB_MAX_ROWS` 保留最新作业；
2. 删除超过 `RETENTION_AUDIT_DAYS` 的审计日志，再按 `RETENTION_AUDIT_MAX_ROWS` 保留最新日志；
3. 把 `TERMINAL_RECORDINGS_DIR` 清理到 `TERMINAL_RECORDINGS_QUOTA_BYTES` 的 90% 以内
   （按 mtime 删除最旧文件）。

多实例部署时维护任务通过 PostgreSQL advisory lock 选主，只有一个进程真正执行；
所有删除都是参数化 SQL 且分批进行，不会一次锁住大表。清理只作用于终态数据，
不会删除 `pending/running` 作业。

手动执行一次（或接入外部调度）：

```bash
# 直接运行内置维护入口（自动获取 advisory lock）：
uv run python - <<'PY'
import asyncio
from app.db.pool import create_pool, close_pool
from app.services.retention_service import run_maintenance_locked

async def main() -> None:
    await create_pool()
    try:
        print(await run_maintenance_locked())
    finally:
        await close_pool()

asyncio.run(main())
PY
```

### 14.3 生产级长稳与故障演练（常驻脚本）

```bash
# 单元测试 + 覆盖率（低于 40% 直接失败；路由/连接器主要靠 E2E 覆盖）
make test-cov

# 文档命令/配置一致性校验（scripts/verify_docs_consistency.py，CI 与回归脚本均可调用）
make verify-docs

# 持续并发负载（scripts/run_soak.py）：SOAK_ASSET_IDS 必填，建议使用可控测试主机
export SSHOPS_BASE_URL="http://127.0.0.1:8000"
export SSHOPS_USERNAME="admin"
export SSHOPS_PASSWORD="********"
export SOAK_ASSET_IDS="198"
export SOAK_DURATION_SECONDS="60"
export SOAK_CONCURRENCY="4"
make soak

# 故障演练（真实环境执行，会创建/取消作业或断开数据库连接）
make drill SCENARIO=cancel          # 并发提交长命令后立即取消
make drill SCENARIO=unreachable     # 不可达目标分类与计数
make drill SCENARIO=db-restart      # 强制断开应用 DB 连接并验证自愈
make drill SCENARIO=overlap         # 定时任务 overlap 拦截（需长命令任务）
```

`production_drill.py` 在缺少环境变量时返回退出码 2（BLOCKED），脚本不会伪造通过结果；
soak 脚本会校验"作业到达终态"和"四类计数之和等于 total_targets"，任一不满足即退出 1。

### 已知边界（未实现/需运维约束）

1. **多实例 `APP_ROLE=all` 不可并行**：启动对账无法区分"另一个 `all` 实例正在执行"的作业；
   生产请使用 `web` + 单副本 `scheduler` 拆分部署，或保证同一角色只有一个实例。`workers` 必须为 1。
2. **取消不是强制中断**：已开始的单条 SSH 命令无法从服务端强杀，最长持续到 `SSH_COMMAND_TIMEOUT`；
   取消后作业会先显示 `cancelled`，计数与 `finished_at` 在该命令结束后才落库。
3. **批量提交幂等键为可选能力**：只有在客户端显式传入 `Idempotency-Key` 时才去重；
   未传键的重复 POST 仍会创建多个作业，重试前请先查询作业列表或改用幂等键。
4. **DB 连接池无 acquire 超时**：连接池耗尽时请求会等待；高并发部署需评估 `DB_POOL_MAX` 与 PostgreSQL `max_connections`。
5. **终端断线重连/输出回放未实现**：`TERMINAL_DETACHED_TTL` 仅为预留字段。
6. **指标端点为进程内视角**：`/api/ops/metrics` 反映的是当前进程的连接池/作业注册表；
   多实例部署时需分别采集各实例（或由聚合层汇总），不会自动跨进程求和。
7. **批量准入与看门狗为进程内状态**：`BULK_MAX_RUNNING_JOBS` 按进程计数，多 web 实例时
   实际总并发上限约等于"实例数 × 配置值"，需按单实例容量设置；看门狗只监控本进程启动的作业，
   跨进程作业依赖数据库状态与启动对账收敛。
