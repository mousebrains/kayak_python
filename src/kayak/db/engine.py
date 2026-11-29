"""SQLAlchemy engine and session factory.

**Split mode** (separation C, ``docs/PLAN_db_split_web_readonly.md``): when
``EDITOR_DATABASE_URL`` is set, the editor tables (``models.EDITOR_TABLES``) live
in their own database, and every session from :func:`get_session` routes them
there through per-table binds, so the editor code needs no changes. Unset, both
groups share ``DATABASE_URL``, as before.
"""

from typing import Any

from sqlalchemy import Connection, Engine, Table, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from kayak.config import DATABASE_URL, get_config
from kayak.db.models import EDITOR_TABLES, Base

_engine: Engine | None = None
_editor_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def split_tables() -> tuple[list[Table], list[Table]]:
    """``(river tables, editor tables)`` of the schema."""
    tables = Base.metadata.sorted_tables
    return (
        [t for t in tables if t.name not in EDITOR_TABLES],
        [t for t in tables if t.name in EDITOR_TABLES],
    )


def editor_binds(editor: Engine | Connection) -> dict[Any, Engine | Connection]:
    """Session ``binds`` that send every editor table to *editor*."""
    return {table: editor for table in split_tables()[1]}


def _set_sqlite_pragma(dbapi_conn: object, _connection_record: object) -> None:
    """Set SQLite PRAGMAs on each new connection.

    mmap_size + cache_size are sized for the 2 GB Hetzner CPX11:
      - mmap_size=128MB: virtual memory only (OS pages in what's touched),
        comfortably covers a ~150 MB DB plus indexes without RSS pressure.
      - cache_size=-16000 (16 MB): page cache per connection. Pipeline runs
        ~5-10 short-lived sessions concurrently, so worst-case RSS from this
        is ~160 MB — acceptable on the 2 GB box; a 4 GB swap file
        (deploy/SETUP.md §15) absorbs transient spikes.
    """
    cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA mmap_size=134217728")
    cursor.execute("PRAGMA cache_size=-16000")
    cursor.close()


def _new_engine(db_url: str) -> Engine:
    connect_args = {}
    if db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    engine = create_engine(db_url, connect_args=connect_args, echo=False)
    if db_url.startswith("sqlite"):
        event.listen(engine, "connect", _set_sqlite_pragma)
    return engine


def get_engine(url: str | None = None) -> Engine:
    """Return the singleton engine, creating it on first call.

    When ``url`` is supplied, the prior engine (if any) is disposed before the
    new one is built — otherwise every ``get_engine(url=…)`` call would orphan
    its connection pool. The cached session factory is also invalidated so the
    next ``get_session_factory()`` call binds to the new engine instead of the
    disposed one.
    """
    global _engine, _session_factory
    if _engine is None or url is not None:
        if _engine is not None and url is not None:
            _engine.dispose()
            _session_factory = None
        _engine = _new_engine(url or DATABASE_URL)
    return _engine


def get_editor_engine() -> Engine | None:
    """The editor database's engine in split mode, or ``None`` when unset."""
    global _editor_engine
    url = get_config().editor_database_url
    if url is None:
        return None
    if _editor_engine is None:
        _editor_engine = _new_engine(url)
    return _editor_engine


def get_session_factory(url: str | None = None) -> sessionmaker[Session]:
    """Return a sessionmaker bound to the current engine.

    Invariant: the returned factory is always bound to the engine that
    ``get_engine()`` would currently return — never to a disposed engine.
    """
    global _session_factory
    if _session_factory is None or url is not None:
        editor = get_editor_engine()
        _session_factory = sessionmaker(
            bind=get_engine(url), binds=editor_binds(editor) if editor is not None else {}
        )
    return _session_factory


def get_session(url: str | None = None) -> Session:
    """Create and return a new session."""
    return get_session_factory(url)()


def reset() -> None:
    """Reset the engines and session factory (for testing)."""
    global _engine, _editor_engine, _session_factory
    for engine in (_engine, _editor_engine):
        if engine is not None:
            engine.dispose()
    _engine = None
    _editor_engine = None
    _session_factory = None
