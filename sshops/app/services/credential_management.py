"""Credential Service —— 凭证创建/更新/删除（不暴露明文）。"""

from __future__ import annotations

import logging
from typing import Any

from ..exceptions import InvalidArgumentException, NotFoundException
from ..repositories import audit_logs as audit_repo
from ..repositories import credentials as cred_repo
from .credential_service import (
    get_current_key_version,
    pack_credential,
)

logger = logging.getLogger("sshops.services.credentials")


async def create_credential(
    *,
    name: str,
    username: str,
    credential_type: str,
    secret_payload: str,  # password 或 private_key（明文，仅此处处理）
    passphrase: str | None = None,
    description: str | None = None,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """创建凭证。AES-256-GCM 加密后存储。"""
    # 先创建占位记录以拿到 ID（pack_credential 可以拿到 credential_id 后用 AAD）
    row = await cred_repo.create_credential(
        name=name,
        credential_type=credential_type,
        username=username,
        encrypted_data=b"",
        nonce=b"\x00" * 12,  # 占位
        created_by_id=user_id,
        key_version=get_current_key_version(),
        description=description,
    )
    cred_id = row["id"]

    # 加密
    pack = pack_credential(
        credential_type=credential_type,
        username=username,
        password=secret_payload if credential_type == "ssh_password" else None,
        private_key=secret_payload if credential_type == "ssh_private_key" else None,
        passphrase=passphrase,
        credential_id=cred_id,
        key_version=get_current_key_version(),
    )

    # 回填真实加密数据
    updated = await cred_repo.update_credential_secret(
        cred_id,
        encrypted_data=pack["encrypted_data"],
        nonce=pack["nonce"],
        key_version=pack["key_version"],
    )

    await audit_repo.log_event(
        action="credential.create",
        object_type="credential",
        object_id=str(cred_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"name": name, "type": credential_type, "username": username},
    )
    return updated


async def soft_delete_credential(
    credential_id: int,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> bool:
    """删除凭证。如果仍有资产引用，拒绝删除。"""
    cred = await cred_repo.get_credential(credential_id)
    if cred is None:
        raise NotFoundException("credential", credential_id)

    refs = await cred_repo.count_assets_using_credential(credential_id)
    if refs > 0:
        raise InvalidArgumentException(f"该凭证仍被 {refs} 台资产引用，请先解除关联再删除")

    ok = await cred_repo.soft_delete_credential(credential_id)
    if ok:
        await audit_repo.log_event(
            action="credential.delete",
            object_type="credential",
            object_id=str(credential_id),
            result="success",
            user_id=user_id,
            trace_id=trace_id,
        )
    return ok


async def rotate_credential_secret(
    credential_id: int,
    new_secret: str,
    passphrase: str | None = None,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """重新加密凭证的密钥部分（用于密码/私钥更新）。"""
    cred = await cred_repo.get_credential(credential_id)
    if cred is None:
        raise NotFoundException("credential", credential_id)

    pack = pack_credential(
        credential_type=cred["type"],
        username=cred["username"],
        password=new_secret if cred["type"] == "ssh_password" else None,
        private_key=new_secret if cred["type"] == "ssh_private_key" else None,
        passphrase=passphrase,
        credential_id=credential_id,
        key_version=cred["key_version"],
    )

    updated = await cred_repo.update_credential_secret(
        credential_id,
        encrypted_data=pack["encrypted_data"],
        nonce=pack["nonce"],
        key_version=pack["key_version"],
    )

    await audit_repo.log_event(
        action="credential.rotate_secret",
        object_type="credential",
        object_id=str(credential_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
    )
    return updated


async def get_credential_for_connector(credential_id: int) -> dict[str, Any]:
    """**Connector 层内部使用**：解密并返回可用明文数据。

    重要约束：
    - 本函数绝不明文返回给 API 客户端
    - 调用方（Connector）必须在内存中安全使用后立即释放
    - Service 层内部追踪，日志脱敏
    """
    cred = await cred_repo.get_credential(credential_id)
    if cred is None:
        raise NotFoundException("credential", credential_id)

    from ..exceptions import EncryptionException
    from .credential_service import unpack_credential

    try:
        payload = unpack_credential(
            cred["encrypted_data"],
            cred["nonce"],
            credential_id=credential_id,
            key_version=cred["key_version"],
        )
    except EncryptionException as exc:
        # 主密钥变更/数据损坏时给出可操作的提示，而不是 500 堆栈
        raise InvalidArgumentException(
            "凭证无法解密，可能是主密钥已更换或数据损坏，请重新录入该凭证的密码/私钥"
        ) from exc

    return {
        "credential_id": credential_id,
        "credential_type": cred["type"],
        "username": payload.get("username", ""),
        "password": payload.get("password"),
        "private_key": payload.get("private_key"),
        "passphrase": payload.get("passphrase"),
    }


async def verify_master_key_decryptability() -> tuple[bool, str | None]:
    """启动自检：用当前 MASTER_KEY 解密一条活跃凭证，验证密钥可用。

    背景：MASTER_KEY 配置错误（Base64 合法但内容变化）时进程能正常启动，
    直到用户真正连接主机才暴露"所有凭证无法解密"。这里在启动阶段主动探测，
    失败只降级 readiness，不阻断启动（数据库/调度器等仍然可用）。

    返回 (ok, reason)：
    - 无可解密凭证：视为通过（没有可验证对象）；
    - 解密失败：返回 (False, "master_key_decryption_failed")；
    - 查询凭证本身失败：视为跳过（数据库可用性由 readiness 独立检查），
      避免把 DB 瞬时故障误报为主密钥损坏。
    日志绝不输出明文、密文或 nonce。
    """
    try:
        row = await cred_repo.get_first_credential_for_key_check()
    except Exception:  # noqa: BLE001
        logger.warning("MASTER_KEY self-check skipped: failed to query credentials", exc_info=True)
        return True, None

    if row is None:
        logger.info("MASTER_KEY self-check skipped: no active credential to decrypt")
        return True, None

    from ..exceptions import EncryptionException
    from .credential_service import unpack_credential

    try:
        unpack_credential(
            row["encrypted_data"],
            row["nonce"],
            credential_id=int(row["id"]),
            key_version=int(row["key_version"]),
        )
    except EncryptionException:
        logger.error(
            "MASTER_KEY self-check FAILED: cannot decrypt credential id=%s; "
            "readiness will be degraded until the key is corrected",
            row["id"],
        )
        return False, "master_key_decryption_failed"
    except Exception:  # noqa: BLE001
        logger.error("MASTER_KEY self-check FAILED unexpectedly (credential id=%s)", row["id"], exc_info=True)
        return False, "master_key_selfcheck_error"

    logger.info("MASTER_KEY self-check passed (credential id=%s)", row["id"])
    return True, None
