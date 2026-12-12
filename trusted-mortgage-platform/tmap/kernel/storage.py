"""Private file storage with envelope encryption and signed, expiring links.

Each file gets its own random 256-bit key and is sealed with AES-GCM; that file key is itself
encrypted with the platform key (TMAP_SECRET_KEY, through kernel.crypto), so rotating the platform
key means re-wrapping small keys, never re-encrypting files. The stored name is random and says
nothing about the borrower. A SHA-256 of the plain bytes is kept to detect tampering and duplicates.

Backends, chosen by make_store() from TMAP_STORAGE: `local` (default; a directory, TMAP_STORAGE_DIR,
default ./storage) or `s3` (any S3-compatible bucket, see kernel/s3store.py). Both seal files with
the same code here, so the bucket only ever holds ciphertext. Each implements put, get, delete,
exists and stored.

Signed links let a browser fetch one file for a few minutes without a session cookie on that URL;
each link names the file, the person it was issued to and its expiry, and is HMAC-signed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tmap.kernel import crypto
from tmap.kernel.db import utcnow

MAX_BYTES = 25 * 1024 * 1024
LINK_TTL = timedelta(minutes=10)

# What we accept, recognised by the file's first bytes, never by its name.
_SIGNATURES = (
    (b"%PDF-", "application/pdf", ".pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"PK\x03\x04", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
)


class Rejected(ValueError):
    """The upload is refused; the message is safe to show."""


def sniff(data: bytes) -> tuple[str, str]:
    for magic, ctype, ext in _SIGNATURES:
        if data.startswith(magic):
            if ext == ".xlsx" and b"xl/" not in data[:4096] and b"[Content_Types].xml" not in data[:4096]:
                break
            return ctype, ext
    raise Rejected("Only PDF, JPEG, PNG and Excel files are accepted.")


def check_upload(data: bytes) -> tuple[str, str, str]:
    """Content type, extension and SHA-256 for an acceptable upload; Rejected otherwise."""
    if not data:
        raise Rejected("The file is empty.")
    if len(data) > MAX_BYTES:
        raise Rejected(f"Files must be {MAX_BYTES // (1024 * 1024)} MB or smaller.")
    ctype, ext = sniff(data)
    if ctype == "application/pdf":
        head = data[: 2 * 1024 * 1024]
        # Active content has no place in a loan document and is the usual carrier for malware.
        for marker in (b"/JavaScript", b"/JS ", b"/Launch", b"/EmbeddedFile"):
            if marker in head:
                raise Rejected("This PDF contains scripts or attachments. Please print it to a new PDF and upload that.")
    return ctype, ext, hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Stored:
    key: str          # random storage name
    wrapped_key: str  # the file key, encrypted with the platform key
    sha256: str
    size: int


def seal(data: bytes) -> tuple[bytes, str]:
    """(nonce + AES-GCM ciphertext, wrapped file key) for one file, under a fresh random key."""
    file_key = AESGCM.generate_key(bit_length=256)
    nonce = secrets.token_bytes(12)
    sealed = nonce + AESGCM(file_key).encrypt(nonce, data, None)
    return sealed, crypto.encrypt(base64.b64encode(file_key).decode())


def unseal(sealed: bytes, wrapped_key: str, sha256: str | None = None) -> bytes:
    file_key = base64.b64decode(crypto.decrypt(wrapped_key))
    data = AESGCM(file_key).decrypt(sealed[:12], sealed[12:], None)
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("stored file does not match its recorded hash")
    return data


def new_key() -> str:
    return secrets.token_hex(20)


class Store:
    """Shared put/get; a backend supplies _write/_read of the sealed bytes plus delete, exists, stored.

    _read raises FileNotFoundError when the object is not there."""

    def put(self, data: bytes) -> Stored:
        sealed, wrapped = seal(data)
        key = new_key()
        self._write(key, sealed)
        return Stored(key=key, wrapped_key=wrapped, sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    def get(self, key: str, wrapped_key: str, sha256: str | None = None) -> bytes:
        return unseal(self._read(key), wrapped_key, sha256)

    def _write(self, key: str, sealed: bytes) -> None:
        raise NotImplementedError

    def _read(self, key: str) -> bytes:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        raise NotImplementedError

    def stored(self) -> list[tuple[str, float]]:
        """(key, modified epoch seconds) of every stored file, for finding files no record points to."""
        raise NotImplementedError


class LocalStore(Store):
    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root or os.environ.get("TMAP_STORAGE_DIR", "storage"))

    def _path(self, key: str) -> Path:
        if not key.isalnum():
            raise ValueError("bad storage key")
        return self.root / key[:2] / key

    def _write(self, key: str, sealed: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(sealed)
        os.replace(tmp, path)

    def _read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def stored(self) -> list[tuple[str, float]]:
        if not self.root.is_dir():
            return []
        return [(f.name, f.stat().st_mtime) for f in self.root.glob("??/*")
                if f.is_file() and f.name.isalnum()]


class StorageConfigError(RuntimeError):
    """The storage settings are incomplete or unknown; raised at start-up, never mid-request."""


def make_store() -> Store:
    """The store chosen by TMAP_STORAGE: `local` (default) or `s3`."""
    kind = (os.environ.get("TMAP_STORAGE") or "local").strip().lower()
    if kind == "local":
        return LocalStore()
    if kind == "s3":
        from tmap.kernel.s3store import S3Store
        return S3Store.from_env()
    raise StorageConfigError(f"TMAP_STORAGE must be 'local' or 's3', not {kind!r}")


def rewrap(wrapped_key: str) -> str:
    """Re-encrypt a file key under the current platform key (after rotation)."""
    return crypto.encrypt(crypto.decrypt(wrapped_key))


# -- signed links -----------------------------------------------------------------------------
def _link_key() -> bytes:
    secret = os.environ.get("TMAP_SECRET_KEY")
    if not secret:
        raise crypto.KeyMissing("TMAP_SECRET_KEY is not set")
    return hmac.new(secret.encode(), b"tmap-signed-links-v1", hashlib.sha256).digest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign_link(document_id: int, user_id: int, now: datetime | None = None, ttl: timedelta = LINK_TTL) -> str:
    exp = int(((now or utcnow()) + ttl).timestamp())
    body = _b64(json.dumps({"d": document_id, "u": user_id, "e": exp}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_link_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def open_link(token: str, now: datetime | None = None) -> tuple[int, int]:
    """(document id, user id) for a valid, unexpired link; ValueError otherwise."""
    try:
        body, sig = token.split(".", 1)
        good = _b64(hmac.new(_link_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig.encode("utf-8", "replace"), good.encode()):
            raise ValueError
        claims = json.loads(_unb64(body))
        int(claims["d"]), int(claims["u"]), float(claims["e"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ValueError("invalid link") from None
    if (now or utcnow()).timestamp() >= claims["e"]:
        raise ValueError("link expired")
    return int(claims["d"]), int(claims["u"])
