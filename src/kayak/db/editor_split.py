"""The one-time move of the editor tables from kayak.db into editor.db.

Separation C, ``docs/PLAN_db_split_web_readonly.md`` §6. Run with every writer
stopped (the runbook in ``docs/operations.md`` stops them), after a backup:

- :func:`split` creates editor.db from the models and copies each editor table
  into it. Columns are copied by name, because the live tables were built by
  migrations and their column order can differ from the models'; a differing
  column *set* aborts. It checks every row against the source and runs
  ``foreign_key_check``. Only then does it rename the originals to
  ``zz_migrated_<table>``, which stay for a week so that rolling back is just
  switching the config off.

  These are two commits, each to one file, in that order: editor.db first, then
  kayak.db. One transaction across both would not be atomic, because SQLite
  commits a transaction over several attached WAL databases one file at a time;
  a crash between them could leave kayak.db renamed and editor.db empty. In this
  order a crash leaves kayak.db untouched and editor.db complete. The second
  commit checks the rows again, so a writer that slipped in between aborts it.
  Any failure before kayak.db's commit removes the editor.db it created.

  The split stamps editor.db with a random token (``PRAGMA user_version``) and
  records it in kayak.db (the ``zz_migrated__split`` table), so that :func:`undo`
  and :func:`drop_migrated` can refuse an editor.db that isn't this split's.
- :func:`undo` copies editor.db's current rows, including any written after the
  switch, back into the ``zz_migrated_`` tables and renames them back.
- :func:`drop_migrated` drops the ``zz_migrated_`` tables once the split has
  soaked, with ``secure_delete`` on, since they hold the editor PII.

Uses the stdlib ``sqlite3`` driver directly: the move needs ``ATTACH`` and
explicit transaction control.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine

from kayak.db.engine import split_tables
from kayak.db.models import EDITOR_TABLES, Base

MIGRATED_PREFIX = "zz_migrated_"
# kayak.db's record of the split: the token stamped on its editor.db. The prefix
# makes the snapshot and drop_migrated treat it like the other leftovers.
SPLIT_MARKER = f"{MIGRATED_PREFIX}_split"


class SplitError(RuntimeError):
    """The move refused to run or failed; see the message for what was left."""


@dataclass(frozen=True)
class TableReport:
    name: str
    rows: int


def _editor_order() -> list[str]:
    """Editor tables, parents before children (Base.metadata's dependency order)."""
    return [t.name for t in split_tables()[1]]


def _tables(conn: sqlite3.Connection, schema: str) -> set[str]:
    rows = conn.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table'")
    return {r[0] for r in rows}


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _rows(conn: sqlite3.Connection, schema: str, table: str, cols: list[str]) -> list[tuple]:
    col_list = ", ".join(f'"{c}"' for c in cols)
    rows = conn.execute(f'SELECT {col_list} FROM {schema}."{table}"').fetchall()
    return sorted(rows, key=repr)


def _copy_table(conn: sqlite3.Connection, src: tuple[str, str], dst: tuple[str, str]) -> int:
    """Copy *src* (schema, table) into *dst* by column name; return the row count."""
    src_cols = _columns(conn, *src)
    dst_cols = _columns(conn, *dst)
    if set(src_cols) != set(dst_cols):
        raise SplitError(
            f"{src[0]}.{src[1]} and {dst[0]}.{dst[1]} have different columns: "
            f"only in the source {sorted(set(src_cols) - set(dst_cols))}, "
            f"only in the target {sorted(set(dst_cols) - set(src_cols))}"
        )
    col_list = ", ".join(f'"{c}"' for c in src_cols)
    conn.execute(
        f'INSERT INTO {dst[0]}."{dst[1]}" ({col_list}) SELECT {col_list} FROM {src[0]}."{src[1]}"'
    )
    if _rows(conn, *src, src_cols) != _rows(conn, *dst, src_cols):
        raise SplitError(f"{dst[0]}.{dst[1]} doesn't match {src[0]}.{src[1]} after the copy")
    return len(_rows(conn, *dst, src_cols))


def _connect(river: Path) -> sqlite3.Connection:
    if not river.is_file():
        raise SplitError(f"{river} not found")
    # Autocommit mode, so the BEGIN/COMMIT below are the only transaction. FKs are
    # off during the copy (a row may reference one copied later, as editor.reviewed_by
    # can) and checked as a whole with foreign_key_check before committing.
    conn = sqlite3.connect(river, isolation_level=None, timeout=30)
    conn.execute("PRAGMA foreign_keys = OFF")
    return conn


def _remove_db(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _check_unsplit(conn: sqlite3.Connection, river: Path) -> None:
    present = _tables(conn, "main")
    missing = sorted(EDITOR_TABLES - present)
    if missing:
        raise SplitError(f"{river} has no {missing}; is it already split?")
    leftovers = sorted(t for t in present if t.startswith(MIGRATED_PREFIX))
    if leftovers:
        raise SplitError(f"{river} already has {leftovers} from an earlier split")


def _copy_into_editor(
    conn: sqlite3.Connection, editor: Path, order: list[str], token: int
) -> list[TableReport]:
    """Commit 1, editor.db only: copy and verify every editor table, stamp the token."""
    conn.execute("ATTACH DATABASE ? AS ed", (str(editor),))
    conn.execute("PRAGMA ed.journal_mode = WAL")
    conn.execute("BEGIN IMMEDIATE")
    reports = [TableReport(t, _copy_table(conn, ("main", t), ("ed", t))) for t in order]
    if conn.execute("PRAGMA ed.foreign_key_check").fetchall():
        raise SplitError("editor.db fails foreign_key_check after the copy")
    conn.execute(f"PRAGMA ed.user_version = {token}")
    conn.execute("COMMIT")
    return reports


def _rename_originals(conn: sqlite3.Connection, editor: Path, order: list[str], token: int) -> None:
    """Commit 2, kayak.db only: check the rows again, then rename and record the split."""
    conn.execute("BEGIN IMMEDIATE")
    for t in order:
        cols = _columns(conn, "main", t)
        if _rows(conn, "main", t, cols) != _rows(conn, "ed", t, cols):
            raise SplitError(
                f"main.{t} changed after the copy; is a writer still running? "
                "Nothing was renamed; stop every writer and run the split again"
            )
    conn.execute(
        f'CREATE TABLE main."{SPLIT_MARKER}" '
        "(token INTEGER NOT NULL, editor_db TEXT NOT NULL, split_at TEXT NOT NULL)"
    )
    conn.execute(
        f'INSERT INTO main."{SPLIT_MARKER}" VALUES (?, ?, ?)',
        (token, str(editor), datetime.now(UTC).isoformat(timespec="seconds")),
    )
    for t in order:
        conn.execute(f'ALTER TABLE main."{t}" RENAME TO "{MIGRATED_PREFIX}{t}"')
    conn.execute("COMMIT")


def _abandon(conn: sqlite3.Connection, editor: Path) -> None:
    """Clean up a failed split: remove editor.db, but only if kayak.db is as it was.

    If kayak.db's renames did commit (an error surfaced after its COMMIT), editor.db
    holds the only live copy of the editor tables, so it stays.
    """
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    if "ed" in {r[1] for r in conn.execute("PRAGMA database_list")}:
        conn.execute("DETACH DATABASE ed")
    if _tables(conn, "main") >= EDITOR_TABLES:
        _remove_db(editor)


def _split_token(conn: sqlite3.Connection, river: Path) -> int:
    """The token kayak.db recorded at the split."""
    if SPLIT_MARKER not in _tables(conn, "main"):
        raise SplitError(
            f"{river} has no {SPLIT_MARKER}, the record of which editor.db the split "
            "created; it wasn't split by this version of split-editor-db"
        )
    row = conn.execute(f'SELECT token FROM main."{SPLIT_MARKER}"').fetchone()
    if row is None:
        raise SplitError(f"{river}'s {SPLIT_MARKER} is empty")
    return int(row[0])


def _check_editor_is_this_splits(conn: sqlite3.Connection, river: Path, editor: Path) -> None:
    """Refuse an editor.db other than the one this split created (needs ``ed`` attached)."""
    token = _split_token(conn, river)
    found = conn.execute("PRAGMA ed.user_version").fetchone()[0]
    if found != token:
        raise SplitError(
            f"{editor} is not the editor.db this split created (its token is {found}, "
            f"{river} recorded {token}); refusing to use it, since kayak.db's copy "
            "of the editor tables would be replaced by its rows"
        )
    ed_missing = sorted(EDITOR_TABLES - _tables(conn, "ed"))
    if ed_missing:
        raise SplitError(f"{editor} has no {ed_missing}")


def split(river: Path, editor: Path, *, dry_run: bool = False) -> list[TableReport]:
    """Move the editor tables from *river* into a new *editor* database."""
    if editor.exists():
        raise SplitError(f"{editor} already exists; refusing to overwrite it")
    if not editor.parent.is_dir():
        raise SplitError(f"{editor.parent} does not exist")
    conn = _connect(river)
    try:
        _check_unsplit(conn, river)
        order = _editor_order()
        if dry_run:
            return [
                TableReport(t, conn.execute(f'SELECT count(*) FROM main."{t}"').fetchone()[0])
                for t in order
            ]
        engine = create_engine(f"sqlite:///{editor}")
        Base.metadata.create_all(engine, tables=split_tables()[1])
        engine.dispose()
        token = secrets.randbelow(2**31 - 1) + 1  # user_version is a signed 32-bit int
        try:
            reports = _copy_into_editor(conn, editor, order, token)
            _rename_originals(conn, editor, order, token)
        except BaseException:
            _abandon(conn, editor)
            raise
        return reports
    finally:
        conn.close()


def undo(river: Path, editor: Path) -> list[TableReport]:
    """Bring editor.db's current rows back into *river* under their original names."""
    if not editor.is_file():
        raise SplitError(f"{editor} not found")
    conn = _connect(river)
    try:
        present = _tables(conn, "main")
        back = sorted(EDITOR_TABLES & present)
        if back:
            raise SplitError(f"{river} already has {back}; nothing to undo")
        missing = sorted(
            f"{MIGRATED_PREFIX}{t}" for t in EDITOR_TABLES if f"{MIGRATED_PREFIX}{t}" not in present
        )
        if missing:
            raise SplitError(f"{river} has no {missing} to restore into")
        conn.execute("ATTACH DATABASE ? AS ed", (str(editor),))
        _check_editor_is_this_splits(conn, river, editor)
        order = _editor_order()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for t in reversed(order):
                conn.execute(f'DELETE FROM main."{MIGRATED_PREFIX}{t}"')
            reports = [
                TableReport(t, _copy_table(conn, ("ed", t), ("main", f"{MIGRATED_PREFIX}{t}")))
                for t in order
            ]
            for t in order:
                conn.execute(f'ALTER TABLE main."{MIGRATED_PREFIX}{t}" RENAME TO "{t}"')
            conn.execute(f'DROP TABLE main."{SPLIT_MARKER}"')
            if conn.execute("PRAGMA main.foreign_key_check").fetchall():
                raise SplitError("kayak.db fails foreign_key_check after the undo")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return reports
    finally:
        conn.close()


@dataclass(frozen=True)
class DropReport:
    dropped: list[str]
    # False when a reader kept the checkpoint from finishing: the zeroed pages are
    # in the WAL, but the old ones stay in kayak.db itself until a later checkpoint.
    checkpointed: bool


def drop_migrated(river: Path, editor: Path) -> DropReport:
    """Drop the ``zz_migrated_`` tables a split left in *river*, zeroing their pages.

    Only once *editor* is confirmed to be this split's editor.db, with every editor
    table: the leftovers are otherwise the last copy of the editor data.
    """
    conn = _connect(river)
    try:
        leftovers = sorted(t for t in _tables(conn, "main") if t.startswith(MIGRATED_PREFIX))
        if not leftovers:
            return DropReport(dropped=[], checkpointed=True)
        if not editor.is_file():
            raise SplitError(f"{editor} not found; refusing to drop the last copy of its tables")
        conn.execute("ATTACH DATABASE ? AS ed", (str(editor),))
        _check_editor_is_this_splits(conn, river, editor)
        conn.execute("DETACH DATABASE ed")
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        for t in leftovers:
            conn.execute(f'DROP TABLE main."{t}"')
        conn.execute("COMMIT")
        # The WAL holds the zeroed pages until a checkpoint copies them over the
        # old ones in kayak.db.
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        return DropReport(
            dropped=[t for t in leftovers if t != SPLIT_MARKER], checkpointed=not busy
        )
    finally:
        conn.close()
