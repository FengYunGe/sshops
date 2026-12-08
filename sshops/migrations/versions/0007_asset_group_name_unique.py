"""资产组名称唯一约束（部分索引）+ 软删除友好

第七轮复测发现：
1. `asset_groups` 原有 `UNIQUE (parent_id, name)`，但 PostgreSQL 中 NULL 互不相等，
   顶级组（parent_id IS NULL）的同名记录不受约束，导致同名僵尸组可无限堆积；
   同时软删除行仍占用名称，与其它表的软删除策略不一致。
2. `POST /api/asset-groups` 直接返回 asyncpg.Record 触发序列化异常，
   数据已提交但响应 500。该问题在路由层修复，本迁移只处理唯一性。

修复：改为两个部分唯一索引（仅约束未删除记录）：
- 顶级组：name 唯一（parent_id IS NULL）
- 子组：parent_id + name 唯一（parent_id IS NOT NULL）

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE asset_groups DROP CONSTRAINT IF EXISTS asset_groups_parent_id_name_key")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_asset_groups_root_name_active
        ON asset_groups (name)
        WHERE parent_id IS NULL AND deleted_at IS NULL
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_asset_groups_child_name_active
        ON asset_groups (parent_id, name)
        WHERE parent_id IS NOT NULL AND deleted_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_asset_groups_child_name_active")
    op.execute("DROP INDEX IF EXISTS uq_asset_groups_root_name_active")
    op.execute("ALTER TABLE asset_groups ADD CONSTRAINT asset_groups_parent_id_name_key UNIQUE (parent_id, name)")
