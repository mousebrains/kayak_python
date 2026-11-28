"""Guards for scripts/regen-locks.sh and the Dependabot lock export workflow.

uv writes its own command line into each exported lock's header, so CI's drift
check and the workflow that repairs Dependabot PRs must run the same commands
or they would disagree byte for byte. Both call the one script; these tests keep
it that way, and pin the workflow's security split: the job that can write runs
only GitHub's own actions, pinned by commit.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, cast

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "regen-locks.sh"
_WORKFLOWS = _ROOT / ".github" / "workflows"


def _workflow(name: str) -> dict[Any, Any]:
    # dict[Any, ...]: PyYAML reads a workflow's bare `on:` key as True.
    return cast(dict[Any, Any], yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8")))


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], job.get("steps", []))


def test_unknown_argument_is_a_usage_error() -> None:
    result = subprocess.run(
        ["bash", str(_SCRIPT), "--bogus"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "usage:" in result.stderr


def test_ci_drift_check_runs_the_script_and_no_inline_export() -> None:
    ci_text = (_WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    runs = [str(s.get("run", "")) for s in _steps(_workflow("ci.yml")["jobs"]["test"])]
    assert "scripts/regen-locks.sh --check" in runs
    # A second, inline copy of the commands is how the two would drift apart.
    assert not re.search(r"^\s*[^#\s].*\buv (export|pip compile)\b", ci_text, re.MULTILINE)


def test_lock_workflow_runs_the_script() -> None:
    jobs = _workflow("dependabot-locks.yml")["jobs"]
    assert "scripts/regen-locks.sh" in [s.get("run") for s in _steps(jobs["regenerate"])]


def test_lock_workflow_keeps_the_write_token_away_from_third_party_code() -> None:
    wf = _workflow("dependabot-locks.yml")
    assert wf["permissions"] == {}, "the workflow-level token must grant nothing"
    for name, job in wf["jobs"].items():
        perms = job.get("permissions", {})
        writes = {k for k, v in perms.items() if v == "write"}
        uses = [str(s["uses"]) for s in _steps(job) if "uses" in s]
        for ref in uses:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), (
                f"{name}: {ref} is not pinned to a commit SHA"
            )
        if writes:
            third_party = [u for u in uses if not u.startswith("actions/")]
            assert third_party == [], f"{name} can write {writes} but runs {third_party}"
    assert not {k for k, v in wf["jobs"]["regenerate"]["permissions"].items() if v == "write"}, (
        "the job that installs uv and resolves from PyPI must stay read-only"
    )


def test_lock_workflow_commit_lets_dependabot_keep_rebasing() -> None:
    """Without the marker Dependabot stops rebasing a PR once anyone else pushes to it."""
    runs = "\n".join(
        str(s.get("run", "")) for s in _steps(_workflow("dependabot-locks.yml")["jobs"]["push"])
    )
    assert "[dependabot skip]" in runs
    assert "git push origin" in runs and "--force" not in runs


def test_workflow_and_script_agree_on_the_files_they_own() -> None:
    """The script's file list, the workflow's diff, its patch allowlist and its commit match.

    A file the script starts writing but the workflow doesn't carry would be
    regenerated and then refused (or silently left out of the commit).
    """
    script = _SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"^for f in ([^;]+); do", script, re.MULTILINE)
    assert m, "regen-locks.sh's `for f in ...` loop not found"
    owned = set(m.group(1).split())
    runs = "\n".join(
        str(s.get("run", ""))
        for job in _workflow("dependabot-locks.yml")["jobs"].values()
        for s in _steps(job)
    )
    diff = re.search(r"git diff --binary -- ([^>]+)>", runs)
    commit = re.search(r"commit -q -F - -- ([^<]+)<<", runs)
    allowed = re.search(r"^\s*([\w.|\s-]+)\) ;;$", runs, re.MULTILINE)
    assert diff and commit and allowed
    assert set(diff.group(1).split()) == owned
    assert set(commit.group(1).split()) == owned
    assert {f.strip() for f in allowed.group(1).split("|")} == owned
