"""Schema migrations.

Every change to a table goes through a migration in `tmap/migrations/versions`, so a
database that already holds loan files is upgraded in place, never rebuilt. The rules:

* `upgrade(engine)` brings any database to the latest schema. It is what the app, the
  worker and the scripts call on start-up (through `bootstrap.init_db`).
* A database made before migrations existed (tables present, no version recorded) is
  checked against the first migration's schema. If it matches it is stamped and then
  upgraded; if it does not, start-up stops with the differences listed, because guessing
  could lose data.
* `new_revision(message)` writes a migration from the difference between the models and
  the latest migration. Read and correct it before committing: renames show up as a drop
  plus an add, and data moves have to be written by hand.
* A test (`tests/test_migrations.py`) fails if the models and the migrations ever differ.
"""
from __future__ import annotations

import os
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from tmap.kernel.db import Base, UTCDateTime

LOCATION = Path(__file__).resolve().parent.parent / "migrations"
VERSION_TABLE = "alembic_version"


def _config(engine=None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(LOCATION))
    cfg.set_main_option("path_separator", "os")
    if engine is not None:
        cfg.attributes["engine"] = engine
    return cfg


def _load_models() -> None:
    """Import every pod so each table is registered on Base.metadata."""
    import importlib
    importlib.import_module("tmap.bootstrap")  # imports every pod


def _render_item(type_, obj, autogen_context):
    # The application's UTC column is a plain timestamp in the database; render it as one
    # so migrations do not import application code that may later move.
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime()"
    return False


def _compare_type(context, inspected_column, metadata_column, inspected_type, metadata_type):
    if isinstance(metadata_type, UTCDateTime):
        return not isinstance(inspected_type, sa.DateTime)
    return None  # default comparison


def _options(connection) -> dict:
    return dict(connection=connection, target_metadata=Base.metadata, render_item=_render_item,
                compare_type=_compare_type, render_as_batch=connection.dialect.name == "sqlite",
                version_table=VERSION_TABLE)


def configure_context(context) -> None:
    """Called from migrations/env.py."""
    _load_models()
    engine = context.config.attributes.get("engine")
    if engine is None:
        from tmap.kernel.db import make_engine
        engine = make_engine(os.environ.get("DATABASE_URL"))
    if context.is_offline_mode():
        context.configure(url=engine.url, target_metadata=Base.metadata, render_item=_render_item,
                          literal_binds=True, version_table=VERSION_TABLE)
        with context.begin_transaction():
            context.run_migrations()
        return
    connection = context.config.attributes.get("connection")
    if connection is not None:
        context.configure(**_options(connection))
        with context.begin_transaction():
            context.run_migrations()
        return
    with engine.connect() as connection:
        context.configure(**_options(connection))
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()


def head() -> str | None:
    return ScriptDirectory.from_config(_config()).get_current_head()


def current(engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn, opts={"version_table": VERSION_TABLE}).get_current_revision()


def differences(engine) -> list:
    """What differs between the live database and the models (empty when in step)."""
    _load_models()
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": _compare_type})
        return [d for d in compare_metadata(ctx, Base.metadata) if not _ignorable(d)]


def _ignorable(diff) -> bool:
    # The version table is Alembic's own.
    item = diff[0] if isinstance(diff, list) else diff
    return any(getattr(x, "name", None) == VERSION_TABLE for x in item if hasattr(x, "name"))


class SchemaMismatch(RuntimeError):
    pass


def upgrade(engine, revision: str = "head") -> None:
    _load_models()
    insp = sa.inspect(engine)
    tables = set(insp.get_table_names()) - {VERSION_TABLE}
    if tables and current(engine) is None:
        _adopt(engine)
    command.upgrade(_config(engine), revision)


def _adopt(engine) -> None:
    """A database built without migrations: find the version whose schema it matches exactly and stamp it.

    Newest first, so a database made from the current models is stamped at the head and one made from an older
    release at that release. A database that matches no version is refused: guessing could lose data.
    """
    script = ScriptDirectory.from_config(_config())
    have = _shape(engine)
    closest, closest_gap = None, None
    for rev in script.walk_revisions():  # head first
        scratch = sa.create_engine("sqlite://")
        command.upgrade(_config(scratch), rev.revision)
        want = _shape(scratch)
        scratch.dispose()
        if want == have:
            command.stamp(_config(engine), rev.revision)
            return
        gap = _gap(want, have)
        if closest_gap is None or len(gap) < len(closest_gap):
            closest, closest_gap = rev.revision, gap
    raise SchemaMismatch("this database was not made by a known version of the platform, so it will not be "
                         f"upgraded automatically. Closest version {closest} differs: " + "; ".join(closest_gap))


def _gap(want: dict[str, set[str]], have: dict[str, set[str]]) -> list[str]:
    out = []
    for table in sorted(set(want) | set(have)):
        w, h = want.get(table), have.get(table)
        if h is None:
            out.append(f"{table}: missing")
        elif w is None:
            out.append(f"{table}: not expected")
        elif w != h:
            parts = []
            if w - h:
                parts.append(f"missing {sorted(w - h)}")
            if h - w:
                parts.append(f"unexpected {sorted(h - w)}")
            out.append(f"{table}: " + ", ".join(parts))
    return out


def _shape(engine) -> dict[str, set[str]]:
    insp = sa.inspect(engine)
    return {t: {c["name"] for c in insp.get_columns(t)} for t in insp.get_table_names() if t != VERSION_TABLE}


def new_revision(message: str, engine=None) -> str:
    """Write a migration for whatever the models add beyond the latest migration."""
    _load_models()
    scratch = engine or sa.create_engine("sqlite://")
    command.upgrade(_config(scratch), "head")
    with scratch.connect() as conn:
        cfg = _config(scratch)
        cfg.attributes["connection"] = conn
        rev = command.revision(cfg, message=message, autogenerate=True)
    return getattr(rev, "path", str(rev))
