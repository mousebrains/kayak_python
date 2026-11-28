"""``levels publish-web-db``: refresh the web tier's read-only river snapshot.

See :mod:`kayak.db.web_snapshot` for what a publish does and guarantees. The
pipeline runs this as its last step and ``kayak-deploy`` runs it after
migrating, so the snapshot never trails the live DB by more than one run.
Nothing is published while ``WEB_DB_PATH`` is unset.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from sqlalchemy.engine import make_url

from kayak.config import get_config
from kayak.db.web_snapshot import SnapshotError, publish

logger = logging.getLogger(__name__)


def addArgs(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the 'publish-web-db' subcommand."""
    parser = subparsers.add_parser(
        "publish-web-db",
        help="Refresh the web tier's read-only river-data snapshot (WEB_DB_PATH)",
    )
    parser.set_defaults(func=publish_web_db)
    parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help="Snapshot path (default: WEB_DB_PATH; nothing is published if neither is set)",
    )


def _source_path(database_url: str) -> Path:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise SnapshotError(f"publish-web-db needs a file-backed SQLite DATABASE_URL, not {url}")
    return Path(url.database)


def publish_web_db(args: argparse.Namespace) -> int:
    """CLI handler, also called as the pipeline's ``publish-web-db`` step."""
    config = get_config()
    dest = getattr(args, "dest", None) or config.web_db_path
    if dest is None:
        logger.info("WEB_DB_PATH is unset; not publishing a web snapshot")
        return 0
    if not dest.is_absolute():
        raise SnapshotError(f"the snapshot path must be absolute, not {dest}")
    result = publish(_source_path(config.database_url), dest)
    print(
        f"Published {result.path} ({result.size_bytes / 1e6:.0f} MB in {result.seconds:.1f}s; "
        f"dropped {len(result.dropped_tables)} editor table(s))"
    )
    return 0
