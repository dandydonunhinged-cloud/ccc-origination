"""Field encryption for secrets and sensitive personal data.

The key comes from TMAP_SECRET_KEY (a Fernet key). TMAP_SECRET_KEY_OLD may hold
earlier keys, comma separated, so a key can be rotated without losing data.
"""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, MultiFernet


class KeyMissing(RuntimeError):
    pass


def _fernet() -> MultiFernet:
    key = os.environ.get("TMAP_SECRET_KEY")
    if not key:
        raise KeyMissing("TMAP_SECRET_KEY is not set; refusing to store sensitive data unencrypted")
    old = [k for k in os.environ.get("TMAP_SECRET_KEY_OLD", "").split(",") if k]
    return MultiFernet([Fernet(k) for k in [key, *old]])


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


def new_key() -> str:
    return Fernet.generate_key().decode()


def fingerprint(purpose: str, value: str) -> str:
    """A keyed one-way hash: detects whether a value changed without storing it. Derived from the
    current key, so after a key rotation stored fingerprints no longer match and must be re-taken."""
    import hashlib
    import hmac
    key = os.environ.get("TMAP_SECRET_KEY")
    if not key:
        raise KeyMissing("TMAP_SECRET_KEY is not set")
    sub = hmac.new(key.encode(), f"fingerprint:{purpose}".encode(), hashlib.sha256).digest()
    return hmac.new(sub, value.encode(), hashlib.sha256).hexdigest()
