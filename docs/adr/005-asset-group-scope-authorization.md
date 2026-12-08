# ADR-005：资产组级数据授权（Scope RBAC）

## 状态

已采纳（2026-12-06）

## 实施记录（2026-12-06）

阶段 0–3 已落地，核心改动：

- `users_repo.user_has_permission` 改为祖先链递归匹配；新增 `user_has_any_permission`（功能可用性）与 `user_has_global_permission`。
- 新增 `asset_repo.list_visible_group_ids` / `list_visible_groups`（含 `inherited` 标记）与 `expand_group_ids`。
- `auth_service.resolve_scope` 统一解析全局/组级范围；读写端点、终端/SFTP（沿用 `check_permission`）、批量预览/创建、定时任务执行均接入。
- 批量创建/预览存在无权目标时整体 403；执行阶段权限被收回的目标记录 `blocked_by_rbac`；定时任务解析被拒时写 `scheduler.rbac_blocked` 审计并跳过本次触发。
- 迁移 0011 增加 `asset_groups(parent_id) WHERE deleted_at IS NULL` 索引。

与设计的偏差：首版未实现请求级权限缓存（单进程下每次请求实时查库，优先保证授权变更即时生效）；如后续出现性能瓶颈再按本 ADR 的性能方案补充。

第九轮复测补充（2026-12-06）：资产组结构管理从 `asset_manage` 拆出为独立 `group_manage`（仅 `super_admin`），避免资产管理员删除他人资产组；组级授权的数据面不变。资产组嵌套深度上限 3 层，列表按父子拓扑排序。脚本版本正文收紧为仅 `script_manage` 可读。

验证：组级授权矩阵 29/29 通过（读隔离、未分组不可见、跨组写拒绝、祖先链只读、批量子树展开与混合 scope 拒绝）；全量测试 99 passed, 1 skipped。

## 背景

第八轮复测提出（报告 8.6）：`asset_admin` 持 `asset_manage` 可跨用户管理所有资产组。当前系统所有授权行的 `asset_group_id` 均为 `NULL`，即全局权限；资产、资产组、批量目标、终端/SFTP 也都不按组隔离。资产组只是分类维度，不是安全边界。

若业务需要按部门/项目隔离资产（如 A 组管理员只能看到并操作 A 组及其子组的资产），必须把资产组升级为授权 scope，并让**所有访问资产的路径**共享同一套判定。只给组接口加创建者校验会造成“组可见、组内资产不可见”的割裂，不能采用。

本 ADR 给出完整改造方案，不涉及脚本库、凭证、审计等无组归属的资源。

## 决策

启用资产组级数据授权，语义如下：

| 授权行 `asset_group_id` | 含义 |
|---|---|
| `NULL` | 全局：所有资产组与未分组资产 |
| `G` | `G` 及其全部子孙组（子树继承） |
| `super_admin` 角色 | 始终全通 |

补充规则：

1. **未分组资产（`assets.group_id IS NULL`）只有全局授权可见**，组级授权不可见，避免绕过归组。
2. 授权判断以**目标资产所属组的祖先链**为准，而非向下展开全部子树，单资源校验成本更低。
3. 读与写使用同一套 scope；写操作在 scope 之外一律 403。
4. 批量/定时任务遇到无权资产默认**整体拒绝**，不静默缩小执行范围（避免运维误判“全部执行成功”）。

## 现状基础（可直接复用）

| 能力 | 现状 |
|---|---|
| 授权存储 | `role_asset_group_permissions(role_id, asset_group_id, operation_type)`，迁移 0010 已保证 NULL 组唯一 |
| 授权 UI | `app/static/js/pages/users.js` 已支持选择资产组授予/撤销 |
| 资产归属 | `assets.group_id → asset_groups(id)`，已有 `idx_assets_group` |
| 权限入口 | `users_repo.user_has_permission(user_id, op, asset_group_id)` |
| 终端/SFTP | `terminal_service`、`sftp_service` 已按 `asset["group_id"]` 调用 `check_permission` |
| 批量解析 | `bulk_executor.resolve_target_assets` 只按条件查资产，**未做权限过滤** |
| 定时任务 | `scheduler_jobs` 从 `target_selector` 取 `asset_ids/group_ids/tags/ci_type` 复用批量解析 |

因此主要工作是：把“精确组匹配”升级为“子树继承”，并把缺失的 scope 过滤补到资产读接口、批量与定时任务链路。

## 详细设计

### 1. 权限判定（单个目标组）

修改 `app/repositories/users.py::user_has_permission`：把 `p.asset_group_id = $3` 改为祖先链匹配。

