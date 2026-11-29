"""Tests for the one-time editor-table move (kayak.db.editor_split).

The river DB is built from tests/fixtures/live_schema.sql, the live database's
own schema, so the move is exercised against the column order migrations
actually produced, not only the models'.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kayak.db.editor_split import MIGRATED_PREFIX, SplitError, drop_migrated, split, undo
from kayak.db.models import EDITOR_TABLES

_LIVE_SCHEMA = Path(__file__).resolve().parent.parent / "fixtures" / "live_schema.sql"
_PII = "pii-split-marker-4c1e@example.invalid"


def _tables(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()
    return names


def _dump(path: Path, prefix: str = "") -> dict[str, list[list[tuple[str, object]]]]:
    """Every editor table's rows, by column name.

    By name, not position: the live schema and the models order some columns
    differently (migration 0079 appended change_request_bridge.retry_count).
    """
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    out = {}
    for t in EDITOR_TABLES:
        rows = [sorted(dict(r).items()) for r in con.execute(f'SELECT * FROM "{prefix}{t}"')]
        out[t] = sorted(rows, key=repr)
    con.close()
    return out


def test_the_live_schema_orders_a_column_differently_than_the_models(river: Path) -> None:
    """Why the move copies by column name: a positional copy would shift values."""
    from kayak.db.models import ChangeRequestBridge

    con = sqlite3.connect(river)
    live = [r[1] for r in con.execute("PRAGMA table_info(change_request_bridge)")]
    con.close()
    models = [c.name for c in ChangeRequestBridge.__table__.columns]
    assert sorted(live) == sorted(models)
    assert live != models


@pytest.fixture
def river(tmp_path: Path) -> Path:
    path = tmp_path / "kayak.db"
    con = sqlite3.connect(path)
    con.executescript(_LIVE_SCHEMA.read_text())
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(
        f"""
        INSERT INTO state (name, abbreviation) VALUES ('Oregon', 'OR');
        -- editor 1 was reviewed by editor 2, a row the copy reaches later.
        INSERT INTO editor (id, email, status, reviewed_by) VALUES (1, '{_PII}', 'full', 2);
        INSERT INTO editor (id, email, status) VALUES (2, 'reviewer@example.invalid', 'maintainer');
        INSERT INTO editor_session (id, editor_id, token_hash, expires_at)
            VALUES (1, 1, 'h1', '2030-01-01');
        INSERT INTO editor_magic_link (id, editor_id, token_hash, expires_at)
            VALUES (1, 1, 'm1', '2030-01-01');
        INSERT INTO mail_send_log (id, kind) VALUES (1, 'magic_link');
        INSERT INTO change_request (id, target_type, target_id, editor_id, payload_json)
            VALUES (1, 'reach', 7, 1, '{{}}');
        INSERT INTO change_request_attachment
            (id, change_request_id, filename, content_type, size_bytes, sha256, storage_path)
            VALUES (1, 1, 'a.jpg', 'image/jpeg', 10, 'ab', '/x');
        INSERT INTO edit_history (id, target_type, target_id, field, changed_by)
            VALUES (1, 'reach', 7, 'name', 1);
        INSERT INTO change_request_bridge (id, change_request_id) VALUES (1, 1);
        """
    )
    con.commit()
    con.close()
    return path


@pytest.fixture
def editor(tmp_path: Path) -> Path:
    return tmp_path / "web" / "editor.db"


def test_split_moves_every_row_and_keeps_the_originals_renamed(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    before = _dump(river)
    reports = split(river, editor)

    assert {r.name: r.rows for r in reports} == {t: len(rows) for t, rows in before.items()}
    assert _tables(editor) == set(EDITOR_TABLES)
    assert not _tables(river) & EDITOR_TABLES
    assert {f"{MIGRATED_PREFIX}{t}" for t in EDITOR_TABLES} <= _tables(river)
    assert _dump(editor) == before
    assert _dump(river, MIGRATED_PREFIX) == before
    con = sqlite3.connect(river)
    assert con.execute("SELECT name FROM state").fetchall() == [("Oregon",)]
    con.close()


def test_dry_run_reports_and_changes_nothing(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    tables = _tables(river)
    reports = split(river, editor, dry_run=True)
    assert {r.name for r in reports} == set(EDITOR_TABLES)
    assert dict((r.name, r.rows) for r in reports)["editor"] == 2
    assert not editor.exists()
    assert _tables(river) == tables


def test_an_existing_editor_db_is_never_overwritten(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    editor.write_bytes(b"precious")
    with pytest.raises(SplitError, match="already exists"):
        split(river, editor)
    assert editor.read_bytes() == b"precious"
    assert _tables(river) >= EDITOR_TABLES


def test_a_second_split_is_refused(river: Path, editor: Path, tmp_path: Path) -> None:
    editor.parent.mkdir()
    split(river, editor)
    with pytest.raises(SplitError, match="already split"):
        split(river, tmp_path / "web" / "again.db")


def test_a_column_mismatch_aborts_and_leaves_both_files_as_they_were(
    river: Path, editor: Path
) -> None:
    editor.parent.mkdir()
    con = sqlite3.connect(river)
    con.execute("ALTER TABLE mail_send_log ADD COLUMN surprise TEXT")
    con.commit()
    con.close()
    before = _dump(river)
    with pytest.raises(SplitError, match="different columns"):
        split(river, editor)
    assert not editor.exists()
    assert not editor.with_name(editor.name + "-wal").exists()
    assert _tables(river) >= EDITOR_TABLES
    assert not [t for t in _tables(river) if t.startswith(MIGRATED_PREFIX)]
    assert _dump(river) == before


def test_undo_restores_the_rows_written_after_the_split(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    split(river, editor)
    con = sqlite3.connect(editor)
    con.execute("INSERT INTO mail_send_log (id, kind) VALUES (2, 'proposal')")
    con.execute("UPDATE editor SET display_name = 'Renamed' WHERE id = 2")
    con.commit()
    con.close()
    after_switch = _dump(editor)

    undo(river, editor)
    assert _tables(river) >= EDITOR_TABLES
    assert not [t for t in _tables(river) if t.startswith(MIGRATED_PREFIX)]
    assert _dump(river) == after_switch
    assert editor.exists(), "undo leaves editor.db for the operator to remove"


def test_undo_refuses_when_there_is_nothing_to_undo(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    split(river, editor)
    undo(river, editor)
    with pytest.raises(SplitError, match="nothing to undo"):
        undo(river, editor)


def test_drop_migrated_removes_the_leftovers_and_their_bytes(river: Path, editor: Path) -> None:
    editor.parent.mkdir()
    split(river, editor)
    dropped = drop_migrated(river)
    assert set(dropped) == {f"{MIGRATED_PREFIX}{t}" for t in EDITOR_TABLES}
    assert not [t for t in _tables(river) if t.startswith(MIGRATED_PREFIX)]
    assert _PII.encode() not in river.read_bytes()
    wal = editor.with_name(editor.name + "-wal")
    assert _PII.encode() in editor.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
