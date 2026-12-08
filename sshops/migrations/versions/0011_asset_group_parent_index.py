"""资产组层级查询索引

组级授权按祖先链/子树递归查询 `asset_groups.parent_id`，PostgreSQL 外键不会
自动创建索引。补一个仅覆盖活动行的部分索引，控制递归查询成本。

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_asset_groups_parent_active
        ON asset_groups (parent_id)
        WHERE deleted_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_asset_groups_parent_active")
