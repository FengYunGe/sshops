"""凭证 AES-256-GCM 加密/解密的单元测试（不依赖数据库）。"""

from __future__ import annotations

import pytest

from app.exceptions import EncryptionException
from app.services import credential_service


def test_encrypt_decrypt_roundtrip_with_aad() -> None:
    plaintext = "s3cr3t-p@ssw0rd"
    aad = credential_service.build_aad(42, 1)
    ciphertext, nonce = credential_service.encrypt(plaintext, aad=aad, key_version=1)

    assert ciphertext != plaintext.encode()
    assert len(nonce) == 12
    assert credential_service.decrypt(ciphertext, nonce, aad=aad, key_version=1) == plaintext


def test_decrypt_with_wrong_aad_fails() -> None:
    ciphertext, nonce = credential_service.encrypt("hello", aad=credential_service.build_aad(1, 1))
    with pytest.raises(EncryptionException):
        credential_service.decrypt(ciphertext, nonce, aad=credential_service.build_aad(2, 1))


def test_tampered_ciphertext_fails_integrity_check() -> None:
    ciphertext, nonce = credential_service.encrypt("hello")
    tampered = bytes([ciphertext[0] ^ 0xFF]) + ciphertext[1:]
    with pytest.raises(EncryptionException):
        credential_service.decrypt(tampered, nonce)


def test_tampered_nonce_fails_integrity_check() -> None:
    ciphertext, nonce = credential_service.encrypt("hello")
    tampered_nonce = bytes([nonce[0] ^ 0xFF]) + nonce[1:]
    with pytest.raises(EncryptionException):
        credential_service.decrypt(ciphertext, tampered_nonce)


def test_pack_unpack_password_credential() -> None:
    packed = credential_service.pack_credential(
        credential_type="ssh_password",
        username="root",
        password="p@ss",
        credential_id=7,
    )
    assert packed["key_version"] == 1
    assert packed["encrypted_data"] != b"p@ss"

    unpacked = credential_service.unpack_credential(
        packed["encrypted_data"],
        packed["nonce"],
        credential_id=7,
        key_version=packed["key_version"],
    )
    assert unpacked == {"username": "root", "password": "p@ss"}


def test_pack_unpack_private_key_credential_with_passphrase() -> None:
    packed = credential_service.pack_credential(
        credential_type="ssh_private_key",
        username="ops",
        private_key="-----BEGIN KEY-----\nabc\n-----END KEY-----",
        passphrase="pp",
        credential_id=9,
    )
    unpacked = credential_service.unpack_credential(
        packed["encrypted_data"],
        packed["nonce"],
        credential_id=9,
        key_version=packed["key_version"],
    )
    assert unpacked["username"] == "ops"
    assert unpacked["passphrase"] == "pp"
    assert "BEGIN KEY" in unpacked["private_key"]


def test_pack_requires_secret_material() -> None:
    with pytest.raises(EncryptionException):
        credential_service.pack_credential(credential_type="ssh_password", username="root")
    with pytest.raises(EncryptionException):
        credential_service.pack_credential(credential_type="ssh_private_key", username="root")
    with pytest.raises(EncryptionException):
        credential_service.pack_credential(credential_type="unknown", username="root", password="x")


def test_current_key_version() -> None:
    assert credential_service.get_current_key_version() == 1
