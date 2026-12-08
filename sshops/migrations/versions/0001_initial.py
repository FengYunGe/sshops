"""initial schema - 身份权限 + CMDB + 任务体系 + 审计

所有 SQL 手写，不依赖 ORM 模型。
时间统一 TIMESTAMPTZ（UTC）；软删除表增加 deleted_at；审计日志 append-only 不删除。

Revision ID: 0001
Revises:
Create Date: 2026-12-04

"""

from __future__ import annotations

import re

from alembic import op

# revision identifiers
revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_DOLLAR_RE = re.compile(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$")


def _split_sql(script: str) -> list[str]:
    """按分号切分多语句 SQL，忽略字符串、标识符、注释与 dollar-quote 中的分号。

    asyncpg 扩展协议一次只能执行一条语句，因此迁移 SQL 必须逐条执行。
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(script)
    in_single = in_double = in_line_comment = in_block_comment = False
    dollar_tag: str | None = None

    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
        elif in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                i += 1
                in_block_comment = False
        elif dollar_tag is not None:
            if script.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag) - 1
                dollar_tag = None
            else:
                buf.append(ch)
        elif in_single:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 1
                else:
                    in_single = False
        elif in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
        elif ch == "-" and nxt == "-":
            buf.append(ch)
            in_line_comment = True
        elif ch == "/" and nxt == "*":
            buf.append(ch)
            in_block_comment = True
        elif ch == "'":
            buf.append(ch)
            in_single = True
        elif ch == '"':
            buf.append(ch)
            in_double = True
        elif ch == "$":
            match = _DOLLAR_RE.match(script, i)
            if match:
                dollar_tag = match.group(0)
                buf.append(dollar_tag)
                i += len(dollar_tag) - 1
            else:
                buf.append(ch)
        elif ch == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
        else:
            buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _exec_block(script: str) -> None:
    """逐条执行 SQL 块（asyncpg 不支持一次 prepare 多条语句）。"""
    for statement in _split_sql(script):
        op.execute(statement)


def upgrade() -> None:
    # ===================================================================
    # 1. 身份认证
    # ===================================================================

    _exec_block("""
        CREATE TABLE users (
            id              BIGSERIAL PRIMARY KEY,
            username        TEXT NOT NULL UNIQUE,
            email           TEXT UNIQUE,
            full_name       TEXT,
            password_hash   TEXT NOT NULL,           -- argon2id encoded string
            is_active       BOOLEAN NOT NULL DEFAULT TRUE,
            last_login_at   TIMESTAMPTZ,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ
        );
        CREATE INDEX idx_users_active ON users (is_active) WHERE deleted_at IS NULL;
    """)

    _exec_block("""
        CREATE TABLE roles (
            id              BIGSERIAL PRIMARY KEY,
            name            TEXT NOT NULL UNIQUE,
            description     TEXT,
            is_system       BOOLEAN NOT NULL DEFAULT FALSE,  -- system roles 不可删除
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ
        );
    """)

    _exec_block("""
        CREATE TABLE user_roles (
            user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role_id         BIGINT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            assigned_by_id  BIGINT REFERENCES users(id) ON DELETE SET NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, role_id)
        );
        CREATE INDEX idx_user_roles_role ON user_roles (role_id);
    """)

    # RBAC 三维度：role × asset_group × operation_type
    # asset_group_id = NULL 表示通配所有资产组
    _exec_block("""
        CREATE TABLE role_asset_group_permissions (
            id              BIGSERIAL PRIMARY KEY,
            role_id         BIGINT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            asset_group_id  BIGINT,   -- NULL = 全部资产组
            operation_type  TEXT NOT NULL,
            -- CHECK (operation_type IN (
            --   'terminal','bulk_command','bulk_script','schedule_manage',
            --   'asset_manage','credential_manage','audit_view','user_manage',
            --   'read_only_command','config_change'
            -- ))
            UNIQUE (role_id, asset_group_id, operation_type)
        );
        CREATE INDEX idx_rbac_role ON role_asset_group_permissions (role_id);
        CREATE INDEX idx_rbac_asset_group ON role_asset_group_permissions (asset_group_id)
            WHERE asset_group_id IS NOT NULL;
    """)

    _exec_block("""
        CREATE TABLE refresh_tokens (
            id              BIGSERIAL PRIMARY KEY,
            user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash      TEXT NOT NULL UNIQUE,   -- SHA256(token)
            expires_at      TIMESTAMPTZ NOT NULL,
            revoked_at      TIMESTAMPTZ,
            rotated_from_id BIGINT REFERENCES refresh_tokens(id) ON DELETE SET NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at    TIMESTAMPTZ
        );
        CREATE INDEX idx_refresh_user ON refresh_tokens (user_id);
        CREATE INDEX idx_refresh_expired ON refresh_tokens (expires_at);
        CREATE INDEX idx_refresh_revoked ON refresh_tokens (revoked_at) WHERE revoked_at IS NULL;
    """)

    # ===================================================================
    # 2. CMDB 资产
    # ===================================================================

    _exec_block("""
        CREATE TABLE asset_groups (
            id              BIGSERIAL PRIMARY KEY,
            parent_id       BIGINT REFERENCES asset_groups(id) ON DELETE CASCADE,
            name            TEXT NOT NULL,
            description     TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ,
            UNIQUE (parent_id, name)
        );
    """)

    _exec_block("""
        CREATE TABLE vendor_profiles (
            id              BIGSERIAL PRIMARY KEY,
            vendor          TEXT NOT NULL,
            model           TEXT NOT NULL DEFAULT '*',
            user_prompt     TEXT NOT NULL,          -- 用户态提示符 regex
            privileged_prompt  TEXT,                -- 特权态提示符 regex
            config_prompt   TEXT,                   -- 配置态提示符 regex
            paging_command  TEXT,                   -- 关闭分页命令（如 terminal length 0）
            enable_command  TEXT,                   -- 进入特权态命令
            disable_command TEXT,                   -- 退出特权态命令
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ,
            UNIQUE (vendor, model)
        );
    """)

    _exec_block("""
        CREATE TABLE assets (
            id                  BIGSERIAL PRIMARY KEY,
            name                TEXT NOT NULL,
            ip                  INET,
            hostname            TEXT,
            port                INTEGER NOT NULL DEFAULT 22,
            ci_type             TEXT NOT NULL,  -- physical_server/virtual_machine/network_device/security_device/generic_ssh
            vendor              TEXT,
            model               TEXT,
            vendor_profile_id   BIGINT REFERENCES vendor_profiles(id) ON DELETE SET NULL,
            protocol_pref       TEXT NOT NULL DEFAULT 'ssh',  -- ssh/telnet/auto
            allow_telnet        BOOLEAN NOT NULL DEFAULT FALSE,
            group_id            BIGINT REFERENCES asset_groups(id) ON DELETE SET NULL,
            credential_id       BIGINT,   -- 关联 credentials.id（外键在 credentials 创建后补齐）
            tags                JSONB NOT NULL DEFAULT '[]',
            status              TEXT NOT NULL DEFAULT 'unknown',
            extra               JSONB NOT NULL DEFAULT '{}',
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at          TIMESTAMPTZ,
            CHECK (port >= 1 AND port <= 65535),
            CHECK (ci_type IN ('physical_server','virtual_machine','network_device','security_device','generic_ssh')),
            CHECK (protocol_pref IN ('ssh','telnet','auto'))
        );
        CREATE INDEX idx_assets_group ON assets (group_id);
        CREATE INDEX idx_assets_ci_type ON assets (ci_type);
        CREATE INDEX idx_assets_tags ON assets USING GIN (tags);
        CREATE INDEX idx_assets_status ON assets (status);
    """)

    _exec_block("""
        CREATE TABLE asset_relations (
            id              BIGSERIAL PRIMARY KEY,
            from_asset_id   BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            to_asset_id     BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            relation_type   TEXT NOT NULL,  -- depends_on/deployed_on/connects_to
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CHECK (from_asset_id != to_asset_id),
            UNIQUE (from_asset_id, to_asset_id, relation_type)
        );
        CREATE INDEX idx_asset_relations_from ON asset_relations (from_asset_id);
        CREATE INDEX idx_asset_relations_to ON asset_relations (to_asset_id);
    """)

    _exec_block("""
        CREATE TABLE asset_versions (
            id              BIGSERIAL PRIMARY KEY,
            asset_id        BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            changed_by_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
            change_reason   TEXT,
            before_snapshot JSONB NOT NULL,
            after_snapshot  JSONB NOT NULL,
            diff            JSONB NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_asset_versions_asset ON asset_versions (asset_id, created_at DESC);
    """)

    # ===================================================================
    # 3. 凭证
    # ===================================================================

    _exec_block("""
        CREATE TABLE credentials (
            id              BIGSERIAL PRIMARY KEY,
            name            TEXT NOT NULL,
            type            TEXT NOT NULL,  -- ssh_password / ssh_private_key
            encrypted_data  BYTEA NOT NULL,
            nonce           BYTEA NOT NULL CHECK (octet_length(nonce) = 12),
            key_version     INTEGER NOT NULL DEFAULT 1,
            username        TEXT NOT NULL,
            passphrase      BYTEA,   -- 私钥 passphrase，同样加密
            description     TEXT,
            extra           JSONB NOT NULL DEFAULT '{}',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ,
            CHECK (type IN ('ssh_password','ssh_private_key'))
        );
        -- 补齐 assets → credentials 外键
        ALTER TABLE assets ADD CONSTRAINT fk_assets_credential
            FOREIGN KEY (credential_id) REFERENCES credentials(id) ON DELETE SET NULL;
    """)

    # ===================================================================
    # 4. SSH 会话 + 录制
    # ===================================================================

    _exec_block("""
        CREATE TABLE ssh_sessions (
            id              BIGSERIAL PRIMARY KEY,
            session_id      UUID NOT NULL UNIQUE,
            user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            asset_id        BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            protocol        TEXT NOT NULL,  -- ssh / telnet
            insecure_channel BOOLEAN NOT NULL DEFAULT FALSE,
            protocol_downgraded BOOLEAN NOT NULL DEFAULT FALSE,
            status          TEXT NOT NULL,  -- connecting/connected/disconnected/detached/closed/error
            remote_addr     INET,
            connected_at    TIMESTAMPTZ,
            disconnected_at TIMESTAMPTZ,
            closed_by_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
            error_reason    TEXT,
            recording_path  TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_sessions_user ON ssh_sessions (user_id);
        CREATE INDEX idx_sessions_asset ON ssh_sessions (asset_id);
        CREATE INDEX idx_sessions_status ON ssh_sessions (status);
    """)

    # ===================================================================
    # 5. 命令规则 + 命令日志
    # ===================================================================

    _exec_block("""
        CREATE TABLE command_rules (
            id              BIGSERIAL PRIMARY KEY,
            name            TEXT NOT NULL,
            action          TEXT NOT NULL,  -- block/confirm/warn
            pattern         TEXT NOT NULL,  -- regex pattern
            description     TEXT,
            scope           TEXT NOT NULL DEFAULT 'all',  -- all/bulk/terminal
            enabled         BOOLEAN NOT NULL DEFAULT TRUE,
            created_by_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CHECK (action IN ('block','confirm','warn'))
        );
    """)

    _exec_block("""
        CREATE TABLE command_logs (
            id              BIGSERIAL PRIMARY KEY,
            user_id         BIGINT,
            asset_id        BIGINT REFERENCES assets(id) ON DELETE SET NULL,
            session_id      UUID,
            command         TEXT,          -- 脱敏后
            risk_rule_id    BIGINT REFERENCES command_rules(id) ON DELETE SET NULL,
            risk_action     TEXT,          -- block/confirm/warn/none
            result_status   TEXT,          -- blocked/success/failed
            channel         TEXT NOT NULL,  -- ssh/telnet
            insecure_channel BOOLEAN NOT NULL DEFAULT FALSE,
            executed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_cmd_logs_asset_time ON command_logs (asset_id, executed_at);
        CREATE INDEX idx_cmd_logs_user ON command_logs (user_id);
    """)

    # ===================================================================
    # 6. 脚本库
    # ===================================================================

    _exec_block("""
        CREATE TABLE script_library (
            id              BIGSERIAL PRIMARY KEY,
            name            TEXT NOT NULL,
            description     TEXT,
            parameters      JSONB NOT NULL DEFAULT '[]',  -- [{name, required, type, default}]
            latest_version  INTEGER NOT NULL DEFAULT 1,
            enabled         BOOLEAN NOT NULL DEFAULT TRUE,
            created_by_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at      TIMESTAMPTZ,
            UNIQUE (name)
        );
    """)

    _exec_block("""
        CREATE TABLE script_versions (
            id              BIGSERIAL PRIMARY KEY,
            script_id       BIGINT NOT NULL REFERENCES script_library(id) ON DELETE CASCADE,
            version         INTEGER NOT NULL,
            content         TEXT NOT NULL,
            change_summary  TEXT,
            created_by_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (script_id, version)
        );
    """)

    # ===================================================================
    # 7. 批量作业 + 执行目标
    # ===================================================================

    _exec_block("""
        CREATE TABLE job_executions (
            id                  BIGSERIAL PRIMARY KEY,
            user_id             BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            scheduled_job_id    BIGINT,   -- FK 在 scheduled_jobs 创建后补齐
            job_type            TEXT NOT NULL,  -- bulk_command / bulk_script
            script_id           BIGINT REFERENCES script_library(id) ON DELETE SET NULL,
            script_version      INTEGER,
            command             TEXT,
            parameters          JSONB NOT NULL DEFAULT '{}',
            targets_selected    JSONB NOT NULL,  -- 最终执行的资产快照
            execution_strategy  TEXT NOT NULL,   -- parallel/serial/rolling
            max_concurrency     INTEGER NOT NULL DEFAULT 20,
            batch_size          INTEGER,
            batch_delay_seconds REAL,
            error_strategy      TEXT NOT NULL DEFAULT 'continue_on_error',
            batch_failure_threshold REAL,
            status              TEXT NOT NULL,   -- pending/running/success/failed/partial_success/cancelled
            total_targets       INTEGER NOT NULL DEFAULT 0,
            success_count       INTEGER NOT NULL DEFAULT 0,
            failed_count        INTEGER NOT NULL DEFAULT 0,
            skipped_count       INTEGER NOT NULL DEFAULT 0,
            blocked_count       INTEGER NOT NULL DEFAULT 0,
            started_at          TIMESTAMPTZ,
            finished_at         TIMESTAMPTZ,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_job_exec_status ON job_executions (status);
        CREATE INDEX idx_job_exec_user ON job_executions (user_id);
    """)

    _exec_block("""
        CREATE TABLE job_execution_targets (
            id              BIGSERIAL PRIMARY KEY,
            execution_id    BIGINT NOT NULL REFERENCES job_executions(id) ON DELETE CASCADE,
            asset_id        BIGINT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            asset_name      TEXT NOT NULL,     -- 执行时的资产名快照
            status          TEXT NOT NULL,     -- pending/running/success/failed/skipped/blocked
            exit_code       INTEGER,
            stdout          TEXT,
            stderr          TEXT,
            error_reason    TEXT,              -- connect_failed/auth_failed/timeout/blocked_by_rule/...
            protocol_used   TEXT,              -- ssh / telnet
            insecure_channel BOOLEAN NOT NULL DEFAULT FALSE,
            protocol_downgraded BOOLEAN NOT NULL DEFAULT FALSE,
            started_at      TIMESTAMPTZ,
            finished_at     TIMESTAMPTZ,
            duration_ms     INTEGER,
            UNIQUE (execution_id, asset_id)
        );
        CREATE INDEX idx_job_target_exec ON job_execution_targets (execution_id);
        CREATE INDEX idx_job_target_status ON job_execution_targets (status);
    """)

    # ===================================================================
    # 8. 定时任务
    # ===================================================================

    _exec_block("""
        CREATE TABLE scheduled_jobs (
            id              BIGSERIAL PRIMARY KEY,
            user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name            TEXT NOT NULL,
            description     TEXT,
            job_type        TEXT NOT NULL,  -- bulk_command / bulk_script
            command         TEXT,
            script_id       BIGINT REFERENCES script_library(id) ON DELETE SET NULL,
            parameters      JSONB NOT NULL DEFAULT '{}',
            target_selector JSONB NOT NULL,  -- 动态目标选择器
            cron_expression TEXT NOT NULL,   -- 5 段
            timezone        TEXT NOT NULL DEFAULT 'UTC',
            overlap_policy  TEXT NOT NULL DEFAULT 'skip',  -- skip/queue
            retry_count     INTEGER NOT NULL DEFAULT 0,
            retry_backoff_base REAL NOT NULL DEFAULT 1.0,
            retry_jitter    REAL NOT NULL DEFAULT 0.0,
            enabled         BOOLEAN NOT NULL DEFAULT TRUE,
            next_run_at     TIMESTAMPTZ,
            last_run_at     TIMESTAMPTZ,
            webhook_url     TEXT,
            webhook_secret  BYTEA,           -- 可选，用于签名
            failure_threshold INTEGER NOT NULL DEFAULT 0,  -- 连续失败多少次告警
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CHECK (overlap_policy IN ('skip','queue'))
        );
        CREATE INDEX idx_schedule_enabled_next ON scheduled_jobs (enabled, next_run_at);
    """)

    # 补齐 job_executions → scheduled_jobs 外键
    _exec_block("""
        ALTER TABLE job_executions ADD CONSTRAINT fk_job_exec_schedule
            FOREIGN KEY (scheduled_job_id) REFERENCES scheduled_jobs(id) ON DELETE SET NULL;
    """)

    # ===================================================================
    # 9. 审计日志（append-only，禁止 UPDATE/DELETE）
    # ===================================================================

    _exec_block("""
        CREATE TABLE audit_logs (
            id              BIGSERIAL PRIMARY KEY,
            trace_id        UUID NOT NULL,
            user_id         BIGINT,
            action          TEXT NOT NULL,
            object_type     TEXT NOT NULL,
            object_id       TEXT,
            result          TEXT NOT NULL CHECK (result IN ('success','failed','blocked')),
            source_ip       INET,
            risk_flags      TEXT[] NOT NULL DEFAULT '{}',
            detail          JSONB NOT NULL DEFAULT '{}',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_audit_user ON audit_logs (user_id);
        CREATE INDEX idx_audit_created ON audit_logs (created_at);
        CREATE INDEX idx_audit_action ON audit_logs (action);
    """)

    # ===================================================================
    # 10. Bootstrap：预置 system roles
    # ===================================================================

    _exec_block("""
        INSERT INTO roles (name, description, is_system) VALUES
            ('super_admin',    '超级管理员，拥有全部权限', TRUE),
            ('asset_admin',    '资产管理管理员', TRUE),
            ('operator',       '日常运维操作（终端 + 批量命令）', TRUE),
            ('auditor',        '审计只读权限', TRUE)
        ON CONFLICT (name) DO NOTHING;
    """)

    _exec_block("""
        -- super_admin: 通配所有操作
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT id, NULL, op FROM roles, (VALUES
            ('terminal'),('bulk_command'),('bulk_script'),('schedule_manage'),
            ('asset_manage'),('credential_manage'),('audit_view'),('user_manage'),
            ('read_only_command'),('config_change')
        ) AS t(op) WHERE name = 'super_admin'
        ON CONFLICT DO NOTHING;
    """)


def downgrade() -> None:
    """完整回退（DROP 所有表）。迁移链无依赖，可安全重建。"""
    # 按外键依赖逆序删除
    _exec_block("DROP TABLE IF EXISTS audit_logs CASCADE")
    _exec_block("DROP TABLE IF EXISTS scheduled_jobs CASCADE")
    _exec_block("DROP TABLE IF EXISTS job_execution_targets CASCADE")
    _exec_block("DROP TABLE IF EXISTS job_executions CASCADE")
    _exec_block("DROP TABLE IF EXISTS script_versions CASCADE")
    _exec_block("DROP TABLE IF EXISTS script_library CASCADE")
    _exec_block("DROP TABLE IF EXISTS command_logs CASCADE")
    _exec_block("DROP TABLE IF EXISTS command_rules CASCADE")
    _exec_block("DROP TABLE IF EXISTS ssh_sessions CASCADE")
    _exec_block("DROP TABLE IF EXISTS asset_versions CASCADE")
    _exec_block("DROP TABLE IF EXISTS asset_relations CASCADE")
    _exec_block("DROP TABLE IF EXISTS assets CASCADE")
    _exec_block("DROP TABLE IF EXISTS asset_groups CASCADE")
    _exec_block("DROP TABLE IF EXISTS credentials CASCADE")
    _exec_block("DROP TABLE IF EXISTS vendor_profiles CASCADE")
    _exec_block("DROP TABLE IF EXISTS refresh_tokens CASCADE")
    _exec_block("DROP TABLE IF EXISTS role_asset_group_permissions CASCADE")
    _exec_block("DROP TABLE IF EXISTS user_roles CASCADE")
    _exec_block("DROP TABLE IF EXISTS roles CASCADE")
    _exec_block("DROP TABLE IF EXISTS users CASCADE")
