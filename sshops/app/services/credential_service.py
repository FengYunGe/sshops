"""凭证加密服务 —— AES-256-GCM。

加密流：
    plaintext → AES-GCM-Encrypt(key, nonce, plaintext, aad) → ciphertext

nonce: 12 字节随机（GCM 要求）
key:  32 字节 MASTER_KEY（Base64 解码后）
aad:  可选关联数据（如 credential_id + key_version，用于完整性校验）

密钥版本化：credentials.key_version 字段标记使用哪个版本的密钥加密。
轮换时只需要重新加密所有凭证，旧密钥可以安全丢弃。

安全约束：
- MASTER_KEY 启动时严格校验：必须恰好 32 字节 Base64 解码
- 解密仅在 Connector 层 SSH 建立时进行，绝不明文入库/日志/返回 API
- 所有操作失败抛 EncryptionException（不泄露明文或细节）
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import get_settings
from ..exceptions import EncryptionException

logger = logging.getLogger("sshops.services.credentials")


# ---------------------------------------------------------------------------
# 加密/解密
# ---------------------------------------------------------------------------


def encrypt(plaintext: str, *, aad: bytes | None = None, key_version: int = 1) -> tuple[bytes, bytes]:
    """AES-256-GCM 加密。返回 (ciphertext, nonce)。

    ciphertext = AES-GCM-Encrypt(key, nonce, plaintext_bytes, aad)
    nonce      = 12 字节随机

    key_version 当前仅支持 1；保留参数以支持未来轮换。
    """
    try:
        settings = get_settings()
        key = settings.master_key  # 32 字节
        nonce = secrets.token_bytes(12)
        aesgcm = AESGCM(key)
        ct = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return ct, nonce
    except EncryptionException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Encryption failed")
        raise EncryptionException("凭证加密失败") from exc


def decrypt(
    ciphertext: bytes,
    nonce: bytes,
    *,
    aad: bytes | None = None,
    key_version: int = 1,
) -> str:
    """AES-256-GCM 解密。

    - GCM 内置完整性校验：nonce/ciphertext/aad 任一被篡改都会抛 cryptography.exceptions.InvalidTag
    - 解密失败统一转为 EncryptionException，调用方不应区分具体失败原因
    """
    try:
        settings = get_settings()
        key = settings.master_key
        aesgcm = AESGCM(key)
        plaintext_bytes = aesgcm.decrypt(nonce, ciphertext, aad)
        return plaintext_bytes.decode("utf-8")
    except ValueError as exc:
        # InvalidTag / 密钥不匹配 / nonce 错误等
        logger.warning("Decryption failed (integrity check): %s", exc)
        raise EncryptionException("凭证解密失败（完整性校验未通过）") from exc
    except EncryptionException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Decryption failed")
        raise EncryptionException("凭证解密失败") from exc


# ---------------------------------------------------------------------------
# AAD 构造
# ---------------------------------------------------------------------------


def build_aad(credential_id: int, key_version: int) -> bytes:
    """构造关联认证数据：credential_id + key_version。

    解密时必须传入相同 AAD，GCM 会验证一致性。
    """
    return f"credential:{credential_id}:v{key_version}".encode()


# ---------------------------------------------------------------------------
# 辅助：凭证打包/解包
# ---------------------------------------------------------------------------


def pack_credential(
    *,
    credential_type: str,
    username: str,
    password: str | None = None,
    private_key: str | None = None,
    passphrase: str | None = None,
    credential_id: int | None = None,
    key_version: int = 1,
) -> dict[str, Any]:
    """将凭证字段组合为 JSON-ready 结构，加密后存储。

    加密存储格式（encrypted_data BYTEA）:
    - password 类型: {"username": ..., "password": ...}
    - private_key 类型: {"username": ..., "private_key": ..., "passphrase": ... (可选)}
    """
    import json

    payload: dict[str, Any]
    if credential_type == "ssh_password":
        if not password:
            raise EncryptionException("SSH 密码凭证必须提供密码")
        payload = {"username": username, "password": password}
    elif credential_type == "ssh_private_key":
        if not private_key:
            raise EncryptionException("SSH 私钥凭证必须提供私钥")
        payload = {"username": username, "private_key": private_key}
        if passphrase:
            payload["passphrase"] = passphrase
    else:
        raise EncryptionException(f"未知的凭证类型：{credential_type}")

    plaintext = json.dumps(payload)
    aad = build_aad(credential_id or 0, key_version) if credential_id else None
    ciphertext, nonce = encrypt(plaintext, aad=aad, key_version=key_version)
    return {"encrypted_data": ciphertext, "nonce": nonce, "key_version": key_version}


def unpack_credential(
    encrypted_data: bytes,
    nonce: bytes,
    *,
    credential_id: int | None = None,
    key_version: int = 1,
) -> dict[str, Any]:
    """解密凭证。返回原始 payload dict（包含敏感明文！）。

    调用方必须在使用完后立即释放引用；本函数不负责日志脱敏——这是调用方责任。
    """
    import json

    aad = build_aad(credential_id, key_version) if credential_id else None
    plaintext = decrypt(encrypted_data, nonce, aad=aad, key_version=key_version)
    result: dict[str, Any] = json.loads(plaintext)
    return result


# ---------------------------------------------------------------------------
# 密钥轮换
# ---------------------------------------------------------------------------


def get_current_key_version() -> int:
    """当前 MASTER_KEY 的版本号。

    版本号暂固定为 1；轮换时需要显式切换后重新加密所有凭证。
    """
    return 1
