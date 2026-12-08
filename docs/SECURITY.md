# SSHops 安全设计文档

## 1. 威胁模型

### 1.1 威胁清单

| 威胁 | 严重度 | 描述 |
|------|--------|------|
| 凭证泄露 | 严重 | 攻击者获取 SSH 密码/私钥，连接目标设备 |
| RBAC 绕过 | 严重 | 无权限用户越权访问资产、终端、批量执行 |
| SQL 注入 | 严重 | 攻击者通过恶意输入执行任意 SQL |
| 命令注入 | 严重 | 批量执行/SSH 命令中混入恶意 shell 命令 |
| 未授权 WebSocket | 高 | 无认证/权限不足的客户端建立终端会话 |
| JWT 泄露 | 高 | Token 出现在 URL、日志、异常、录制文件中 |
| Telnet 明文窃听 | 中 | Telnet 会话被中间人窃听 |
| SSFR 服务器端请求伪造 | 中 | Webhook URL 被利用访问内部网络 |
| 录制文件越权 | 中 | 未经授权读取/下载终端录制文件 |
| 并发重复执行 | 中 | 定时任务被多实例重复执行 |
| 暴力破解 | 中 | 登录接口被暴力破解 |
| 路径穿越 | 中 | SFTP 下载/上传路径绕过限制 |
| ReDoS | 低 | 命令规则正则表达式导致 DoS |
| Host Key 篡改 | 中 | SSH host key 校验被绕过 |

### 1.2 信任边界

```mermaid
graph LR
    Browser[浏览器<br/>不可信] -->|HTTPS/WSS| Nginx[Nginx 反向代理<br/>TLS 终止]
    Nginx -->|内网 HTTP| App[SSHops 应用<br/>半可信]
    App -->|SQL| PG[PostgreSQL<br/>可信]
    App -->|SSH/Telnet| Target[目标设备<br/>不可信/半可信]
    App -->|HTTPS| Webhook[外部 Webhook<br/>不可信]
```

- **浏览器**：不可信，所有输入必须校验；
- **Nginx**：可信，TLS 终止和反向代理；
- **SSHops 应用**：半可信，运行在可信环境但处理不可信输入；
- **PostgreSQL**：可信核心；
- **目标设备**：不可信，SSH 协议层必须校验 host key。

## 2. 认证与授权

### 2.1 JWT 设计

**Access Token**：
- 算法：HS256（PyJWT）
- 有效期：15 分钟
- Payload：`{sub: user_id, role: role_name, jti: uuid, exp, iat}`
- 传输：
  - **API 客户端**：`Authorization: Bearer <token>`，**禁止 URL query/path**；
  - **浏览器 SPA**：`X-Auth-Mode: cookie` 登录后由服务端写入 HttpOnly Cookie `sshops_at`（Path=/），响应体不再返回令牌。
- 存储：浏览器端**不再把 JWT 写入 `localStorage`/`sessionStorage`**；JS 只能读取非 HttpOnly 的 CSRF Cookie `sshops_csrf`。
- CSRF：Cookie 模式下所有非安全方法必须携带 `X-CSRF-Token`，与服务端 Cookie 双重提交比对；同时校验 Origin，Cookie 使用 `SameSite=Lax`。
- 兼容性：Bearer 流程完全保留，现有 API 客户端与 E2E 不受影响。
- 非认证 Cookie：主题偏好 `sshops_theme`（非 HttpOnly、非敏感、`SameSite=Lax`、Path=/），仅用于服务端首屏渲染 `data-theme`；服务端严格校验为 `light`/`dark`，非法值回退深色。该 Cookie 不得存放任何用户、会话或权限数据。

**Refresh Token**：
- 随机生成（`secrets.token_urlsafe(64)`），**不使用 JWT**
- 有效期：7 天
- 持久化：`refresh_tokens` 表，包含 `user_id`、`token_hash`（SHA256）、`expires_at`、`revoked_at`、`device_info`
- 轮换：每次使用后签发新 Refresh Token，旧的立即失效
- 重放检测：如果检测到已撤销 token 的再次使用，撤销该用户的所有 Refresh Token
- 浏览器存储：HttpOnly Cookie `sshops_rt`，Path=`/api/auth`，仅登录/刷新/登出路径可见
- 跨标签页刷新：前端使用 Web Locks 串行化刷新，降低两个标签页并发轮换触发重放检测的概率

