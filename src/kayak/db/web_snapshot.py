"""The read-only copy of the river DB that the web tier reads (separation C).

``docs/PLAN_db_split_web_readonly.md`` §4, option (b). :func:`publish` makes the
copy in four steps, and a failure at any of them leaves the previous snapshot
in place:

1. SQLite's online backup API copies the live DB. The copy is consistent, and
   the live DB stays available to writers meanwhile.
2. The copy is switched to rollback-journal mode, so a read-only reader never
   needs a ``-shm`` file. (A backup inherits the source's WAL mode.)
3. The editor tables (:data:`~kayak.db.models.EDITOR_TABLES`) are dropped from
   the copy, along with any ``zz_migrated_*`` leftovers of the split, with
   ``secure_delete`` on so the pages they free are zeroed. The web tier's river
   file therefore carries no editor data through SQL. Bytes of rows the live DB
   deleted earlier can survive in its free pages, which the copy carries over,
   so purged editor rows (expired sessions, say) can be readable in the
   snapshot's raw bytes; they are *not* in editor.db, so this is more than the
   web tier otherwise sees. It is the same data PHP could read in kayak.db before
   the split, and the file is 0640. If the host's SQLite defaults
   ``secure_delete`` on (unverified), a delete zeroed the bytes in the first
   place. After the split, editor deletes happen in editor.db, so kayak.db
   gains no new ones.
4. The copy is fsynced and renamed over the snapshot in one step, so a reader
   sees either the old file or the new one. Requests already open keep reading
   the old inode until they finish.

A publish refuses to run if it would leave less than :data:`MIN_FREE_AFTER_BYTES`
free on the snapshot's filesystem: the copy must never be what fills the disk
the live DB and the backups share.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from kayak.db.models import EDITOR_TABLES

logger = logging.getLogger(__name__)

MIN_FREE_AFTER_BYTES = 2 * 1024**3
"""Free space that must remain on the snapshot's filesystem after a publish."""

_MIGRATED_PREFIX = "zz_migrated_"


class SnapshotError(RuntimeError):
    """A publish refused to run or failed; the previous snapshot is untouched."""


@dataclass(frozen=True)
class PublishResult:
    path: Path
    size_bytes: int
    seconds: float
    dropped_tables: tuple[str, ...]


def _fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _source_bytes(source: Path) -> int:
    wal = source.with_name(source.name + "-wal")
    return source.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def _tables_to_drop(conn: sqlite3.Connection) -> list[str]:
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return sorted(n for n in names if n in EDITOR_TABLES or n.startswith(_MIGRATED_PREFIX))


def _build_copy(source: Path, tmp: Path) -> tuple[str, ...]:
    """Steps 1-3: write the stripped, rollback-journal copy to *tmp*."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            mode = dst.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise SnapshotError(f"could not switch the copy to rollback-journal mode ({mode})")
            dropped = _tables_to_drop(dst)
            dst.execute("PRAGMA secure_delete = ON")
            for name in dropped:
                # Names come from sqlite_master, filtered against a fixed set.
                dst.execute(f'DROP TABLE "{name}"')
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    for suffix in ("-wal", "-shm", "-journal"):
        if tmp.with_name(tmp.name + suffix).exists():
            raise SnapshotError(f"the copy left a {suffix} file behind")
    return tuple(dropped)


def _refuse_a_live_database(source: Path, dest: Path) -> None:
    """Never publish over a database: *source* itself, or one holding editor tables.

    The snapshot replaces *dest* by a rename, so a *dest* that is (another name
    for) kayak.db, or editor.db, would be replaced by the stripped copy. The
    config refuses those values too, but ``--dest`` and old configs bypass it.
    """
    if os.path.realpath(dest) == os.path.realpath(source):
        raise SnapshotError(f"refusing to publish over the source database {source}")
    if not dest.is_file():
        return
    try:
        con = sqlite3.connect(f"file:{dest}?mode=ro", uri=True)
        try:
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return  # not a SQLite database: nothing to lose by replacing it
    if names & EDITOR_TABLES:
        raise SnapshotError(
            f"refusing to publish over {dest}: it holds editor tables, so it is a live "
            "database (kayak.db or editor.db), not a snapshot"
        )


def publish(source: Path, dest: Path, *, min_free_after: int | None = None) -> PublishResult:
    """Publish a fresh snapshot of *source* at *dest*. See the module docstring.

    *min_free_after* defaults to :data:`MIN_FREE_AFTER_BYTES`, read at call time.
    """
    started = time.monotonic()
    floor = MIN_FREE_AFTER_BYTES if min_free_after is None else min_free_after
    if not source.is_file():
        raise SnapshotError(f"source database {source} not found")
    if not dest.parent.is_dir():
        raise SnapshotError(f"snapshot directory {dest.parent} does not exist")
    _refuse_a_live_database(source, dest)

    lock_path = dest.with_name(f".{dest.name}.lock")
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SnapshotError(f"another publish of {dest} is running") from None
        # Under the lock no other publish is mid-copy, so any temp file is a
        # leftover of a crashed run: remove it before it costs a second GB.
        for stale in dest.parent.glob(f".{dest.name}.tmp-*"):
            logger.warning("removing leftover snapshot temp file %s", stale)
            stale.unlink(missing_ok=True)

        need = _source_bytes(source)
        free = shutil.disk_usage(dest.parent).free
        if free - need < floor:
            raise SnapshotError(
                f"refusing to publish: copying {need / 1e9:.2f} GB would leave "
                f"{max(free - need, 0) / 1e9:.2f} GB free on {dest.parent}, under the "
                f"{floor / 1e9:.2f} GB floor"
            )

        tmp = dest.with_name(f".{dest.name}.tmp-{os.getpid()}")
        try:
            dropped = _build_copy(source, tmp)
            os.chmod(tmp, 0o640)
            _fsync_path(tmp)
            os.replace(tmp, dest)
            _fsync_path(dest.parent)
        except BaseException:
            for leftover in (tmp, tmp.with_name(tmp.name + "-journal")):
                leftover.unlink(missing_ok=True)
            raise
    result = PublishResult(
        path=dest,
        size_bytes=dest.stat().st_size,
        seconds=time.monotonic() - started,
        dropped_tables=dropped,
    )
    logger.info(
        "published %s (%.0f MB in %.1fs; dropped %d editor table(s))",
        dest,
        result.size_bytes / 1e6,
        result.seconds,
        len(dropped),
    )
    return result
