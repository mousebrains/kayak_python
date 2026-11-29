"""EDITOR_TABLES must name exactly the editor side of the schema.

The web snapshot (kayak.db.web_snapshot) drops these tables because they hold
PII, and separation C moves them into editor.db, so a table missing from the
list would leak into the web tier's river file and stay behind in the split.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from kayak.db.models import EDITOR_TABLES, Base
from kayak.resources import resource_dir

_EDITOR_PREFIXES = ("editor", "change_request", "edit_", "mail_")


def _fk_edges() -> Iterator[tuple[str, str]]:
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            yield table.name, fk.column.table.name


def test_every_listed_table_exists() -> None:
    assert set(Base.metadata.tables) >= EDITOR_TABLES


def test_no_foreign_key_crosses_between_editor_and_river_tables() -> None:
    crossing = sorted(
        (a, b) for a, b in _fk_edges() if (a in EDITOR_TABLES) != (b in EDITOR_TABLES)
    )
    assert crossing == [], "a table linked to the editor side must be listed with it"


def test_tables_named_like_the_editor_side_are_listed() -> None:
    suspects = {t for t in Base.metadata.tables if t.startswith(_EDITOR_PREFIXES)}
    assert suspects <= EDITOR_TABLES, f"add {sorted(suspects - EDITOR_TABLES)} to EDITOR_TABLES"


# The last migration from before the split. Later ones run against the river
# database only, and split mode keeps the editor tables elsewhere.
_LAST_SHARED_MIGRATION = 80


def test_migrations_after_the_split_leave_editor_tables_alone() -> None:
    """A new editor schema change needs the editor database's own migration chain.

    `levels migrate` applies src/kayak/data/db/migrations to DATABASE_URL, which in
    split mode no longer holds the editor tables. Build the editor chain first
    (docs/PLAN_db_split_web_readonly.md §11, stage 3).
    """
    pattern = re.compile(r"\b(" + "|".join(sorted(EDITOR_TABLES)) + r")\b")
    offenders = []
    for sql in sorted(resource_dir("data", "db", "migrations").glob("[0-9][0-9][0-9][0-9]_*.sql")):
        if int(sql.name[:4]) > _LAST_SHARED_MIGRATION and pattern.search(sql.read_text("utf-8")):
            offenders.append(sql.name)
    assert offenders == []
