"""Tests for the ``levels split-editor-db`` command (kayak.cli.split_editor_db)."""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from kayak.cli.split_editor_db import split_editor_db
from kayak.config import get_config
from kayak.db.editor_split import SplitError
from kayak.db.models import EDITOR_TABLES, Base


@pytest.fixture
def river(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "kayak.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_config.cache_clear()
    yield path
    get_config.cache_clear()


def _args(editor: Path, **flags: bool) -> argparse.Namespace:
    return argparse.Namespace(
        editor_db=editor,
        dry_run=flags.get("dry_run", False),
        undo=flags.get("undo", False),
        drop_migrated=flags.get("drop_migrated", False),
    )


def _tables(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()
    return names


def test_the_full_cycle(river: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    editor = tmp_path / "editor.db"
    assert split_editor_db(_args(editor, dry_run=True)) == 0
    assert "Would move" in capsys.readouterr().out and not editor.exists()

    assert split_editor_db(_args(editor)) == 0
    assert f"into {editor}" in capsys.readouterr().out
    assert _tables(editor) == set(EDITOR_TABLES)

    assert split_editor_db(_args(editor, undo=True)) == 0
    assert _tables(river) >= EDITOR_TABLES

    editor.unlink()
    assert split_editor_db(_args(editor)) == 0
    assert split_editor_db(_args(editor, drop_migrated=True)) == 0
    assert f"Dropped {len(EDITOR_TABLES)} table(s)" in capsys.readouterr().out
    assert not [t for t in _tables(river) if t.startswith("zz_migrated_")]


def test_a_non_file_database_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    get_config.cache_clear()
    try:
        with pytest.raises(SplitError, match="file-backed SQLite"):
            split_editor_db(_args(tmp_path / "editor.db"))
    finally:
        get_config.cache_clear()
