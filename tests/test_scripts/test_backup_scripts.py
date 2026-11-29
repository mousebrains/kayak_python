"""Fail-closed knob guards in the backup shell scripts (S8, PR #189 review P1).

The guards sit BEFORE any rclone copy/delete and before ``mapfile``, so these
tests run on any bash (including the dev Mac's 3.2): a bad knob must abort the
script without invoking rclone at all — KEEP=0 reaching the prune loop would
delete every offsite backup.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_OFFSITE = _REPO / "systemd" / "kayak-backup-offsite.sh"
_HOURLY = _REPO / "systemd" / "kayak-backup-hourly.sh"


def _run_with_rclone_shim(
    script: Path, env_overrides: dict[str, str], tmp_path: Path
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run *script* with a PATH-front rclone shim that records invocations."""
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    calls = tmp_path / "rclone-calls.log"
    shim = shim_dir / "rclone"
    shim.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 0\n')
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    env = {
        **os.environ,
        **env_overrides,
        "PATH": f"{shim_dir}:{os.environ['PATH']}",
        # Keep the script from sourcing a real host's /etc/kayak/env values
        # over the test's: the overrides land AFTER the source line via env.
        "KAYAK_HOME": str(tmp_path),
    }
    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
    )
    return proc, calls


# (empty string is NOT here: ${VAR:-default} treats empty as unset -> 26.)
@pytest.mark.parametrize("bad_keep", ["0", "-3", "abc", "1.5"])
def test_offsite_aborts_on_bad_keep_before_any_rclone(bad_keep, tmp_path: Path) -> None:
    proc, calls = _run_with_rclone_shim(_OFFSITE, {"KAYAK_OFFSITE_KEEP": bad_keep}, tmp_path)
    assert proc.returncode != 0
    assert "positive integer" in proc.stderr
    assert not calls.exists(), "no rclone invocation may precede the guard"


def test_offsite_aborts_on_colon_remote(tmp_path: Path) -> None:
    proc, calls = _run_with_rclone_shim(
        _OFFSITE, {"KAYAK_OFFSITE_REMOTE": "gdrive-crypt:"}, tmp_path
    )
    assert proc.returncode != 0
    assert "no colon" in proc.stderr
    assert not calls.exists()


def test_offsite_aborts_on_relative_backup_dir(tmp_path: Path) -> None:
    proc, calls = _run_with_rclone_shim(
        _OFFSITE, {"KAYAK_BACKUP_DIR": "relative/backups"}, tmp_path
    )
    assert proc.returncode != 0
    assert "absolute path" in proc.stderr
    assert not calls.exists()


def test_hourly_aborts_on_relative_backup_dir(tmp_path: Path) -> None:
    proc, _ = _run_with_rclone_shim(_HOURLY, {"KAYAK_BACKUP_DIR": "relative/backups"}, tmp_path)
    assert proc.returncode != 0
    assert "absolute path" in proc.stderr


# --- split mode (separation C): editor.db is backed up beside kayak.db --------

_WEEKLY = _REPO / "systemd" / "kayak-backup-weekly.sh"


