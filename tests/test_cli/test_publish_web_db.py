"""Tests for the ``levels publish-web-db`` command (kayak.cli.publish_web_db)."""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from kayak.cli.publish_web_db import publish_web_db
from kayak.config import get_config
from kayak.db.models import Base
from kayak.db.web_snapshot import SnapshotError


@pytest.fixture(autouse=True)
def _fresh_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("WEB_DB_PATH", raising=False)
    get_config.cache_clear()
    yield
    get_config.cache_clear()


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "kayak.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    return path


def _args(dest: Path | None = None) -> argparse.Namespace:
    return argparse.Namespace(dest=dest)


def _small_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real 2 GB floor would refuse on a nearly full dev disk.
    from kayak.db import web_snapshot

    monkeypatch.setattr(web_snapshot, "MIN_FREE_AFTER_BYTES", 0)


def test_unset_path_publishes_nothing(source: Path, tmp_path: Path) -> None:
    assert publish_web_db(_args()) == 0
    assert not list(tmp_path.rglob("web.db"))


def test_web_db_path_publishes_there(
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _small_floor(monkeypatch)
    dest = tmp_path / "web.db"
    monkeypatch.setenv("WEB_DB_PATH", str(dest))
    get_config.cache_clear()
    assert publish_web_db(_args()) == 0
    con = sqlite3.connect(f"file:{dest}?mode=ro&immutable=1", uri=True)
    assert (
        con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'observation'").fetchone()[0]
        == 1
    )
    con.close()
    assert f"Published {dest}" in capsys.readouterr().out


def test_dest_flag_overrides_the_config(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _small_floor(monkeypatch)
    monkeypatch.setenv("WEB_DB_PATH", str(tmp_path / "configured.db"))
    get_config.cache_clear()
    flag = tmp_path / "flag.db"
    assert publish_web_db(_args(flag)) == 0
    assert flag.exists() and not (tmp_path / "configured.db").exists()


def test_relative_path_is_refused(source: Path) -> None:
    with pytest.raises(SnapshotError, match="absolute"):
        publish_web_db(_args(Path("web.db")))


def test_non_file_database_url_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    get_config.cache_clear()
    with pytest.raises(SnapshotError, match="file-backed SQLite"):
        publish_web_db(_args(tmp_path / "web.db"))