**Token 泄露防护**：
- 不在 URL 中传递（包括 WebSocket）
- 不在日志中打印 token 完整值
- 不在错误堆栈/异常消息中出现
- 录制文件不包含 token

### 2.2 WebSocket 认证流程

认证必须在 `accept` 之前完成；令牌不进入 URL。

```
客户端                                     服务端
  │                                          │
  │── WS 握手（Origin + 子协议）───────────>│ 1. 校验 Origin
  │   - Bearer: ["bearer", "<JWT>"]          │ 2. 读取子协议 JWT
  │   - Cookie: ["cookie"] + HttpOnly Cookie │    或同源 Cookie 中的 access token
  │                                          │ 3. 解码 JWT、查用户/token_version/jti
  │<── 101 Switching Protocols（子协议）────│ 4. 选择客户端提供的子协议后 accept
  │                                          │
  │── {type:"input"/"resize"/"ping"} ───────>│ 5. 每次会话建立前校验资产权限
  │<── 二进制输出 / {type:"error"} ──────────│
```

**安全要求**：
- 首帧必须是 `auth` 消息，否则立即关闭连接
- 校验 Origin（CORS 白名单）
- 消息大小限制（单消息 ≤ 1MB）
- 校验用户对 asset_id 的 `terminal` 权限
- 会话绑定到特定 user_id + asset_id

### 2.3 RBAC 模型

**三维权限**：

```mermaid
erDiagram
    ROLE ||--o{ ROLE_PERMISSION : has
    ROLE_PERMISSION }o--|| OPERATION_TYPE : allows
    ROLE_PERMISSION }o--|| ASSET_GROUP : scoped_to
    USER ||--o{ USER_ROLE : assigned
    USER_ROLE }o--|| ROLE : grants
```

**服务端强制校验**：
- 每个 HTTP 路由通过 FastAPI dependency 注入权限检查
- WebSocket `open` 消息处理前校验
- 批量任务创建前校验目标权限
- 定时任务运行时**重新解析目标**并校验权限（防止权限变更后旧任务越权）
- SFTP 操作前校验
- 审计日志读取时校验 `audit_view` 权限

**权限边界**：
- 普通用户不可删除最后一个管理员
- 普通用户不可自行提升角色或扩大资产组授权
- 普通用户不可查看其他用户的凭证明文
- 脚本的创建/修改/删除/发版要求独立 `script_manage` 权限（`bulk_script` 仅用于执行）；非超级管理员只能管理自己创建的脚本；脚本版本正文仅 `script_manage` 可读
- 资产组结构管理（创建/删除）要求独立 `group_manage` 权限（仅 `super_admin`）；`asset_manage` 仅管理资产本身；资产组嵌套深度上限 3 层
- 管理员重置密码会自增 `users.token_version`，改密前签发的 access token 立即失效
- 读操作按权限项控制：资产/资产组/脚本/命令规则/定时任务/作业分别要求 `asset_view`、`group_view`、`script_view`、`rule_view`、`schedule_view`、`job_view`，无角色用户默认拒绝
- 定时任务与批量作业默认仅创建者可见；`audit_view` 角色可跨用户读取；命令正文展示前按规则化脱敏（敏感长/短选项、键值、JSON、高熵与全大写裸 token），脱敏仅用于展示，不改写脚本存储
- 登录失败按 IP（默认 5/分钟）与用户名（5 次锁定 15 分钟）双维度限流；成功登录清除用户名计数；不信任 `X-Forwarded-For`
- 密码至少 8 位且包含大小写/数字/符号中的 3 类，拒绝常见弱口令与包含用户名的密码
- 登出写入 jti 撤销表，HTTP 与 WebSocket 均立即失效；改密/禁用用户通过 `token_version` 使旧 token 失效
- 资产与凭证删除仅创建者或 `super_admin` 可执行；资产域管理员可修改跨主体资产（职责所需）
- 资产地址拒绝回环、链路本地、未指定、多播、保留、CGNAT/元数据地址与 URL scheme、八/十/十六进制变形；允许 RFC1918 私网
- WebSocket 终端在 101 握手前完成认证：token 经 `Sec-WebSocket-Protocol: bearer, <token>` 传递，无/非法/已撤销 token 直接返回 401；认证通过后才校验资产权限，认证错误不会被 SSH 连接错误掩盖
- 资产组级数据授权：授权行 `asset_group_id = NULL` 表示全局；指定组表示该组及其全部子孙组；未分组资产仅全局授权可见；资产、资产组、批量/定时任务、终端/SFTP 共用同一 scope 判定

