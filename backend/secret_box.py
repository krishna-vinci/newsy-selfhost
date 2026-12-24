"""Encryption for secrets stored in the database (AI keys, IMAP passwords)."""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from backend.config import Config


class SecretDecryptError(Exception):
    """The secret was encrypted under a different AUTH_SECRET_KEY."""


def _fernet() -> Fernet:
    digest = hashlib.sha256(b"newsy-secret-box:" + Config.AUTH_SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise SecretDecryptError("Stored secret cannot be decrypted") from e
