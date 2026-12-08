"""将 roles.name 的全量唯一约束改为部分唯一索引（软删除友好）

与迁移 0004 同理：roles.name 为全量 UNIQUE 约束，而角色为软删除，
导致已删除角色名仍占用，同名重建触发唯一冲突。

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE roles DROP CONSTRAINT IF EXISTS roles_name_key")
    op.execute("CREATE UNIQUE INDEX uq_roles_name_active ON roles (name) WHERE deleted_at IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_roles_name_active")
    op.execute("ALTER TABLE roles ADD CONSTRAINT roles_name_key UNIQUE (name)")
