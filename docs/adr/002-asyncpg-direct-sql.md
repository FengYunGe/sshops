# ADR-002：使用 asyncpg 直接 SQL 而非 ORM

## 状态
已采纳（2026-12-04）

## 背景
SSHops 使用 PostgreSQL 16 作为主数据库，需要决定数据访问层方案。候选：asyncpg 直接参数化 SQL，或 SQLAlchemy ORM/Core，或其他 ORM。

## 决策
使用 **asyncpg + 手写参数化 SQL**，禁止在业务代码中使用任何 ORM。

## 理由

### asyncpg + 直接 SQL 优势
1. **性能最优**：asyncpg 是最快的 Python PostgreSQL 驱动之一，支持二进制协议、连接池和 prepared statement。
2. **完全控制 SQL**：直接写 SQL 意味着开发者完全理解查询计划，可以精确优化索引、事务隔离级别和锁粒度。
3. **无抽象泄露**：ORM 的 "N+1 查询"、"隐式 JOIN"、"会话生命周期" 等问题在运维类系统中可能导致严重性能问题。直接 SQL 避免这些陷阱。
4. **与项目约束一致**：主控提示词明确禁止 ORM，要求 SQL 集中在 Repository 层，参数化查询防止注入。
5. **事务边界清晰**：直接使用 PostgreSQL 的 BEGIN/COMMIT/ROLLBACK 和 FOR UPDATE SKIP LOCKED 等高级特性，不被 ORM 抽象层屏蔽。

### 放弃 ORM 的原因
1. **抽象成本**：ORM 为通用性牺牲了 PostgreSQL 特有功能（advisory lock、部分索引、CTE、JSONB 高级操作）。
2. **调试困难**：生产问题排查时 ORM 生成的 SQL 可能与预期不符，增加故障定位时间。
3. **学习成本**：团队需要同时掌握 ORM 语义和原生 SQL，反而增加复杂度。

## 后果
- 所有业务 SQL 集中在 `repositories/` 目录。
- 使用 `$1, $2...` 占位符的参数化查询，永远不拼接用户输入。
- Repository 方法返回 Pydantic schema 或 dataclass，不泄露数据库游标/行对象。
- Alembic 独立管理迁移（使用 SQLAlchemy 作为迁移工具链的底层依赖，但业务代码不使用）。
- 必须建立完整的索引策略，并使用 EXPLAIN ANALYZE 验证关键查询。

## 不考虑的替代方案
- SQLAlchemy ORM：禁止使用。
- Tortoise ORM/Databases + SQLAlchemy Core：仍引入了不必要的抽象层。
- psycopg3：同步，不符合全异步要求。