def _bash4() -> str:
    """A bash with mapfile (4+); the dev Mac's /bin/bash is 3.2, so skip there."""
    import shutil

    for cand in (
        shutil.which("bash"),
        "/opt/homebrew/bin/bash",
        "/usr/local/bin/bash",
        "/bin/bash",
    ):
        if cand and Path(cand).exists():
            major = subprocess.run(
                [cand, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
            ).stdout.strip()
            if major.isdigit() and int(major) >= 4:
                return cand
    pytest.skip("needs bash >= 4 for mapfile (macOS /bin/bash is 3.2); CI runs this")


def _make_db(path: Path, table: str) -> Path:
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute(f"INSERT INTO {table} (v) VALUES ('x')")
    con.commit()
    con.close()
    return path


def _run_backup(
    script: Path,
    tmp_path: Path,
    *,
    editor_url: str | None,
    shim: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    backups = tmp_path / "backups"
    backups.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "KAYAK_HOME": str(tmp_path),
        "SQLITE_PATH": str(_make_db(tmp_path / "kayak.db", "reach")),
        "KAYAK_BACKUP_DIR": str(backups),
    }
    env.pop("EDITOR_DATABASE_URL", None)
    env.update(extra_env or {})
    if editor_url is not None:
        env["EDITOR_DATABASE_URL"] = editor_url
    if shim is not None:
        shim_dir = tmp_path / "shim"
        shim_dir.mkdir(exist_ok=True)
        (shim_dir / "rclone").write_text(shim)
        (shim_dir / "rclone").chmod(0o755)
        env["PATH"] = f"{shim_dir}:{os.environ['PATH']}"
    proc = subprocess.run(
        [_bash4(), str(script)], env=env, capture_output=True, text=True, timeout=60
    )
    return proc, backups


def _restored_rows(gz: Path, table: str) -> list[tuple]:
    import gzip
    import sqlite3

    raw = gz.with_suffix("")
    raw.write_bytes(gzip.decompress(gz.read_bytes()))
    con = sqlite3.connect(raw)
    rows = con.execute(f"SELECT v FROM {table}").fetchall()
    con.close()
    return rows


def test_hourly_backs_up_the_editor_db_in_split_mode(tmp_path: Path) -> None:
    editor = _make_db(tmp_path / "editor.db", "editor")
    proc, backups = _run_backup(_HOURLY, tmp_path, editor_url=f"sqlite:///{editor}")
    assert proc.returncode == 0, proc.stderr
    (eb,) = backups.glob("editor-hourly-*.db.gz")
    assert _restored_rows(eb, "editor") == [("x",)]
    assert len(list(backups.glob("hourly-*.db.gz"))) == 1


def test_hourly_backs_up_only_kayak_db_without_split_mode(tmp_path: Path) -> None:
    proc, backups = _run_backup(_HOURLY, tmp_path, editor_url=None)
    assert proc.returncode == 0, proc.stderr
    assert not list(backups.glob("editor-*"))


def test_hourly_fails_when_the_configured_editor_db_is_missing(tmp_path: Path) -> None:
    proc, _ = _run_backup(_HOURLY, tmp_path, editor_url=f"sqlite:///{tmp_path / 'gone.db'}")
    assert proc.returncode != 0
    assert "editor database not found" in proc.stderr


def test_hourly_keeps_twelve_editor_backups(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    for day in range(1, 14):  # 13 older ones, all from 2020
        (backups / f"editor-hourly-202001{day:02d}T000000Z.db.gz").write_bytes(b"old")
    editor = _make_db(tmp_path / "editor.db", "editor")
    proc, _ = _run_backup(_HOURLY, tmp_path, editor_url=f"sqlite:///{editor}")
    assert proc.returncode == 0, proc.stderr
    kept = sorted(p.name for p in backups.glob("editor-hourly-*.db.gz"))
    assert len(kept) == 12
    assert "editor-hourly-20200101T000000Z.db.gz" not in kept


def test_weekly_backs_up_the_editor_db_in_split_mode(tmp_path: Path) -> None:
    editor = _make_db(tmp_path / "editor.db", "editor")
    proc, backups = _run_backup(_WEEKLY, tmp_path, editor_url=f"sqlite:///{editor}")
    assert proc.returncode == 0, proc.stderr
    (eb,) = backups.glob("editor-backup-*.db.gz")
    assert _restored_rows(eb, "editor") == [("x",)]


def test_offsite_ships_the_newest_editor_backup(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "backup-20261101T000000Z.db.gz").write_bytes(b"river")
    (backups / "editor-backup-20261025T000000Z.db.gz").write_bytes(b"older")
    (backups / "editor-backup-20261101T000000Z.db.gz").write_bytes(b"newest")
    calls = tmp_path / "rclone-calls.log"
    shim = (
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        'case "$1" in listremotes) echo "gdrive-crypt:" ;; esac\n'
        "exit 0\n"
    )
    proc, _ = _run_backup(_OFFSITE, tmp_path, editor_url=None, shim=shim)
    assert proc.returncode == 0, proc.stderr
    log = calls.read_text()
    assert f"copy {backups}/editor-backup-20261101T000000Z.db.gz gdrive-crypt:" in log
    assert "editor-backup-20261025" not in log


def test_weekly_keeps_the_newest_four_of_each(tmp_path: Path) -> None:
    # It used to thin to positions 0, 1, 3, 5, which kept only two: every copy
    # moves down one place per run, so the one at 2 never reached 3.
    backups = tmp_path / "backups"
    backups.mkdir()
    for day in range(1, 7):  # six older ones of each, all from 2020
        (backups / f"backup-202001{day:02d}T000000Z.db.gz").write_bytes(b"old")
        (backups / f"editor-backup-202001{day:02d}T000000Z.db.gz").write_bytes(b"old")
    editor = _make_db(tmp_path / "editor.db", "editor")
    proc, _ = _run_backup(_WEEKLY, tmp_path, editor_url=f"sqlite:///{editor}")
    assert proc.returncode == 0, proc.stderr
    for prefix in ("backup-", "editor-backup-"):
        kept = sorted(p.name for p in backups.glob(f"{prefix}*.db.gz"))
        assert len(kept) == 4, (prefix, kept)
        assert f"{prefix}20200103T000000Z.db.gz" not in kept  # oldest three went
        assert f"{prefix}20200104T000000Z.db.gz" in kept


def test_weekly_still_succeeds_when_the_editor_db_is_missing(tmp_path: Path) -> None:
    # Failing would also skip kayak.db's off-site copy (OnSuccess= chain); the
    # hourly backup is the one that fails, and alerts, on a missing editor.db.
    proc, backups = _run_backup(_WEEKLY, tmp_path, editor_url=f"sqlite:///{tmp_path / 'gone.db'}")
    assert proc.returncode == 0, proc.stderr
    assert "editor database not found" in proc.stderr
    assert len(list(backups.glob("backup-*.db.gz"))) == 1


def test_offsite_prunes_old_editor_copies_without_a_new_one(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "backup-20261101T000000Z.db.gz").write_bytes(b"river")
    calls = tmp_path / "rclone-calls.log"
    old = "\n".join(f"editor-backup-2025{m:02d}01T000000Z.db.gz" for m in range(1, 13))
    shim = (
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        'case "$1" in\n'
        '  listremotes) echo "gdrive-crypt:" ;;\n'
        f'  lsf) case "$*" in *editor-backup*) printf \'%s\\n\' "{old}" ;; esac ;;\n'
        "esac\n"
        "exit 0\n"
    )
    env_keep = {"KAYAK_OFFSITE_KEEP": "10"}
    proc, _ = _run_backup(_OFFSITE, tmp_path, editor_url=None, shim=shim, extra_env=env_keep)
    assert proc.returncode == 0, proc.stderr
    log = calls.read_text()
    assert "delete gdrive-crypt:editor-backup-20250101T000000Z.db.gz" in log
    assert "delete gdrive-crypt:editor-backup-20250201T000000Z.db.gz" in log
    # Match the file prefix, not "editor": tmp_path, in the copy line, is named
    # after this test.
    deletes = [ln for ln in log.splitlines() if ln.startswith("delete") and "editor-backup-" in ln]
    assert len(deletes) == 2, deletes  # 12 off-site, keep 10
    copies = [ln for ln in log.splitlines() if ln.startswith("copy ")]
    assert copies and not [ln for ln in copies if "/editor-backup-" in ln], copies
