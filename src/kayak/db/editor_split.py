"""The one-time move of the editor tables from kayak.db into editor.db.

Separation C, ``docs/PLAN_db_split_web_readonly.md`` §6. Run with every writer
stopped (the runbook in ``docs/operations.md`` stops them), after a backup:

- :func:`split` creates editor.db from the models, then copies each editor
  table into it in one transaction. Columns are copied by name, because the live
  tables were built by migrations and their column order can differ from the
  models'; a differing column *set* aborts. It checks every row against the
  source and runs ``foreign_key_check``. Only then does it rename the originals
  to ``zz_migrated_<table>``, which stay for a week so that rolling back is just
  switching the config off. Any failure before the renames commit leaves
  kayak.db untouched and removes the editor.db it created.
- :func:`undo` copies editor.db's current rows, including any written after the
  switch, back into the ``zz_migrated_`` tables and renames them back.
- :func:`drop_migrated` drops the ``zz_migrated_`` tables once the split has
  soaked, with ``secure_delete`` on, since they hold the editor PII.

Uses the stdlib ``sqlite3`` driver directly: the move needs ``ATTACH`` and
explicit transaction control.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine

from kayak.db.engine import split_tables
from kayak.db.models import EDITOR_TABLES, Base

MIGRATED_PREFIX = "zz_migrated_"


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


def _move(conn: sqlite3.Connection, editor: Path, order: list[str]) -> list[TableReport]:
    """Copy and verify every editor table into *editor*, then rename the originals."""
    conn.execute("ATTACH DATABASE ? AS ed", (str(editor),))
    conn.execute("PRAGMA ed.journal_mode = WAL")
    conn.execute("BEGIN IMMEDIATE")
    reports = [TableReport(t, _copy_table(conn, ("main", t), ("ed", t))) for t in order]
    if conn.execute("PRAGMA ed.foreign_key_check").fetchall():
        raise SplitError("editor.db fails foreign_key_check after the copy")
    for t in order:
        conn.execute(f'ALTER TABLE main."{t}" RENAME TO "{MIGRATED_PREFIX}{t}"')
    conn.execute("COMMIT")
    return reports


def _abandon(conn: sqlite3.Connection, editor: Path) -> None:
    """Undo a failed :func:`_move`: kayak.db as it was, and no editor.db."""
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    if "ed" in {r[1] for r in conn.execute("PRAGMA database_list")}:
        conn.execute("DETACH DATABASE ed")
    _remove_db(editor)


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
        try:
            return _move(conn, editor, order)
        except BaseException:
            _abandon(conn, editor)
            raise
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
        ed_missing = sorted(EDITOR_TABLES - _tables(conn, "ed"))
        if ed_missing:
            raise SplitError(f"{editor} has no {ed_missing}")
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
            if conn.execute("PRAGMA main.foreign_key_check").fetchall():
                raise SplitError("kayak.db fails foreign_key_check after the undo")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return reports
    finally:
        conn.close()


def drop_migrated(river: Path) -> list[str]:
    """Drop the ``zz_migrated_`` tables a split left in *river*, zeroing their pages."""
    conn = _connect(river)
    try:
        dropped = sorted(t for t in _tables(conn, "main") if t.startswith(MIGRATED_PREFIX))
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        for t in dropped:
            conn.execute(f'DROP TABLE main."{t}"')
        conn.execute("COMMIT")
        # The WAL still holds the old page images until a checkpoint copies the
        # zeroed pages over them.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return dropped
    finally:
        conn.close()