## 3. 凭证加密

### 3.1 加密方案

**算法**：AES-256-GCM（cryptography 库）

**密钥**：
- 长度：32 字节（MASTER_KEY，Base64 编码存储在环境变量）
- 启动时严格校验：解码后必须恰好 32 字节，否则拒绝启动
- 版本化：`key_version` 字段支持未来轮换

**加密流程**：
```
1. 生成随机 12 字节 nonce (secrets.token_bytes(12))
2. AES-GCM-Encrypt(key, nonce, plaintext, associated_data)
3. 存储：密文 + nonce + key_version + 元数据
```

**解密约束**：
- 仅在 Connector 层需要建立 SSH 连接时解密
- 解密后凭证只在内存中存在，使用完立即释放引用
- 绝不通过 API 返回明文
- 绝不写入日志、审计、错误消息

**存储格式**：
```sql
CREATE TABLE credentials (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('ssh_password', 'ssh_private_key')),
    encrypted_data BYTEA NOT NULL,      -- AES-GCM 密文 + nonce 前缀
    nonce BYTEA NOT NULL,              -- 12 字节
    key_version INT NOT NULL DEFAULT 1,
    extra JSONB,                       -- 算法类型、用户名等非敏感元数据
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ
);
```

### 3.2 密钥轮换（未实现）

当前实现只从环境变量加载**单个** `MASTER_KEY`：

- `credentials.key_version` 字段已预留，但应用不支持同时加载新旧两把密钥；
- 没有批量重加密脚本（`scripts/rotate_keys.py` **不存在**）；
- `POST /api/credentials/{id}/rotate` 是“更新凭证内容”（用当前 `MASTER_KEY` 重新加密新密码/私钥，需 `credential_manage` 权限并写审计），**不是**轮换 `MASTER_KEY`。

因此 V1 不具备在线轮换 `MASTER_KEY` 的能力；轮换必须停机并由外部脚本全量重加密，或重新录入全部凭证。

**密钥丢失后果**：
- 无法解密任何现有凭证
- 所有 SSH 连接都会认证失败
- 必须重新录入所有凭证
- **强烈建议定期备份密钥 + 数据库**

## 4. SSH 安全

### 4.1 Host Key 校验

**默认策略**：校验开启，使用 known_hosts 文件

**实现方式**：
- 生产通过环境变量 `SSH_KNOWN_HOSTS` 指向 known_hosts 文件；文件存在时用于校验。
- 未配置时 `known_hosts=None` 且 `host_key_check=True`，AsyncSSH 会拒绝未知主机（转换为 `HostKeyMismatchError`），**不会自动接受**。
- CMDB `assets` 表当前**没有** `host_key` 列，资产连接路径也不传指纹，因此生产必须配置 `SSH_KNOWN_HOSTS`。
- `ConnectionParams.host_key=""` 的“跳过校验”分支仅供测试代码直接调用；业务路径不可达。

**测试与生产隔离**：
- 测试可以使用临时 known_hosts 或内存指纹
- 测试 `host_key=""` 的跳过分支绝不出现在生产配置或资产数据中

### 4.2 SSH 错误分类

| 错误类型 | 可降级 Telnet? | 原因 |
|---------|---------------|------|
| host_key_failed | ❌ 不可 | 安全失败，不能绕过 |
| auth_failed | ❌ 不可 | 安全失败，不能绕过 |
| protocol_error | ✅ 可 | 设备不支持 SSH 协议 |
| connect_failed (网络) | ⚠️ 谨慎 | 排除 DNS/防火墙问题后考虑 |

### 4.3 Telnet 安全声明

Telnet 为明文协议，凭证和会话内容可被中间人窃听。

**防护措施**：
- Telnet **默认关闭**，`allow_telnet=false` 是资产默认值
- 全局 Telnet 能力默认关闭，需管理员主动配置
- 协议降级必须同时满足：`protocol_pref=auto` 且 `allow_telnet=true`
- UI 持续显示不安全通道标识
- 审计记录：`insecure_channel=true`、`protocol_downgraded=true`、原始失败原因、最终协议
- 安全失败（host key、auth）**绝不**触发降级

## 5. 命令规则

### 5.1 批量命令与脚本（服务端强制）

