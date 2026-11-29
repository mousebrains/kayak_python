"""Split mode (EDITOR_DATABASE_URL): editor tables in their own database.

docs/PLAN_db_split_web_readonly.md, stage 3. These go through the production
path (kayak.db.engine.get_session, levels init-db) against real files; the
editor CLI and worker tests also run in both layouts via ``both_modes_session``.
"""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from kayak.cli.init_db import init_db
from kayak.config import KayakConfig, get_config
from kayak.db import engine as engine_mod
from kayak.db.models import EDITOR_TABLES, Editor, EditorStatus, State


def _tables(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()
    return names


@pytest.fixture
def split_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Path]]:
    river, editor = tmp_path / "kayak.db", tmp_path / "editor.db"
    monkeypatch.setenv("EDITOR_DATABASE_URL", f"sqlite:///{editor}")
    get_config.cache_clear()
    engine_mod.reset()
    engine_mod.get_engine(f"sqlite:///{river}")
    yield river, editor
    engine_mod.reset()
    get_config.cache_clear()


def test_init_db_puts_each_table_group_in_its_own_file(split_files: tuple[Path, Path]) -> None:
    river, editor = split_files
    init_db(argparse.Namespace(drop=False))
    assert _tables(editor) == set(EDITOR_TABLES)
    assert not _tables(river) & EDITOR_TABLES
    assert {"observation", "reach", "schema_migrations"} <= _tables(river)


def test_sessions_route_editor_rows_to_the_editor_file(split_files: tuple[Path, Path]) -> None:
    river, editor = split_files
    init_db(argparse.Namespace(drop=False))
    session = engine_mod.get_session()
    session.add(Editor(email="split@example.invalid", status=EditorStatus.full))
    session.add(State(name="Oregon", abbreviation="OR"))
    session.commit()
    session.close()
    engine_mod.reset()  # release the files before reading them directly
    assert sqlite3.connect(editor).execute("SELECT email FROM editor").fetchall() == [
        ("split@example.invalid",)
    ]
    assert sqlite3.connect(river).execute("SELECT name FROM state").fetchall() == [("Oregon",)]


def test_unset_means_one_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDITOR_DATABASE_URL", raising=False)
    get_config.cache_clear()
    engine_mod.reset()
    try:
        assert engine_mod.get_editor_engine() is None
        factory = engine_mod.get_session_factory(f"sqlite:///{tmp_path / 'kayak.db'}")
        assert factory.kw.get("binds") == {}
    finally:
        engine_mod.reset()
        get_config.cache_clear()


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("postgresql://localhost/editor", "file-backed sqlite"),
        ("sqlite:///:memory:", "file-backed sqlite"),
        ("sqlite:///same.db", "different file"),
    ],
)
def test_bad_editor_database_urls_are_refused(url: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        KayakConfig(database_url="sqlite:///same.db", editor_database_url=url)


def test_split_binds_cover_exactly_the_editor_tables() -> None:
    binds = engine_mod.editor_binds(object())  # type: ignore[arg-type]
    assert {t.name for t in binds} == set(EDITOR_TABLES)
