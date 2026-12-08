"""脚本管理权限拆分 + 用户令牌版本

第六轮破坏性复测发现：
1. `/api/scripts` 写端点仅校验 `bulk_script`（执行权限），operator 默认可篡改/删除
   管理员脚本并注入可执行版本，构成脚本供应链越权。拆出独立 `script_manage`
   权限（创建/修改/删除/新增版本），`bulk_script` 仅保留执行能力。
2. 管理员重置密码后，改密前签发的 access token 在剩余 TTL 内仍有效。
   新增 `users.token_version`，签发时写入 JWT，鉴权时比对；改密自增即令旧 token 失效。

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 用户令牌版本：改密时自增，使旧 access token 立即失效
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0")

    # 2. 脚本管理权限：仅授予系统超级管理员，operator 不再具备脚本写权限
    op.execute(
        """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT r.id, NULL, 'script_manage'
        FROM roles r
        WHERE r.name = 'super_admin' AND r.is_system = TRUE
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions p
        USING roles r
        WHERE p.role_id = r.id
          AND r.name = 'super_admin'
          AND r.is_system = TRUE
          AND p.asset_group_id IS NULL
          AND p.operation_type = 'script_manage';
        """
    )
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS token_version")