| 动作 | 行为 |
|------|------|
| block | 拒绝执行，记录 `blocked_by_rule`，目标标记 blocked |
| confirm | 批量执行中按**拦截**处理（`rule_confirm_not_confirmed`）；当前**没有**确认令牌机制，也不支持带外放行 |
| warn | 允许执行，前端展示风险提示，记录 warn 日志 |

### 5.2 交互式终端（能力边界声明）

**限制原因**：
- PTY 字节流是原始终端数据，可能包含光标移动、历史命令、粘贴、多行输入、控制字符
- Shell 别名/函数/脚本导致实际执行的命令与用户输入不同
- 服务端无法可靠还原完整 shell 语义

**诚实声明**：
> 交互式终端的命令规则检测仅作为**尽力而为的风险提示机制**，不构成绝对安全边界。真正的强制限制应依赖目标主机账号权限、受限 shell、sudo 策略和网络边界。

### 5.3 ReDoS 防护

- 所有规则正则表达式在创建/更新时执行性能测试
- 设置单规则匹配超时（例如 100ms）
- 禁止使用可能导致灾难性回溯的模式（如 `(a+)+b`）

### 5.4 命令日志脱敏

- 命令中出现的密码、token、私钥材料自动脱敏（替换为 `***`）
- 提供可配置的脱敏模式列表

## 6. 审计日志

### 6.1 必须审计的事件

| 类别 | 事件 |
|------|------|
| 认证 | 登录成功、登录失败、登出、Refresh Token 刷新/撤销 |
| 用户管理 | 用户创建/修改/删除、角色变更 |
| 资产 | 资产 CRUD、CSV 导入/确认、版本变更 |
| 凭证 | 创建/修改/删除（**绝不记录明文**） |
| 终端 | 建立/断开/重连/强制结束、Telnet 降级 |
| SFTP | 上传/下载 |
| 批量 | 任务创建/停止、逐目标执行结果 |
| 定时 | 创建/修改/启停、触发 |
| 命令规则 | 创建/修改/删除、规则变更 |

**未实现事件**：CSV 导入/确认、录制文件访问/下载（对应功能未实现）。终端事件的审计仅覆盖会话建立/关闭，不含重连/强制结束（未实现）。

### 6.2 审计字段

```sql
CREATE TABLE audit_logs (
    id BIGSERIAL PRIMARY KEY,
    trace_id UUID NOT NULL,
    user_id BIGINT,              -- 匿名事件可为空
    action TEXT NOT NULL,        -- 如 "asset.create"、"terminal.force_close"
    object_type TEXT NOT NULL,   -- 如 "asset"、"credential"
    object_id TEXT,
    result TEXT NOT NULL CHECK (result IN ('success', 'failed', 'blocked')),
    source_ip INET,
    risk_flags TEXT[],           -- 如 ARRAY['insecure_channel', 'protocol_downgraded']
    detail JSONB,                -- 变更摘要，敏感字段脱敏
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

### 6.3 审计数据完整性

- append-only，**禁止 UPDATE 和 DELETE**（应用层强制执行）
- 普通用户不可查看（需要 `audit_view` 权限）
- 管理员归档/清理必须记录清理行为本身的审计日志

## 7. 网络安全

### 7.1 传输加密

- 生产必须通过 TLS 反向代理（Nginx/Caddy）提供 HTTPS/WSS
- 应用本身可监听 HTTP 8000（内网），不暴露到公网
- 反向代理配置要求：
  ```nginx
  server {
      listen 443 ssl http2;
      ssl_certificate     /path/to/fullchain.pem;
      ssl_certificate_key /path/to/privkey.pem;
      ssl_protocols       TLSv1.2 TLSv1.3;
  
      location / {
          proxy_pass http://127.0.0.1:8000;
          proxy_read_timeout 3600s;
          proxy_send_timeout 3600s;
      }
  
      location /ws/terminal {
          proxy_pass http://127.0.0.1:8000;
          proxy_http_version 1.1;
          proxy_set_header Upgrade $http_upgrade;
          proxy_set_header Connection "upgrade";
          proxy_read_timeout 1800s;
      }
  }
  ```

### 7.2 安全响应头

`middleware.py` 中实际设置：

```text
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
X-XSS-Protection: 0
Referrer-Policy: no-referrer
Cross-Origin-Opener-Policy: same-origin
Cross-Origin-Resource-Policy: same-origin
Content-Security-Policy: default-src 'self'; connect-src 'self';
                         style-src 'self'; style-src-elem 'self';
                         style-src-attr 'unsafe-inline'; script-src 'self';
                         frame-ancestors 'none'; base-uri 'self'; form-action 'self';
                         object-src 'none'; img-src 'self' data: blob:;
