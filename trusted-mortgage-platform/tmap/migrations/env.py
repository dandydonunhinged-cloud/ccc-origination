"""Alembic environment. Run through `tmap.kernel.migrate`, not the alembic command line,
so the engine, metadata and type rendering are always the ones the application uses."""
from __future__ import annotations

from alembic import context

from tmap.kernel.migrate import configure_context

configure_context(context)
