from datetime import datetime, timezone

import pytest

from tmap import bootstrap
from tmap.kernel import crypto
from tmap.kernel.db import freeze_clock, make_engine, make_session_factory

T0 = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def frozen_clock():
    """Records made without an explicit time get T0, so no test depends on today's date."""
    freeze_clock(T0)
    yield
    freeze_clock(None)


@pytest.fixture
def factory():
    engine = make_engine("sqlite://")
    bootstrap.init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def registry():
    return bootstrap.build_registry()


@pytest.fixture
def session(factory):
    with factory() as s:
        yield s


@pytest.fixture
def company(session):
    return bootstrap.ensure_company(session)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    """Every test gets its own encryption key and document store, and cheap password hashing."""
    from tmap.pods.access import pod as access_pod
    monkeypatch.setenv("TMAP_SECRET_KEY", crypto.new_key())
    monkeypatch.setenv("TMAP_STORAGE_DIR", str(tmp_path / "store"))
    monkeypatch.setitem(access_pod.SCRYPT, "n", 2**10)


# Signed-in staff for the screen tests.
@pytest.fixture
def owner(session, company, registry):
    from .test_underwriting_screens import make_user
    return make_user(session, company, registry, "owner@example.com")


@pytest.fixture
def viewer(session, company, registry):
    from .test_underwriting_screens import make_user
    return make_user(session, company, registry, "viewer@example.com", "viewer")


@pytest.fixture
def client(factory, registry):
    from .test_admin_screens import new_client
    return new_client(factory, registry)


@pytest.fixture
def signed_in(client, owner):
    from .test_admin_screens import login
    login(client, owner)
    return client
