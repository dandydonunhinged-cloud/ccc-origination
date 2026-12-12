import hashlib
import re
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from tmap.kernel import storage
from tmap.kernel.s3store import S3Error, S3Store, sign_v4
from tests.test_documents import STATEMENT

ENDPOINT = "https://s3.example.test"


class FakeS3:
    """In-memory bucket behind httpx.MockTransport; the first `fail` requests answer `fail_status`."""

    def __init__(self, page_size=1000, fail=0, fail_status=503):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.page_size, self.fail, self.fail_status = page_size, fail, fail_status
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.fail > 0:
            self.fail -= 1
            return httpx.Response(self.fail_status, content=b"<Error><Code>Slow</Code></Error>")
        assert "AWS4-HMAC-SHA256" in req.headers["authorization"]
        parts = urlsplit(str(req.url))
        segs = unquote(parts.path).lstrip("/").split("/", 1)
        assert segs[0] == "bkt"
        key = segs[1] if len(segs) > 1 else ""
        if req.method == "PUT":
            self.objects[key] = (req.content, "2026-12-01T10:00:00.000Z")
            return httpx.Response(200)
        if req.method == "GET" and not key:
            q = {k: v[0] for k, v in parse_qs(parts.query).items()}
            names = sorted(k for k in self.objects if k.startswith(q.get("prefix", "")))
            start = int(q["continuation-token"]) if "continuation-token" in q else 0
            page = names[start:start + self.page_size]
            more = start + self.page_size < len(names)
            body = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            body += f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
            if more:
                body += f"<NextContinuationToken>{start + self.page_size}</NextContinuationToken>"
            for k in page:
                body += f"<Contents><Key>{k}</Key><LastModified>{self.objects[k][1]}</LastModified></Contents>"
            return httpx.Response(200, content=(body + "</ListBucketResult>").encode())
        if key not in self.objects:
            return httpx.Response(404, content=b"<Error><Code>NoSuchKey</Code></Error>")
        data = self.objects[key][0]
        if req.method == "GET":
            return httpx.Response(200, content=data)
        if req.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data))})
        if req.method == "DELETE":
            del self.objects[key]
            return httpx.Response(204)
        return httpx.Response(405)


def make(fake=None, **kw):
    fake = fake or FakeS3()
    store = S3Store(endpoint=ENDPOINT, bucket="bkt", access_key="AK", secret_key="SK",
                    transport=httpx.MockTransport(fake), sleep=lambda s: None, **kw)
    return store, fake


def test_sigv4_matches_the_published_aws_example():
    out = sign_v4(method="GET", host="examplebucket.s3.amazonaws.com", path="/test.txt",
                  headers={"Range": "bytes=0-9"}, payload_hash=hashlib.sha256(b"").hexdigest(),
                  access_key="AKIAIOSFODNN7EXAMPLE", secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                  region="us-east-1", amz_date="20130524T000000Z")
    assert out["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


def test_round_trip_stores_only_ciphertext():
    store, fake = make()
    s = store.put(STATEMENT)
    body = fake.objects["documents/" + s.key][0]
    assert body != STATEMENT and b"Pat Example" not in body and b"%PDF" not in body
    assert store.get(s.key, s.wrapped_key, s.sha256) == STATEMENT
    assert store.exists(s.key)
    store.delete(s.key)
    assert not store.exists(s.key)


def test_tampering_and_wrong_hash_are_detected():
    store, fake = make()
    s = store.put(STATEMENT)
    with pytest.raises(ValueError):
        store.get(s.key, s.wrapped_key, "0" * 64)
    k = "documents/" + s.key
    blob = bytearray(fake.objects[k][0])
    blob[20] ^= 1
    fake.objects[k] = (bytes(blob), fake.objects[k][1])
    with pytest.raises(Exception):
        store.get(s.key, s.wrapped_key, s.sha256)


def test_missing_object_raises_what_the_local_store_raises(tmp_path):
    store, _ = make()
    local = storage.LocalStore(tmp_path / "x")
    with pytest.raises(FileNotFoundError):
        local.get("ab" * 20, "x")
    with pytest.raises(FileNotFoundError):
        store.get("ab" * 20, "x")
    store.delete("ab" * 20)  # deleting what is not there is fine


def test_sse_header_only_when_enabled():
    store, fake = make()
    store.put(b"x")
    assert "x-amz-server-side-encryption" not in fake.requests[-1].headers
    store, fake = make(sse=True)
    store.put(b"x")
    assert fake.requests[-1].headers["x-amz-server-side-encryption"] == "AES256"


def test_stored_paginates_under_the_prefix():
    store, fake = make(FakeS3(page_size=2))
    keys = {store.put(bytes([i])).key for i in range(5)}
    fake.objects["other/zzz"] = (b"", "2026-12-01T10:00:00.000Z")
    got = store.stored()
    assert {k for k, _ in got} == keys
    assert all(abs(t - 1796119200) < 1 for _, t in got)
    assert sum(1 for r in fake.requests if r.method == "GET") == 3


def test_server_errors_are_retried_then_succeed():
    store, fake = make(FakeS3(fail=2))
    s = store.put(b"hello")
    assert len(fake.requests) == 3 and s.key


def test_persistent_server_errors_give_up():
    store, fake = make(FakeS3(fail=99))
    with pytest.raises(S3Error):
        store.put(b"hello")
    assert len(fake.requests) == 4


def test_client_errors_are_not_retried():
    store, fake = make(FakeS3(fail=5, fail_status=403))
    with pytest.raises(S3Error):
        store.put(b"hello")
    assert len(fake.requests) == 1


def test_connection_errors_are_retried():
    calls = []

    def flaky(req):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200)

    store = S3Store(endpoint=ENDPOINT, bucket="bkt", access_key="AK", secret_key="SK",
                    transport=httpx.MockTransport(flaky), sleep=lambda s: None)
    store.put(b"x")
    assert len(calls) == 3


