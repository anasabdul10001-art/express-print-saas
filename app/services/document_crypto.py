"""Encryption at rest for uploaded purchase-invoice documents.

New receipt files are Fernet-encrypted (AES-128-CBC + HMAC, from the
``cryptography`` package already in requirements) with the platform's
TOKEN_ENCRYPTION_KEY before they reach the database, so a database dump alone
does not reveal the documents. Files stored before this existed have no
prefix and are read back unchanged. This is application-level encryption with
a server-held key - it is not end-to-end encryption: the platform can decrypt
a merchant's documents to show/export them to that merchant.
"""

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

PREFIX = b"NDENC1:"


class EncryptionNotConfigured(RuntimeError):
    pass


def _fernet() -> Fernet:
    if not settings.token_encryption_key:
        raise EncryptionNotConfigured(
            "Die Dokument-Verschlüsselung ist nicht eingerichtet (TOKEN_ENCRYPTION_KEY).")
    return Fernet(settings.token_encryption_key.encode())


def encrypt(data: bytes) -> bytes:
    return PREFIX + _fernet().encrypt(data)


def decrypt(data: bytes) -> bytes:
    if not data.startswith(PREFIX):
        return data  # stored before encryption existed
    try:
        return _fernet().decrypt(data[len(PREFIX):])
    except InvalidToken as exc:
        raise EncryptionNotConfigured("Das Dokument konnte nicht entschlüsselt werden.") from exc
