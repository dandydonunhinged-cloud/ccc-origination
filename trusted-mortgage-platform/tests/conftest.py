from datetime import datetime, timezone

import pytest

from tmap import bootstrap
from tmap.kernel.db import make_engine, make_session_factory

T0 = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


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
