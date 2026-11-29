"""Tests for kayak.db.web_snapshot: the web tier's read-only river snapshot."""

from __future__ import annotations

import sqlite3
import stat
from collections import namedtuple
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from kayak.db import web_snapshot
from kayak.db.models import EDITOR_TABLES, Base
from kayak.db.web_snapshot import SnapshotError, publish

# A string that must never appear anywhere in the snapshot's bytes.
_PII = "pii-marker-7f3a@example.invalid"


def _make_source(path: Path) -> Path:
    """A schema-complete DB in WAL mode (like prod) with river and editor rows."""
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("INSERT INTO state (name, abbreviation) VALUES ('Oregon', 'OR')")
    con.execute("INSERT INTO state (name, abbreviation) VALUES ('Washington', 'WA')")
    con.execute("INSERT INTO editor (email, status) VALUES (?, 'full')", (_PII,))
    con.execute("CREATE TABLE zz_migrated_editor AS SELECT * FROM editor")
    con.commit()
    con.close()
    return path


def _contains_marker(*paths: Path) -> bool:
    return any(p.exists() and _PII.encode() in p.read_bytes() for p in paths)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return _make_source(tmp_path / "kayak.db")


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    d = tmp_path / "cache"
    d.mkdir()
    return d / "web.db"


def test_snapshot_has_the_river_data_and_no_editor_tables(source: Path, dest: Path) -> None:
    result = publish(source, dest, min_free_after=0)

    con = sqlite3.connect(f"file:{dest}?mode=ro&immutable=1", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    states = con.execute("SELECT name FROM state ORDER BY name").fetchall()
    con.close()
    assert states == [("Oregon",), ("Washington",)]
    assert not tables & EDITOR_TABLES
    assert not [t for t in tables if t.startswith("zz_migrated_")]
    assert set(result.dropped_tables) == EDITOR_TABLES | {"zz_migrated_editor"}
    assert result.path == dest and result.size_bytes == dest.stat().st_size


def test_snapshot_carries_no_editor_bytes(source: Path, dest: Path) -> None:
    """secure_delete zeroes what the drop frees: the PII is gone from the raw file."""
    wal = source.with_name(source.name + "-wal")
    assert _contains_marker(source, wal), "fixture should hold the marker before publishing"
    publish(source, dest, min_free_after=0)
    assert not _contains_marker(dest)


def test_snapshot_needs_no_wal_or_shm_and_is_not_world_readable(source: Path, dest: Path) -> None:
    publish(source, dest, min_free_after=0)
    header = dest.read_bytes()[:20]
    assert header[18:20] == b"\x01\x01", "file format bytes 1/1 mean rollback-journal, not WAL"
    for suffix in ("-wal", "-shm", "-journal"):
        assert not dest.with_name(dest.name + suffix).exists()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o640
    # PHP opens it by plain path (no URI: pdo_sqlite refuses URIs under
    # open_basedir), as a file it can't write. That read leaves nothing behind.
    dest.chmod(0o440)
    con = sqlite3.connect(dest)
    con.execute("SELECT count(*) FROM state").fetchone()
    con.close()
    dest.chmod(0o640)
    assert sorted(p.name for p in dest.parent.iterdir() if not p.name.startswith(".")) == ["web.db"]


def test_republish_replaces_the_snapshot(source: Path, dest: Path) -> None:
    publish(source, dest, min_free_after=0)
    con = sqlite3.connect(source)
    con.execute("INSERT INTO state (name) VALUES ('Idaho')")
    con.commit()
    con.close()
    publish(source, dest, min_free_after=0)
    con = sqlite3.connect(f"file:{dest}?mode=ro&immutable=1", uri=True)
    assert con.execute("SELECT count(*) FROM state").fetchone()[0] == 3
    con.close()


def test_low_disk_refuses_and_keeps_the_old_snapshot(
    source: Path, dest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(source, dest, min_free_after=0)
    before = dest.read_bytes()
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(web_snapshot.shutil, "disk_usage", lambda _p: usage(10, 9, 1))
    with pytest.raises(SnapshotError, match="refusing to publish"):
        publish(source, dest)
    assert dest.read_bytes() == before
    assert not list(dest.parent.glob(".web.db.tmp-*"))


def test_a_failed_copy_keeps_the_old_snapshot_and_cleans_up(
    source: Path, dest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(source, dest, min_free_after=0)
    before = dest.read_bytes()

    def broken(_source: Path, tmp: Path) -> tuple[str, ...]:
        tmp.write_bytes(b"partial copy")
        raise OSError("disk went away")

    monkeypatch.setattr(web_snapshot, "_build_copy", broken)
    with pytest.raises(OSError, match="disk went away"):
        publish(source, dest, min_free_after=0)
    assert dest.read_bytes() == before
    assert not list(dest.parent.glob(".web.db.tmp-*"))


def test_a_crashed_runs_temp_file_is_removed(source: Path, dest: Path) -> None:
    stale = dest.with_name(".web.db.tmp-99999")
    stale.write_bytes(b"x" * 1024)
    publish(source, dest, min_free_after=0)
    assert not stale.exists()


def test_a_concurrent_publish_is_refused(source: Path, dest: Path) -> None:
    import fcntl

    with open(dest.with_name(".web.db.lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(SnapshotError, match="another publish"):
            publish(source, dest, min_free_after=0)


def test_missing_source_or_directory_is_an_error(tmp_path: Path, source: Path) -> None:
    with pytest.raises(SnapshotError, match="not found"):
        publish(tmp_path / "nope.db", tmp_path / "web.db", min_free_after=0)
    with pytest.raises(SnapshotError, match="does not exist"):
        publish(source, tmp_path / "missing-dir" / "web.db", min_free_after=0)


# --- never over a live database (the snapshot replaces dest by a rename) ------


def test_publishing_over_the_source_is_refused(source: Path, tmp_path: Path) -> None:
    before = source.read_bytes()
    with pytest.raises(SnapshotError, match="over the source database"):
        publish(source, source)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    with pytest.raises(SnapshotError, match="over the source database"):
        publish(source, alias / "kayak.db")
    assert source.read_bytes() == before


def test_publishing_over_an_editor_db_is_refused(source: Path, dest: Path) -> None:
    editor = dest.with_name("editor.db")
    con = sqlite3.connect(editor)
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("CREATE TABLE editor (id INTEGER PRIMARY KEY, email TEXT)")
    con.execute("INSERT INTO editor (email) VALUES ('kept@example.invalid')")
    con.commit()
    con.close()
    with pytest.raises(SnapshotError, match="holds editor tables"):
        publish(source, editor)
    con = sqlite3.connect(editor)
    assert con.execute("SELECT email FROM editor").fetchall() == [("kept@example.invalid",)]
    con.close()


def test_a_non_database_file_at_dest_is_replaced(source: Path, dest: Path) -> None:
    dest.write_bytes(b"not a database")
    publish(source, dest)
    con = sqlite3.connect(dest)
    assert con.execute("SELECT count(*) FROM state").fetchone() == (2,)
    con.close()