```sql
WITH RECURSIVE chain AS (
    SELECT id, parent_id FROM asset_groups WHERE id = $3
    UNION ALL
    SELECT g.id, g.parent_id
    FROM asset_groups g JOIN chain c ON g.id = c.parent_id
)
SELECT 1
FROM user_roles ur
JOIN roles r ON r.id = ur.role_id
JOIN role_asset_group_permissions p ON p.role_id = r.id
WHERE ur.user_id = $1
  AND r.deleted_at IS NULL
  AND p.operation_type = $2
  AND (
      p.asset_group_id IS NULL
      OR p.asset_group_id IN (SELECT id FROM chain)
  )
LIMIT 1
```

- `$3 IS NULL`（未分组资产）时，只有 `p.asset_group_id IS NULL` 命中；实现上用 `COALESCE` 或分支 SQL。
- `super_admin` 判定保留，但改为独立的 `has_role()` 短路，避免当前 SQL 里每行相关子查询。
- 递归深度受 ADR 实施项“组深度 ≤ 3”约束，CTE 有界。

### 2. 可见组集合（列表过滤用）

新增 `app/repositories/assets.py::list_visible_group_ids(user_id, operation_type)`：

```sql
WITH RECURSIVE granted AS (
    SELECT p.asset_group_id AS id
    FROM user_roles ur
    JOIN roles r ON r.id = ur.role_id
    JOIN role_asset_group_permissions p ON p.role_id = r.id
    WHERE ur.user_id = $1 AND p.operation_type = $2 AND p.asset_group_id IS NOT NULL
    UNION
    SELECT g.id FROM asset_groups g JOIN granted gr ON g.parent_id = gr.id
    WHERE g.deleted_at IS NULL
)
SELECT id FROM granted
```

另返回 `has_global` 标记（是否存在 `asset_group_id IS NULL` 的授权），用于决定“是否全量可见”。

服务层封装 `auth_service.get_scope(user_id, op) -> Scope(has_global, group_ids)`，请求内缓存。

### 3. 资产读接口

| 接口 | 改动 |
|---|---|
| `GET /api/assets` | 有全局授权：现状不变；仅组级授权：`list_assets` 增加 `visible_group_ids` 参数，SQL 加 `group_id = ANY($n)`；结果不含未分组资产 |
| `GET /api/assets/{id}` | 取资产后按 `asset.group_id` 调 `check_permission(asset_view)`；无权返回 404，避免枚举 |
| `GET /api/assets/relations/{id}`、`/versions` | 同上，先校验资产可见性再返回 |
| `GET /api/asset-groups` | 全局授权返回全部；组级授权返回“授权节点子树 + 祖先链”。祖先链节点只读展示（`inherited: true`），不可在其下创建/删除 |
| `GET /api/asset-groups/{id}` | 目标组须在可见集合内，否则 404 |

### 4. 资产与组写接口

| 操作 | 校验 |
|---|---|
| 创建资产 | `asset_manage` + 目标 `group_id` 在可见 scope 内；组级授权不允许创建未分组资产 |
| 更新资产 | `asset_manage` + 当前组在 scope 内；若修改 `group_id`，源组与目标组都必须可写 |
| 删除资产 | `asset_manage` + 资产当前组在 scope 内 |
| 创建资产组 | `asset_manage` + `parent_id` 在 scope 内；组级授权不能建根组，全局授权可建根组 |
| 删除资产组 | 目标组在 scope 内；保留“有子组/资产则拒绝”的现有约束 |
| 移动资产组（未来 PATCH） | 需同时满足深度限制与防环，见 ADR 实施项 |

### 5. 批量执行

`resolve_target_assets` 增加 `user_id` 与 `operation_type` 参数，解析完成后逐资产校验 `check_permission(user_id, op, asset.group_id)`：

- 创建批量作业时校验一次，无权资产直接 403，错误信息只返回数量，不回显无权资产名。
- 执行时再次校验（防止创建后权限被收回），无权目标标记 `blocked`，`error_reason="blocked_by_rbac"`，作业整体状态按现有 `error_strategy` 处理。
- 不采用“静默跳过并继续”，避免安全边界模糊。
- 定时任务在触发时以 `scheduled_jobs.user_id` 重新解析并校验；创建者权限被收回后，本次触发跳过全部目标并写审计 `scheduler.rbac_blocked`。

### 6. 终端与 SFTP

无需改调用点：`terminal_service` / `sftp_service` 已传资产组。改造 `user_has_permission` 后自动获得子树语义。

### 7. 前端

