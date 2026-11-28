#!/usr/bin/env bash
# Regenerate the files derived from pyproject.toml and uv.lock, or, with
# --check, fail if any is out of date.
#
#   requirements-prod.lock   uv.lock's runtime deps, hash-pinned. kayak-deploy
#                            installs the release venv from it (#190).
#   requirements-build.lock  [build-system].requires, hash-pinned. kayak-deploy
#                            builds the wheel from it with --no-build-isolation.
#   .pre-commit-config.yaml  the ruff and mypy hook revs, which must equal the
#                            versions uv.lock pins (tests/test_dependency_pins.py).
#                            Dependabot bumps uv.lock but not these.
#
# CI's drift check (ci.yml), the Dependabot lock-export workflow
# (dependabot-locks.yml) and people all run this, so they agree byte for byte.
# uv writes its own command line into each file's header, so the two commands
# below are part of the files' content: change one only together with a
# regeneration of its file.
set -euo pipefail

mode="write"
case "${1:-}" in
    "") ;;
    --check) mode="check" ;;
    *)
        echo "usage: $(basename "$0") [--check]" >&2
        exit 2
        ;;
esac

cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

uv export --no-dev --no-emit-project --format requirements-txt -q >"$tmp/requirements-prod.lock"
python3 -c "import tomllib; print(chr(10).join(tomllib.load(open('pyproject.toml','rb'))['build-system']['requires']))" |
    uv pip compile --generate-hashes -q - >"$tmp/requirements-build.lock"
python3 - "$tmp/.pre-commit-config.yaml" <<'PY'
import re, sys, tomllib
pins = {p["name"]: p["version"] for p in tomllib.load(open("uv.lock", "rb"))["package"]}
text = open(".pre-commit-config.yaml", encoding="utf-8").read()
for repo, pkg in (("astral-sh/ruff-pre-commit", "ruff"), ("pre-commit/mirrors-mypy", "mypy")):
    text, n = re.subn(
        rf"(repo: https://github\.com/{re.escape(repo)}\n\s+rev: )v\S+",
        rf"\g<1>v{pins[pkg]}",
        text,
    )
    if n != 1:
        sys.exit(f"regen-locks.sh: expected one {repo} hook in .pre-commit-config.yaml, found {n}")
open(sys.argv[1], "w", encoding="utf-8").write(text)
PY

rc=0
for f in requirements-prod.lock requirements-build.lock .pre-commit-config.yaml; do
    if [ "$mode" = check ]; then
        if ! diff -u "$f" "$tmp/$f"; then
            echo "::error file=$f::$f is out of date; regenerate it with scripts/regen-locks.sh"
            rc=1
        fi
    elif ! cmp -s "$f" "$tmp/$f"; then
        cp "$tmp/$f" "$f"
        echo "updated $f"
    fi
done
exit "$rc"
