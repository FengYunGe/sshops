# ADR-001：选择 FastAPI 而非 Django

## 状态
已采纳（2026-12-04）

## 背景
SSHops 需要一个现代化、高性能的 Web 后端，支持 WebSocket、异步 I/O 和自动 OpenAPI 文档生成。团队需要在 FastAPI 和 Django 之间做出选择。

## 决策
选择 **FastAPI + Uvicorn** 作为 Web 框架。

## 理由

### FastAPI 优势
1. **原生异步**：基于 ASGI，天然支持 async/await，非常适合 WebSocket 终端会话、异步 SSH 连接池和定时任务调度。
2. **Pydantic 集成**：内置 Pydantic v2 校验，自动生成 OpenAPI/Swagger 文档，减少重复代码。
3. **WebSocket 一等公民**：原生支持 WebSocket，终端会话实现简洁。
4. **轻量**：框架本身极简，不强制 ORM/模板引擎等组件，与项目"无 ORM"约束一致。
5. **类型安全**：完善的类型注解支持，配合 mypy strict 可以在编译期捕获大量错误。

### 放弃 Django 的原因
1. **同步优先**：Django 仍是同步优先（虽然支持 ASGI），异步生态不如 FastAPI 自然。
2. **强制组件**：自带 ORM、模板引擎、Admin 等，项目明确禁止 ORM 和前端框架，Django 的这些特性反而成为干扰。
3. **WebSocket 支持较弱**：需要 Django Channels 额外依赖。
4. **启动性能**：FastAPI 的启动时间和内存占用优于 Django。

## 后果
- 使用 FastAPI 必须严格遵守分层架构：Router 只做协议适配，Service 做业务逻辑，Repository 做 SQL。
- WebSocket 终端使用 FastAPI 原生 WebSocket handler。
- 项目生命周期通过 FastAPI lifespan 管理（应用启动/关闭时初始化/清理数据库池、调度器、SSH 连接池）。
- OpenAPI 文档自动从路由和 Pydantic schema 生成。

## 不考虑的替代方案
- Flask：无原生 async 支持，需要额外依赖。
- Starlette：太底层，缺少 Pydantic 校验和依赖注入。
- Tornado：API 设计过时，社区活跃度下降。
