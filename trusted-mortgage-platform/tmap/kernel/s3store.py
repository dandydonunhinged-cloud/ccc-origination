"""S3-compatible object store for borrower documents (AWS S3, Cloudflare R2, Backblaze B2, MinIO).

Same interface and same envelope encryption as LocalStore (the sealing code is shared in
kernel.storage): files are encrypted before upload, so the bucket only ever holds ciphertext.
Requests are signed with AWS Signature V4, written here over httpx; there is no cloud SDK.
Path-style addressing (endpoint/bucket/key) works on every service above.

Retries: connection errors and 5xx responses are retried a few times with backoff; 4xx never are.
Keys and object contents are never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import httpx

from tmap.kernel.storage import Store, StorageConfigError

log = logging.getLogger("tmap.s3")

ALGORITHM = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
ATTEMPTS = 4
BACKOFF = 0.25
TIMEOUT = httpx.Timeout(10.0, read=60.0)


class S3Error(RuntimeError):
    """The object store refused a request. The message carries the status and S3 error code only."""


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _enc(s: str, keep_slash: bool = False) -> str:
    return quote(s, safe="/-_.~" if keep_slash else "-_.~")


def sign_v4(*, method: str, host: str, path: str, query: dict[str, str] | None = None,
            headers: dict[str, str] | None = None, payload_hash: str = EMPTY_SHA256,
            access_key: str, secret_key: str, region: str, service: str = "s3",
            amz_date: str) -> dict[str, str]:
    """Headers (including Authorization) for one request. `path` is the unencoded absolute path.

    host, x-amz-content-sha256 and x-amz-date are always signed, along with any `headers` given."""
    query = query or {}
    hdrs = {k.lower(): " ".join(str(v).split()) for k, v in (headers or {}).items()}
    hdrs["host"] = host
    hdrs["x-amz-date"] = amz_date
    hdrs["x-amz-content-sha256"] = payload_hash
    names = sorted(hdrs)
    canonical = "\n".join([
        method,
        _enc(path, keep_slash=True),
        "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query.items())),
        "".join(f"{n}:{hdrs[n]}\n" for n in names),
        ";".join(names),
        payload_hash,
    ])
    day = amz_date[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    out = dict(hdrs)
    out["authorization"] = (f"{ALGORITHM} Credential={access_key}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return out


_REQUIRED = ("TMAP_S3_ENDPOINT", "TMAP_S3_BUCKET", "TMAP_S3_ACCESS_KEY_ID", "TMAP_S3_SECRET_ACCESS_KEY")


class S3Store(Store):
    def __init__(self, *, endpoint: str, bucket: str, access_key: str, secret_key: str,
                 region: str | None = None, prefix: str = "documents/", sse: bool = False,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        u = urlsplit(endpoint.strip().rstrip("/"))
        if u.scheme not in ("http", "https") or not u.netloc:
            raise StorageConfigError("TMAP_S3_ENDPOINT must be a full URL such as https://s3.us-east-1.amazonaws.com")
        self._base = f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}"
        self._host, self._base_path = u.netloc, u.path.rstrip("/")
        self.bucket, self.sse = bucket, sse
        self.prefix = prefix.lstrip("/")
        if self.prefix and not self.prefix.endswith("/"):
            self.prefix += "/"
        self.region = region or ("auto" if "r2.cloudflarestorage.com" in u.netloc else "us-east-1")
        self._access, self._secret = access_key, secret_key
        self._client = httpx.Client(transport=transport, timeout=TIMEOUT)
        self._sleep = sleep

    @classmethod
    def from_env(cls, **kw) -> "S3Store":
        env = os.environ
        missing = [n for n in _REQUIRED if not (env.get(n) or "").strip()]
        if missing:
            raise StorageConfigError("TMAP_STORAGE=s3 needs these settings: " + ", ".join(missing))
        return cls(endpoint=env["TMAP_S3_ENDPOINT"], bucket=env["TMAP_S3_BUCKET"].strip(),
                   access_key=env["TMAP_S3_ACCESS_KEY_ID"].strip(),
                   secret_key=env["TMAP_S3_SECRET_ACCESS_KEY"].strip(),
                   region=(env.get("TMAP_S3_REGION") or "").strip() or None,
                   prefix=env.get("TMAP_S3_PREFIX", "documents/"),
                   sse=env.get("TMAP_S3_SSE", "") == "1", **kw)

    # -- plumbing ------------------------------------------------------------------------------
    def _object(self, key: str) -> str:
        if not key.isalnum():
            raise ValueError("bad storage key")
        return self.prefix + key

    def _request(self, method: str, key: str | None = None, *, query: dict[str, str] | None = None,
                 body: bytes = b"", headers: dict[str, str] | None = None) -> httpx.Response:
        path = f"{self._base_path}/{self.bucket}" + (f"/{key}" if key is not None else "")
        url = self._base + path[len(self._base_path):]
        if query:
            url += "?" + "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query.items()))
        payload_hash = hashlib.sha256(body).hexdigest()
        last: Exception | None = None
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(BACKOFF * 2 ** (attempt - 1))
            amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            signed = sign_v4(method=method, host=self._host, path=path, query=query, headers=headers,
                             payload_hash=payload_hash, access_key=self._access, secret_key=self._secret,
                             region=self.region, amz_date=amz_date)
            try:
                resp = self._client.request(method, url, headers=signed, content=body or None)
            except httpx.TransportError as exc:
                last = S3Error(f"{method} failed: {type(exc).__name__}")
                log.warning("s3 %s connection error (attempt %d)", method, attempt + 1)
                continue
            if resp.status_code >= 500:
                last = S3Error(f"{method} failed: HTTP {resp.status_code}")
                log.warning("s3 %s HTTP %d (attempt %d)", method, resp.status_code, attempt + 1)
                continue
            return resp
        raise last or S3Error(f"{method} failed")

    @staticmethod
    def _fail(resp: httpx.Response, what: str) -> S3Error:
        code = ""
        try:
            code = ElementTree.fromstring(resp.content).findtext("Code") or ""
        except ElementTree.ParseError:
            pass
        return S3Error(f"{what} refused: HTTP {resp.status_code} {code}".strip())

    # -- Store interface -----------------------------------------------------------------------
    def _write(self, key: str, sealed: bytes) -> None:
        headers = {"content-type": "application/octet-stream"}
        if self.sse:
            headers["x-amz-server-side-encryption"] = "AES256"
        resp = self._request("PUT", self._object(key), body=sealed, headers=headers)
        if resp.status_code not in (200, 201, 204):
            raise self._fail(resp, "upload")

    def _read(self, key: str) -> bytes:
        resp = self._request("GET", self._object(key))
        if resp.status_code == 404:
            raise FileNotFoundError(key)
        if resp.status_code != 200:
            raise self._fail(resp, "download")
        return resp.content

    def delete(self, key: str) -> None:
        resp = self._request("DELETE", self._object(key))
        if resp.status_code not in (200, 204, 404):
            raise self._fail(resp, "delete")

    def size(self, key: str) -> int | None:
        """Stored (sealed) size in bytes, or None when the object does not exist."""
        resp = self._request("HEAD", self._object(key))
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise self._fail(resp, "head")
        return int(resp.headers.get("content-length", "0"))

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def stored(self) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        token = None
        while True:
            query = {"list-type": "2", "prefix": self.prefix}
            if token:
                query["continuation-token"] = token
            resp = self._request("GET", None, query=query)
            if resp.status_code != 200:
                raise self._fail(resp, "list")
            root = ElementTree.fromstring(resp.content)
            for el in root.iter():
                if el.tag.rsplit("}", 1)[-1] != "Contents":
                    continue
                f = {c.tag.rsplit("}", 1)[-1]: (c.text or "") for c in el}
                name = f.get("Key", "")[len(self.prefix):]
                if name.isalnum() and f.get("LastModified"):
                    when = datetime.fromisoformat(f["LastModified"].replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    out.append((name, when.timestamp()))
            truncated = next((e.text for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "IsTruncated"), "false")
            token = next((e.text for e in root.iter()
                          if e.tag.rsplit("}", 1)[-1] == "NextContinuationToken"), None)
            if (truncated or "").lower() != "true" or not token:
                return out
