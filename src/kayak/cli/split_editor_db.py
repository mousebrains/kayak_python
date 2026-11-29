"""``levels split-editor-db``: the one-time move of the editor tables into editor.db.

See :mod:`kayak.db.editor_split` for what each mode does, and
``docs/operations.md`` § "Splitting the editor tables out" for the runbook that
wraps it (stop writers, back up, split, switch config, restart, soak).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from kayak.config import get_config
from kayak.db import editor_split


def addArgs(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the 'split-editor-db' subcommand."""
    parser = subparsers.add_parser(
        "split-editor-db",
        help="Move the editor tables from DATABASE_URL's DB into editor.db (one-time)",
    )
    parser.set_defaults(func=split_editor_db)
    parser.add_argument(
        "--editor-db", type=Path, required=True, help="Path of the editor database to create"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Report what would move; change nothing"
    )
    mode.add_argument(
        "--undo",
        action="store_true",
        help="Copy editor.db's rows back and restore the original tables",
    )
    mode.add_argument(
        "--drop-migrated",
        action="store_true",
        help="After the soak: drop the zz_migrated_* tables the split left in the river DB",
    )


def _river_path() -> Path:
    url = make_url(get_config().database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise editor_split.SplitError(f"needs a file-backed SQLite DATABASE_URL, not {url}")
    return Path(url.database)


def split_editor_db(args: argparse.Namespace) -> int:
    """CLI handler."""
    river = _river_path()
    if args.drop_migrated:
        result = editor_split.drop_migrated(river, args.editor_db)
        names = ", ".join(result.dropped) or "(none)"
        print(f"Dropped {len(result.dropped)} table(s) from {river}: {names}")
        if not result.checkpointed:
            print(
                f"WARNING: a reader kept the WAL checkpoint from finishing, so the old pages "
                f"are still in {river} until a later checkpoint. With every writer stopped, "
                f"run: sqlite3 {river} 'PRAGMA wal_checkpoint(TRUNCATE)'",
                file=sys.stderr,
            )
        return 0
    if args.undo:
        reports = editor_split.undo(river, args.editor_db)
        verb = f"Restored into {river} from {args.editor_db}"
    else:
        reports = editor_split.split(river, args.editor_db, dry_run=args.dry_run)
        verb = "Would move" if args.dry_run else f"Moved from {river} into {args.editor_db}"
    print(f"{verb}:")
    for r in reports:
        print(f"  {r.name:28s} {r.rows:6d} row(s)")
    return 0
