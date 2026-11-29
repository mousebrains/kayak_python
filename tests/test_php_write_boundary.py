"""PHP may write only the editor tables (separation C).

In split mode PHP's `main` is the read-only river snapshot, so a PHP write to
any other table fails in production, and only there: the tests open the
snapshot writable or not at all on most paths. This reads every string literal
in the PHP code with PHP's own tokenizer (so comments and prose don't count)
and checks each SQL write's table against ``models.EDITOR_TABLES``, the list
split mode routes to editor.db. The Python side's equivalent is
tests/test_writer_boundary.py.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from kayak.db.models import EDITOR_TABLES

_PHP_DIR = Path(__file__).resolve().parent.parent / "src" / "kayak" / "web" / "php"

# The string literals of each file given, as JSON {path: "lit1\nlit2..."}.
_TOKENIZE = r"""
$out = [];
foreach (array_slice($argv, 1) as $f) {
    $parts = [];
    foreach (token_get_all(file_get_contents($f)) as $t) {
        if (is_array($t) && in_array($t[0], [T_CONSTANT_ENCAPSED_STRING, T_ENCAPSED_AND_WHITESPACE], true)) {
            $parts[] = $t[1];
        }
    }
    $out[$f] = implode("\n", $parts);
}
echo json_encode($out);
"""

# SQL writes, upper-case as this codebase writes SQL. "DO UPDATE SET" is an
# upsert's conflict clause, not a table.
_WRITE = re.compile(
    r"(?<!DO )\b(?:INSERT(?:\s+OR\s+[A-Z]+)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM"
    r"|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|ALTER\s+TABLE)"
    r"\s+[\"`]?(?:main\.|ed\.)?([A-Za-z_][A-Za-z0-9_]*)"
)


def _php_writes() -> dict[str, set[str]]:
    php = shutil.which("php")
    if php is None:
        pytest.skip("needs the php CLI (CI's test job has it)")
    files = sorted(str(p) for p in _PHP_DIR.rglob("*.php"))
    out = subprocess.run(
        [php, "-r", _TOKENIZE, *files], capture_output=True, text=True, check=True, timeout=60
    ).stdout
    writes: dict[str, set[str]] = {}
    for path, literals in json.loads(out).items():
        for table in _WRITE.findall(literals):
            if table != "SET":
                writes.setdefault(table, set()).add(str(Path(path).relative_to(_PHP_DIR)))
    return writes


def test_php_writes_only_editor_tables() -> None:
    writes = _php_writes()
    outside = {t: sorted(f) for t, f in writes.items() if t not in EDITOR_TABLES}
    assert not outside, (
        "PHP writes tables that split mode keeps in the read-only river snapshot; "
        f"in production these writes fail: {outside}"
    )


def test_the_scan_sees_the_known_writes() -> None:
    # Guards the guard: a tokenizer or regex that finds nothing would pass above.
    writes = _php_writes()
    assert {"editor", "editor_session", "change_request", "mail_send_log"} <= writes.keys()
