"""The migrations and the models must always describe the same schema."""
import pytest
import sqlalchemy as sa

from tmap import bootstrap
from tmap.kernel import migrate
from tmap.kernel.db import Base, make_session_factory


def file_engine(tmp_path, name="m.db"):
    return sa.create_engine(f"sqlite:///{tmp_path / name}")


def test_the_migrations_build_exactly_the_models(tmp_path):
    engine = file_engine(tmp_path)
    bootstrap.init_db(engine)
    assert migrate.current(engine) == migrate.head()
    diffs = migrate.differences(engine)
    assert diffs == [], ("A model changed without a migration. Run "
                         "`python -m scripts.new_migration \"what changed\"`, check the file, and commit it.\n"
                         + "\n".join(map(str, diffs)))


def test_upgrading_twice_changes_nothing_and_keeps_data(tmp_path):
    engine = file_engine(tmp_path)
    bootstrap.init_db(engine)
    with make_session_factory(engine)() as s:
        bootstrap.ensure_company(s, "keep", "Keep Me")
    bootstrap.init_db(engine)
    with engine.connect() as c:
        assert c.execute(sa.text("select name from companies where slug='keep'")).scalar() == "Keep Me"


def test_a_database_made_before_migrations_is_adopted(tmp_path):
    engine = file_engine(tmp_path)
    Base.metadata.create_all(engine)  # how databases were made before migrations existed
    with make_session_factory(engine)() as s:
        bootstrap.ensure_company(s, "old", "Old Data")
    assert migrate.current(engine) is None
    bootstrap.init_db(engine)
    assert migrate.current(engine) == migrate.head()
    with engine.connect() as c:
        assert c.execute(sa.text("select name from companies where slug='old'")).scalar() == "Old Data"


def test_a_database_from_an_older_release_is_stamped_there_and_upgraded(tmp_path):
    from alembic import command
    engine = file_engine(tmp_path)
    scratch_cfg = migrate._config(engine)
    command.upgrade(scratch_cfg, "0001_baseline")
    with engine.begin() as c:
        c.execute(sa.text("drop table alembic_version"))  # as if made before migrations, at the first release
    assert migrate.current(engine) is None
    bootstrap.init_db(engine)
    assert migrate.current(engine) == migrate.head() and migrate.differences(engine) == []


def test_an_unknown_database_is_refused_rather_than_guessed(tmp_path):
    engine = file_engine(tmp_path)
    with engine.begin() as c:
        c.execute(sa.text("create table companies (id integer primary key)"))
    with pytest.raises(migrate.SchemaMismatch) as err:
        bootstrap.init_db(engine)
    assert "companies" in str(err.value)


def test_every_migration_has_a_way_back(tmp_path):
    engine = file_engine(tmp_path)
    bootstrap.init_db(engine)
    from alembic import command
    command.downgrade(migrate._config(engine), "base")
    assert set(sa.inspect(engine).get_table_names()) <= {migrate.VERSION_TABLE}


def test_the_drift_check_notices_a_change(tmp_path):
    engine = file_engine(tmp_path)
    bootstrap.init_db(engine)
    with engine.begin() as c:
        c.execute(sa.text("alter table companies add column stray varchar(10)"))
    assert any("stray" in str(d) for d in migrate.differences(engine))