def test_factory_defaults_to_local_and_picks_s3(monkeypatch):
    monkeypatch.delenv("TMAP_STORAGE", raising=False)
    assert isinstance(storage.make_store(), storage.LocalStore)
    monkeypatch.setenv("TMAP_STORAGE", "s3")
    for n in ("ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
        monkeypatch.delenv("TMAP_S3_" + n, raising=False)
    with pytest.raises(storage.StorageConfigError) as e:
        storage.make_store()
    assert "TMAP_S3_BUCKET" in str(e.value) and "TMAP_S3_SECRET_ACCESS_KEY" in str(e.value)
    monkeypatch.setenv("TMAP_S3_ENDPOINT", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setenv("TMAP_S3_BUCKET", "b")
    monkeypatch.setenv("TMAP_S3_ACCESS_KEY_ID", "a")
    monkeypatch.setenv("TMAP_S3_SECRET_ACCESS_KEY", "s")
    s = storage.make_store()
    assert isinstance(s, S3Store) and s.region == "auto" and s.prefix == "documents/"
    monkeypatch.setenv("TMAP_STORAGE", "nope")
    with pytest.raises(storage.StorageConfigError):
        storage.make_store()


def test_documents_pod_works_on_s3(registry, session, company):
    from tests.test_documents import docs_pod
    store, fake = make()
    pod = docs_pod(registry)
    pod._store = store
    assert pod.store is store
    s = pod.store.put(STATEMENT)
    assert pod.store.get(s.key, s.wrapped_key, s.sha256) == STATEMENT
    assert re.fullmatch(r"documents/[0-9a-f]{40}", next(iter(fake.objects)))


def test_migrate_copies_once_and_is_idempotent(tmp_path):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "migrate_storage", Path(__file__).resolve().parent.parent / "scripts" / "migrate_storage.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    local = storage.LocalStore(tmp_path / "loc")
    puts = [local.put(STATEMENT + bytes([i])) for i in range(3)]
    remote, fake = make()
    assert mod.migrate(local, remote, dry_run=True) == {"found": 3, "copied": 3, "skipped": 0, "failed": 0}
    assert not fake.objects
    assert mod.migrate(local, remote) == {"found": 3, "copied": 3, "skipped": 0, "failed": 0}
    assert mod.migrate(local, remote) == {"found": 3, "copied": 0, "skipped": 3, "failed": 0}
    for p in puts:  # same keys, same wrapped keys: the database rows keep working
        assert remote.get(p.key, p.wrapped_key, p.sha256) == local.get(p.key, p.wrapped_key, p.sha256)
