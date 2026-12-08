"""资产/凭证创建者字段 + access token 显式撤销表

第十轮复测整改：
- M2：资产与凭证缺少对象级所有权，无法限制跨主体删除。新增 created_by_id，
  历史数据回填给最早的管理员账号；删除动作仅创建者或 super_admin 可执行。
- 登出后 access token 仍有效至 TTL。新增 jti 撤销表，登出时写入，鉴权时校验。

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE assets
        ADD COLUMN IF NOT EXISTS created_by_id BIGINT REFERENCES users(id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE credentials
        ADD COLUMN IF NOT EXISTS created_by_id BIGINT REFERENCES users(id) ON DELETE SET NULL
        """
    )
    # 历史数据回填给最早的管理员（通常为 admin），避免旧数据永久不可删除
    op.execute(
        """
        UPDATE assets SET created_by_id = (SELECT id FROM users ORDER BY id ASC LIMIT 1)
        WHERE created_by_id IS NULL
        """
    )
    op.execute(
        """
        UPDATE credentials SET created_by_id = (SELECT id FROM users ORDER BY id ASC LIMIT 1)
        WHERE created_by_id IS NULL
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_assets_created_by ON assets (created_by_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_credentials_created_by ON credentials (created_by_id)")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS revoked_access_tokens (
            jti         TEXT PRIMARY KEY,
            expires_at  TIMESTAMPTZ NOT NULL,
            revoked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_revoked_access_expires ON revoked_access_tokens (expires_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS revoked_access_tokens")
    op.execute("DROP INDEX IF EXISTS idx_credentials_created_by")
    op.execute("DROP INDEX IF EXISTS idx_assets_created_by")
    op.execute("ALTER TABLE credentials DROP COLUMN IF EXISTS created_by_id")
    op.execute("ALTER TABLE assets DROP COLUMN IF EXISTS created_by_id")
