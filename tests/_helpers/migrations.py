"""Scratch databases for tests pinned to an earlier Alembic revision."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.engine import Engine

from omnigent.db.utils import _build_alembic_config


@contextmanager
def scratch_migration_engine(
    sqlite_path: Path, revision: str, *, root_uri: str | None
) -> Iterator[Engine]:
    """Create, migrate and dispose an uncached SQLite, PostgreSQL or MySQL database."""
    admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT") if root_uri else None
    uri = f"sqlite:///{sqlite_path}"
    name = f"migration_{uuid4().hex}"
    engine = None
    database_created = False
    try:
        if admin is not None:
            quoted = admin.dialect.identifier_preparer.quote(name)
            with admin.connect() as conn:
                conn.execute(sa.text(f"CREATE DATABASE {quoted}"))
            database_created = True
            uri = admin.url.set(database=name).render_as_string(hide_password=False)
        engine = sa.create_engine(uri)
        command.upgrade(_build_alembic_config(uri), revision)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if admin is not None:
            try:
                if database_created:
                    with admin.connect() as conn:
                        conn.execute(sa.text(f"DROP DATABASE {quoted}"))
            finally:
                admin.dispose()


# Local revisions form a branch merged into upstream history. Downgrading an
# upstream revision leaves this head stamped beside it.
LOCAL_BRANCH_HEAD = "zf6a7b8c9d0e"
UPSTREAM_VERSION_ROWS = f"version_num != '{LOCAL_BRANCH_HEAD}'"
UPSTREAM_VERSION_QUERY = f"SELECT version_num FROM alembic_version WHERE {UPSTREAM_VERSION_ROWS}"


def upstream_db_revision(engine: Engine) -> str | tuple[str, ...] | None:
    """Return the stamped revision without the local branch head."""
    from omnigent.db.utils import _get_current_db_revision

    revision = _get_current_db_revision(engine)
    if not isinstance(revision, tuple):
        return revision
    rest = tuple(head for head in revision if head != LOCAL_BRANCH_HEAD)
    return rest[0] if len(rest) == 1 else rest
