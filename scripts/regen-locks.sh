#!/usr/bin/env bash
# Regenerate the two lock files exported from pyproject.toml and uv.lock, or,
# with --check, fail if either is out of date.
#
#   requirements-prod.lock   uv.lock's runtime deps, hash-pinned. kayak-deploy
#                            installs the release venv from it (#190).
#   requirements-build.lock  [build-system].requires, hash-pinned. kayak-deploy
#                            builds the wheel from it with --no-build-isolation.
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

rc=0
for f in requirements-prod.lock requirements-build.lock; do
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
