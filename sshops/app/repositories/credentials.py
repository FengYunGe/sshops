"""凭证 Repository —— 存储加密凭证元数据（绝不存明文）。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.credentials")


async def create_credential(
    *,
    name: str,
    credential_type: str,
    username: str,
    encrypted_data: bytes,
    nonce: bytes,
    key_version: int = 1,
    passphrase_encrypted: bytes | None = None,
    passphrase_nonce: bytes | None = None,
    description: str | None = None,
    extra: dict | None = None,
    created_by_id: int | None = None,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    sql = """
        INSERT INTO credentials (
            name, type, encrypted_data, nonce, key_version,
            username, passphrase, description, extra, created_by_id
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10)
        RETURNING *
    """
    if connection is not None:
        return await connection.fetchrow(
            sql,
            name,
            credential_type,
            encrypted_data,
            nonce,
            key_version,
            username,
            passphrase_encrypted,
            description,
            extra or {},
            created_by_id,
        )
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            sql,
            name,
            credential_type,
            encrypted_data,
            nonce,
            key_version,
            username,
            passphrase_encrypted,
            description,
            extra or {},
            created_by_id,
        )


async def get_credential(credential_id: int) -> Any:
    pool = get_pool()
    sql = "SELECT * FROM credentials WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, credential_id)


async def update_credential_metadata(
    credential_id: int,
    *,
    name: str | None = None,
    username: str | None = None,
    description: str | None = None,
    connection: Any = None,
) -> Any:
    """更新凭证元数据（不涉及加密内容）。"""
    fields: list[tuple[str, Any]] = []
    if name is not None:
        fields.append(("name", name))
    if username is not None:
        fields.append(("username", username))
    if description is not None:
        fields.append(("description", description))
    if not fields:
        return await get_credential(credential_id)

    set_clause = ", ".join(f"{k} = ${i}" for i, (k, _) in enumerate(fields, start=1))
    set_clause += ", updated_at = NOW()"
    values = [v for _, v in fields] + [credential_id]
    pool = get_pool()
    sql = f"UPDATE credentials SET {set_clause} WHERE id = ${len(values)} AND deleted_at IS NULL RETURNING *"
    if connection is not None:
        return await connection.fetchrow(sql, *values)
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *values)


async def update_credential_secret(
    credential_id: int,
    encrypted_data: bytes,
    nonce: bytes,
    key_version: int = 1,
    passphrase_encrypted: bytes | None = None,
    passphrase_nonce: bytes | None = None,
    connection: Any = None,
) -> Any:
    """更新凭证加密内容（重新加密后替换）。"""
    pool = get_pool()
    sql = """
        UPDATE credentials SET
            encrypted_data = $1,
            nonce = $2,
            key_version = $3,
            passphrase = $4,
            updated_at = NOW()
        WHERE id = $5 AND deleted_at IS NULL
        RETURNING *
    """
    if connection is not None:
        return await connection.fetchrow(sql, encrypted_data, nonce, key_version, passphrase_encrypted, credential_id)
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, encrypted_data, nonce, key_version, passphrase_encrypted, credential_id)


async def soft_delete_credential(credential_id: int) -> bool:
    pool = get_pool()
    sql = "UPDATE credentials SET deleted_at = NOW() WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, credential_id)
        return result == "UPDATE 1"


async def list_credentials(
    *,
    credential_type: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = ["deleted_at IS NULL"]
    args: list[Any] = []

    if credential_type is not None:
        conditions.append(f"type = ${len(args) + 1}")
        args.append(credential_type)
    if search:
        like = f"%{search}%"
        conditions.append(f"(name ILIKE ${len(args) + 1} OR username ILIKE ${len(args) + 2})")
        args.extend([like, like])

    where = "WHERE " + " AND ".join(conditions)
    pool = get_pool()
    sql = f"""
        SELECT * FROM credentials {where}
        ORDER BY id ASC
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
    """
    args.extend([limit, offset])
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def count_assets_using_credential(credential_id: int) -> int:
    """有多少资产引用了该凭证（用于防止删除被使用的凭证）。"""
    pool = get_pool()
    sql = "SELECT COUNT(*) FROM assets WHERE credential_id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, credential_id) or 0)


async def get_first_credential_for_key_check() -> Any:
    """取一条可解密的活跃凭证用于启动时主密钥自检。

    跳过占位行（encrypted_data 为空），只读取解密所必需的字段，
    不返回用户名/明文等敏感信息。没有可用凭证时返回 None。
    """
    pool = get_pool()
    sql = """
        SELECT id, encrypted_data, nonce, key_version
        FROM credentials
        WHERE deleted_at IS NULL
          AND encrypted_data IS NOT NULL
          AND octet_length(encrypted_data) > 0
        ORDER BY id ASC
        LIMIT 1
    """
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql)
