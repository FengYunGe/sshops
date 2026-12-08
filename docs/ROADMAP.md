# SSHops 路线图

> 本文档列出本次 V1 交付范围之外的后续建议。**不得**将以下内容混入本次交付。

## V1 已实现

- 用户认证与 RBAC（Refresh 轮换/重放检测）
- CMDB 资产管理（CRUD、组、标签、关系、版本）
- SSH 终端（多标签、首帧认证、窗口 resize）
- SFTP 文件操作（浏览/上传/下载/目录/重命名/删除）
- Telnet + 显式允许下的协议降级
- 命令风险规则（block/confirm/warn）
- 批量执行（parallel/serial/rolling + 熔断）
- 脚本库
- 定时任务（进程内 APScheduler + 重叠策略 + 失败计数）
- 审计日志
- Dockerfile / compose.yaml（是否可用取决于部署环境）

## V1 未实现（不属于本次交付）

- CSV 导入预览与确认
- 终端环形缓冲、断线重连、asciicast 录制/回放
- 批量结果 JSON/CSV 导出
- PostgreSQL Dispatcher、advisory lock 跨进程互斥
- 定时任务重试/指数退避、Webhook 告警
- 在线 MASTER_KEY 轮换工具

## 未来版本建议

### V1.1 候选
- [ ] 密码策略配置（最小长度、复杂度、过期）
- [ ] confirm 规则的带外确认机制（当前批量执行中 confirm 一律拦截，无令牌）
- [ ] 资产拓扑自动发现（SNMP/SSH 探测）
- [ ] 录制文件上传到对象存储（S3/MinIO）
- [ ] 导出审计日志到外部 SIEM

### V2.0 候选（较大改动，需 ADR）
- [ ] **高可用架构**：共享 Redis 会话存储、多 Scheduler 选主、PostgreSQL 主从
- [ ] **远程 Agent**：可选安装 Agent 到目标，支持文件推送更强、批量执行加速、更准确的命令拦截
- [ ] **前端现代化**：考虑 Vue 3 + Vite（需重新 ADR）
- [ ] **批量任务流式输出**：WebSocket 实时推送逐目标 stdout/stderr
- [ ] **审批工作流**：高风险批量命令需二次审批
- [ ] **监控集成**：Prometheus metrics + Grafana dashboard

### V3.0 候选
- [ ] 多租户 SaaS 模式
- [ ] 插件市场（第三方连接器、规则引擎、执行器）
- [ ] AI 辅助：智能命令建议、风险预测、自动化处置建议
- [ ] 跨数据中心多活部署

## 技术演进可能性

| 当前 | 可能演进 | 需解决 |
|------|---------|--------|
| asyncpg 直接 SQL | 引入 Alembic 外的 Query Builder | 不变成 ORM，保持 SQL 显式 |
| APScheduler 进程内 | 独立调度服务 + RPC | 额外服务/进程角色 |
| 原生前端 | 微前端架构 | 大量重构 |
| 单实例终端会话 | Redis Pub/Sub + 会话迁移 | 引入 Redis 运行时依赖 |