Permissions-Policy: geolocation=(), microphone=(), camera=()
Cache-Control: no-store   (/health/*、/api/*、/、/ui)
Cache-Control: no-cache   (/static/*，强制 revalidate)
```

- `script-src` 不允许 `unsafe-inline`；`style-src` 拆分为 `style-src-elem 'self'`（仅允许同源 `<link>`/`<style>`，禁止注入 `<style>` 块）与 `style-src-attr 'unsafe-inline'`（前端模板使用内联 `style` 属性，仅此处放行）。较之前 `style-src 'self' 'unsafe-inline'` 更严格。
- `connect-src 'self'` 已覆盖同源 HTTP/WS；不再放行任意 `http:`/`https:`/`ws:` 目标。
- 禁用旧版 `X-XSS-Protection` Auditor（设为 `0`），避免其历史侧信道问题；XSS 防护由 CSP、输出转义与禁内联脚本承担。
- `Referrer-Policy: no-referrer`：前端不把令牌放入 URL，禁止 Referer 泄露路径；`COOP/CORP: same-origin` 进一步隔离跨窗口与跨源读取。
- **缓存策略**：健康检查、API 与单页入口一律 `no-store`，防止携带权限数据的响应被浏览器/中间层缓存；静态资源无内容哈希，使用 `no-cache` 强制 revalidate，避免升级后继续执行旧 JS。
- **HSTS**：仅当请求为 HTTPS（或反代传入 `X-Forwarded-Proto: https`）时返回
  `Strict-Transport-Security: max-age=31536000; includeSubDomains`；纯 HTTP 下不发送，符合规范。

### 7.3 CORS 与 Origin 校验

- **默认不启用 CORS**：`CORS_ORIGINS` 未设置时不返回任何 `Access-Control-*` 头，仅允许同源 SPA。
- 显式白名单：`CORS_ORIGINS=https://your.domain,https://ops.example.com`，允许携带凭证。
- 若显式设置为 `*`，则 `allow_credentials=False`，不会反射任意 Origin 并携带凭证。
- WebSocket Origin 校验：
  - 默认仅允许与请求 `Host` 同源；
  - 配置白名单时仅允许白名单；
  - 配置 `*` 时允许任意 Origin（仍必须首帧 JWT 认证）。
- **生产安全基线：使用显式 HTTPS 域名白名单，禁止 `*`**。

### 7.4 渗透测试整改基线（2026-12-05）

| 编号 | 问题 | 整改 |
|------|------|------|
| R1 | 登录用户名时序枚举 | 用户不存在时也执行一次 Argon2 校验，统一错误与耗时 |
| R2 | HTTP 明文传输 | 应用支持反代 TLS；HSTS 已实现（HTTPS 时输出）。生产必须启用 HTTPS |
| R3 | CORS 反射任意 Origin | 默认关闭 CORS；通配符禁止 credentials；白名单模式允许凭证 |
| R4 | refresh 500 且旧 token 已吊销 | 调整轮换顺序并在同一事务内完成；补全用户响应字段 |
| R5 | API 文档未授权暴露 | 默认关闭 `/docs`、`/redoc`、`/openapi.json`，由 `ENABLE_API_DOCS=true` 显式开启 |
| R6 | refresh token 走 URL | `logout` 与 `refresh` 均改为 POST JSON Body；URL 查询参数形式由依赖显式拦截返回 400（在鉴权前生效） |
| R7 | CSP 过宽、缺 HSTS | 收紧 CSP（`script-src 'self'`、`connect-src 'self'`），HTTPS 时输出 HSTS |
| R8 | `assets?tag=` 500 | 修正 JSONB 查询为 `tags ? $n` 参数化表达式 |
| R9 | 两个未鉴权端点 | `asset-groups` 需登录；`cron-preview` 需 `schedule_manage` |
| R12 | 终端 WebSocket 404 | 启用 `uvicorn[standard]` 的 WebSocket 协议支持，握手已验证 101 |

补充：R1 的响应耗时测量会受登录限流影响（第 6 次起直接返回 429，耗时极短）；代码已保证用户不存在时同样执行一次 Argon2 校验，且所有失败路径（不存在/已禁用/错密）都写一次审计日志，进一步压缩时序差异。

### 7.4 请求限制

| 类型 | 限制 | 状态 |
|------|------|------|
| HTTP 请求体 | 默认 **100MB**（`HTTP_MAX_BODY_BYTES`），超限返回 413 | 已实现（仅校验 Content-Length） |
| SFTP 上传 | 10MB | 已实现 |
| WebSocket 单消息 | 配置项 `WS_MAX_MESSAGE_BYTES=1MB`，但终端路由未逐帧强制校验（依赖 Uvicorn 默认 16MB 上限） | 部分实现 |
| 登录接口速率 | 每 IP 每分钟 5 次（进程内计数） | 已实现（单实例有效） |
| 单用户并发 WebSocket | 规划 10 个 | **未实现** |

### 7.5 SSRF 防护

> **实现状态**：Webhook 告警功能**尚未实现**，以下为未来实现时的约束；当前代码不发起任何用户可控的出站 HTTP 请求。
> 已实现的资产连接目标限制：目标必须来自用户有权访问的 CMDB 资产。

**Webhook URL 校验**：
- 只允许 http/https 协议
- 禁止内网地址（127.0.0.0/8、10.0.0.0/8、172.16.0.0/12、192.168.0.0/16、169.254.0.0/16）
- 禁止 IPv6 回环和链路本地地址
- 禁止非标准端口
- 响应大小限制（≤ 10KB）
- 超时限制（≤ 10 秒）
- DNS 解析后再次校验 IP（防止 DNS rebinding）

**资产连接目标校验**：
- 远程连接目标必须来自用户有权访问的 CMDB 资产
- 资产 hostname/IP 格式校验（防止注入）
- 不允许任意主机地址

## 8. SFTP 安全

- 远程路径使用 `posixpath.normpath` 规范化并要求绝对路径，拒绝 NUL 字符（`normalize_remote_path`）
- 禁止拼接成本地服务器路径
- 上传大小限制 10MB、下载限制 20MB（在读取/发送前校验）
- 上传内容在内存中校验，不写本地临时文件
- 权限双重校验：资产权限 + 会话归属
- 传输超时由 AsyncSSH/SFTP 会话与连接超时约束（未单独设置 SFTP 操作级超时）

## 9. 录制文件安全（功能未实现）

> **实现状态**：asciicast 录制/回放**尚未实现**，`storage/recordings/` 目录为空。以下为未来实现时必须满足的约束。

- 存储路径：`storage/recordings/{session_id}.cast`
- 文件权限：0600，目录权限 0700
- 访问必须经过身份 + RBAC 校验
- **不通过静态目录直接暴露**（必须走后端 API）
- 可配置保留期限，到期清理
- 磁盘空间保护（超过阈值拒绝新录制）
- 默认**不录制原始键盘输入**，只录制终端输出和元数据

## 10. 日志脱敏

- 凭证密文、nonce、密钥版本等加密元数据**绝不**出现在日志中
- JWT token、Refresh token、密码、私钥材料自动脱敏
- 错误堆栈在生产环境**不**回显给客户端，仅记录内部日志
- 日志中记录 trace_id 供排查，但不泄露敏感信息

## 11. 供应链安全

- 所有依赖通过 `uv.lock` 锁定精确版本和哈希
- `pip-audit` 定期检查已知漏洞
- xterm.js 文件本地 vendor，记录版本、来源和许可证
- 不引入远程 Agent 或 SaaS 依赖
- Docker 镜像使用精简基础镜像，不含测试工具和开发缓存

## 12. 已知安全限制

| 限制 | 风险等级 | 缓解 |
|------|---------|------|
| 交互式终端命令规则不可靠 | 低 | 文档诚实声明；真正强制依赖目标主机权限 |
| 进程内 WebSocket 会话 | 低 | 单 worker 模式；进程守护 |
| 密码策略较宽松 | 低 | 可配置最小长度和复杂度 |
| Webhook 无法完全防止内网探测 | 中 | DNS 重绑定防护 + 端口限制 |

---

**结论**：SSHops 采用多层次安全设计，核心安全边界（凭证加密、RBAC 服务端强制、SSH host key 校验、Telnet 降级控制、审计 append-only）有明确保障。交互式终端命令规则不做过度承诺，诚实声明能力边界。