- 组树：只渲染后端返回的可见节点；`inherited` 节点置灰，不显示“新建子组/删除”按钮。
- 资产页：组筛选下拉只显示可见组；无权资产不出现在列表与终端/SFTP 选择器。
- 授权页：保持现有“操作 + 资产组”选择器；新增提示“授予某组即包含其所有子组”。
- 批量页：目标选择器只允许选择可见组；后端 403 时明确提示“包含无权资产”。

### 8. 性能与缓存

- 每个请求最多解析一次 scope（ContextVar 请求级缓存）；权限变更在同一进程内即时生效。
- 生产为单 worker（当前部署形态）可直接使用进程内缓存；若未来多 worker，改为短 TTL（如 30s）或不缓存，禁止引入 Redis。
- 建议补索引 `asset_groups(parent_id)`（外键不自动建索引），并复用现有 `idx_assets_group`。
- 递归 CTE 深度受 ≤3 层约束，列表查询成本可控。

### 9. 数据迁移与兼容

- **无表结构变更**：`asset_group_id`、`assets.group_id` 均已存在。
- 现有系统角色授权全为 `NULL`，升级后行为不变（全局可见/可操作）。
- 组级授权仅对显式配置的角色生效，可从 `operator` 试点。
- 可选迁移 0011：仅新增 `asset_groups(parent_id)` 索引，不需要数据回填。
- 回滚：回退代码即可恢复精确匹配语义，不需要数据回滚。

## 实施顺序

| 阶段 | 内容 | 可独立验证 |
|---|---|---|
| 0 | `user_has_permission` 子树语义 + scope 查询 + 单元测试 | 现有 NULL 授权回归全绿 |
| 1 | 资产/资产组读接口过滤 + 前端组树 | 组级只读账号矩阵 |
| 2 | 资产/资产组写接口 scope 校验 | 跨组写 403 |
| 3 | 批量目标校验 + 定时任务执行校验 | 含无权目标作业 403 / blocked 审计 |
| 4 | 终端/SFTP 回归 + 审计与文档 | 子树内终端可用、子树外 403 |

每阶段结束跑原有质量门禁与新增矩阵测试；阶段 0 不改变任何现有用户行为。

## 测试策略

1. **权限矩阵**：构造 root / deptA / deptA.child / deptB 四组与资产；用户仅授权 deptA：
   - 可读 deptA 与 deptA.child 的资产；不可读 deptB 与未分组资产。
   - 对 deptB 资产执行终端、SFTP、批量、定时任务均 403。
   - 在 deptA 下创建子组 200；在 deptB 下创建 403；创建根组 403。
2. **写越权**：修改资产 `group_id` 从 deptA 移到 deptB → 403。
3. **批量作业**：目标含 1 个无权资产 → 整体 403，作业不落库。
4. **定时任务**：创建后撤销创建者权限 → 下次触发全部 `blocked_by_rbac` 且有审计。
5. **回归**：全局授权账号（super_admin、现有 asset_admin/operator）全部原有用例通过。
6. **性能**：3 层组、1000 资产下资产列表 p95 不超过基线 2 倍。

## 风险与缓解

| 风险 | 缓解 |
|---|---|
| 子树继承语义被误读为“仅本组” | 授权 UI 与文档明确“包含所有子组” |
| 未分组资产默认不可见导致业务中断 | 上线前统计未分组资产并归组；给全局角色保留可见性 |
| 批量整体拒绝影响现有流程 | 现有系统角色均为全局授权，不受影响；仅新组级角色受限 |
| 递归查询性能 | 深度 ≤3、请求级缓存、补 `parent_id` 索引 |
| 祖先链只读节点被误操作 | 前端置灰 + 后端对祖先节点写操作返回 403 |
| 多 worker 缓存不一致 | 单 worker 用进程缓存；多 worker 改短 TTL 或禁用缓存 |

## 验收标准

1. 授权 deptA 的用户，资产列表只含 deptA 子树资产，不含未分组与 deptB。
2. 同一用户对 deptB 资产的详情、终端、SFTP、批量、定时任务全部被拒绝。
3. 写操作（资产增删改、组创建/删除）在 scope 外统一 403，无部分成功。
4. `NULL` 全局授权账号行为与升级前完全一致。
5. 批量作业不会静默缩减目标；无权目标产生明确 403 或 `blocked_by_rbac` 审计。
6. 权限变更后无需重新登录，下一次请求即生效。
7. 质量门禁通过：ruff、format、mypy strict、pytest、pip-audit。

## 不在本方案范围

- 凭证管理仍为全局权限（凭证与资产解耦，后续可按资产组归属凭证）。
- 脚本库、命令规则、审计日志无组归属，保持全局权限。
- 资产组移动（PATCH）与深度限制由 ADR 实施项“组结构约束”配套处理。
