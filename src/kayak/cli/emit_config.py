"""``levels emit-config`` + ``levels show-config`` subcommands.

Phase 1 of `docs/done/PLAN_tier3_closeout.md` § T3.3: write the resolved
``KayakConfig`` to ``/etc/kayak/runtime-config.json`` (mode 0640
root:www-data) so PHP and any future consumers read a single
typed source of truth instead of each component re-doing
``getenv()`` calls.

The JSON file is the consumer surface; ``levels show-config`` prints
the same content to stdout for human inspection. Tests can override
the default output path via ``--out`` or the ``KAYAK_CONFIG_PATH`` env
override (production deploys never set the env override).

Secrets in ``KayakConfig`` are pydantic ``SecretStr`` fields;
``model_dump(mode="json")`` would mask them as ``"**********"``. We
manually unwrap via ``.get_secret_value()`` because the JSON file is
mode 0640 root:www-data — readable only by root and php-fpm.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from kayak.config import KayakConfig, require_explicit_site_url_for_publishable_dataset
from kayak.dataset.license import load_data_license
from kayak.dataset.site import load_site_config
from kayak.host import get_host_config

DEFAULT_OUTPUT_PATH = "/etc/kayak/runtime-config.json"
"""Where the JSON snapshot lives on a production host."""

DEFAULT_MODE = 0o640
"""File mode bits applied after the atomic rename."""

# Group that may read the runtime config: the PHP-FPM pool user. Since the
# 2026-11-27 hardening PHP runs as `kayak-web` (nginx stays www-data and no
# longer needs the config); fall back to www-data on hosts not yet migrated.
WEB_GROUPS = ("kayak-web", "www-data")
"""POSIX group that owns the file when running as root."""


def addArgs(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``emit-config`` and ``show-config`` subcommands."""
    emit = subparsers.add_parser(
        "emit-config",
        help="Write the resolved KayakConfig to /etc/kayak/runtime-config.json",
    )
    emit.set_defaults(func=emit_config)
    emit.add_argument(
        "--out",
        default=os.environ.get("KAYAK_CONFIG_PATH", DEFAULT_OUTPUT_PATH),
        help="Output JSON path (default: $KAYAK_CONFIG_PATH or %(default)s)",
    )
    emit.add_argument(
        "--dry-run",
        action="store_true",
        help="Write to stdout instead of the output path",
    )
    emit.add_argument(
        "--exclude-secrets",
        action="store_true",
        help="Drop every SecretStr field (type-based) — for a non-secret "
        "config copy/fingerprint that must never carry credentials",
    )

    show = subparsers.add_parser(
        "show-config",
        help="Print the resolved KayakConfig to stdout (table or JSON)",
    )
    show.set_defaults(func=show_config)
    show.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="Output format (default: %(default)s)",
    )


def _river_layout(cfg: KayakConfig) -> str | None:
    """Whether kayak.db still holds the editor tables: "single", "split", or None.

    None when it can't tell: no such file yet, not SQLite, or no river tables (a
    database before init-db).
    """
    try:
        url = make_url(cfg.database_url)
    except ArgumentError:
        return None
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    path = Path(url.database)
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if "reach" not in names:
        return None
    return "single" if "editor" in names else "split"


def _split_mode_keys(cfg: KayakConfig) -> dict[str, str]:
    """PHP's split-mode key (``editor_database_path``), or nothing for one database.

    PHP reads river data from the web snapshot in split mode, so split mode
    without ``WEB_DB_PATH`` is refused (docs/PLAN_db_split_web_readonly.md).

    The mode must also match kayak.db itself, since a mismatch takes every
    database page down: a one-database config after the split sends PHP to
    kayak.db, which has no editor tables and which kayak-web can no longer
    read; a split config after a rollback keeps PHP writing an editor.db
    nothing else reads. Both happen with a shell that didn't, or no longer
    should, export /etc/kayak/env's two settings.
    """
    layout = _river_layout(cfg)
    if cfg.editor_database_url is None:
        if layout == "split":
            raise RuntimeError(
                "kayak.db has no editor tables (it has been split), but EDITOR_DATABASE_URL "
                "is unset: this config would send PHP to kayak.db. Export /etc/kayak/env "
                "first: set -a; . /etc/kayak/env; set +a"
            )
        return {}
    if layout == "single":
        raise RuntimeError(
            "EDITOR_DATABASE_URL is set, but kayak.db still holds the editor tables (not "
            "split yet, or the split was undone). If this shell exported /etc/kayak/env "
            "before a rollback: unset WEB_DB_PATH EDITOR_DATABASE_URL"
        )
    if cfg.web_db_path is None:
        raise RuntimeError(
            "EDITOR_DATABASE_URL is set but WEB_DB_PATH is not: in split mode PHP "
            "reads river data from the web snapshot (docs/PLAN_db_split_web_readonly.md)"
        )
    return {"editor_database_path": cfg.editor_database_url.removeprefix("sqlite:///")}


def build_config_data(cfg: KayakConfig, *, exclude_secrets: bool = False) -> dict[str, Any]:
    """Render ``cfg`` as a JSON-serializable dict.

    ``model_dump(mode="json", exclude_none=True)`` is the base; we then
    walk the model's fields and, for any ``SecretStr`` value, either
    overwrite it with its plaintext form (the default — the canonical
    ``/etc/kayak/runtime-config.json`` PHP reads) or, with
    *exclude_secrets*, drop the field entirely. The drop is **type-based**
    (every ``SecretStr`` field), not name-based, so a caller that must
    retain or fingerprint the config without credentials cannot leak a
    future secret field regardless of its name (PR #190 live review).
    ``exclude_none`` keeps the JSON tight — fields that are ``None`` (most
    ``hc_*`` URLs on a dev box) are omitted rather than written as ``null``.

    Derived keys for PHP consumers are added at the end:
    - ``database_path``: the SQLite filesystem path, stripped of the
      ``sqlite:///`` URL prefix. PHP's PDO constructor wants a path,
      not a SQLAlchemy URL.
    - ``editor_database_path``: the same for ``EDITOR_DATABASE_URL``, which
      turns on PHP's split mode (separation C). PHP then reads river data from
      the snapshot at ``web_db_path``, so split mode without it is refused.
    """
    site_url_errors = require_explicit_site_url_for_publishable_dataset(cfg.dataset_dir)
    if site_url_errors:
        raise RuntimeError("; ".join(site_url_errors))

    data = cfg.model_dump(mode="json", exclude_none=True)
    for name in type(cfg).model_fields:
        if name not in data:
            continue
        raw = getattr(cfg, name)
        if isinstance(raw, SecretStr):
            if exclude_secrets:
                del data[name]
            else:
                data[name] = raw.get_secret_value()

    # The editor → kayak_data bridge worker (Tier 4) is Python-only. Its settings —
    # the GitHub App identity and especially the private-key file PATH — must never
    # reach the PHP-readable runtime JSON: PHP holds no git credential and has no
    # use for them, and the whole design keeps the bridge surface off the web tier.
    # model_dump() above is a blanket dump, so drop the group explicitly (by name —
    # these are plain str/int/Path/bool, not SecretStr, so the type-based guard
    # above does not catch them). Guarded by test_emit_config's bridge-exclusion test.
    for name in [k for k in data if k.startswith("editor_bridge_")]:
        del data[name]

    db_url = data.get("database_url")
    if isinstance(db_url, str) and db_url.startswith("sqlite:///"):
        data["database_path"] = db_url.removeprefix("sqlite:///")
    data.update(_split_mode_keys(cfg))

    try:
        # Resolved dataset site identity (S3a) so PHP reads branding from the same
        # typed source as the static build. Engine defaults when the dataset has no
        # site.yaml; a malformed one would already have failed validate-dataset.
        data["site"] = load_site_config(cfg.dataset_dir).model_dump(mode="json")
        # Resolved dataset data license (S3). PHP renders its public footer from the
        # same dataset.yaml value the static build and JSON metadata use.
        data["data_license"] = load_data_license(cfg.dataset_dir).as_config()
        # Host-owned CORS allow-list for status.php (S7 follow-up): which origins
        # may read /status.json cross-origin. Bridged from typed host config so the
        # PHP layer reads it from runtime-config.json like the rest of its config,
        # instead of hardcoding the domains. get_host_config() returns engine
        # defaults when /etc/kayak/host.yaml is absent (dev/CI), so it's always
        # populated; a malformed host.yaml raises ValueError, caught here so
        # emit-config reports a clean error rather than a traceback.
        data["allowed_origins"] = list(get_host_config().allowed_origins)
    except ValueError as e:
        raise RuntimeError(str(e)) from e

    return data


def _render_json(data: dict[str, Any]) -> str:
    """Stable serialization: sorted keys, 2-space indent, trailing newline."""
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _atomic_write(path: Path, content: str, mode: int = DEFAULT_MODE) -> None:
    """Write ``content`` to ``path`` atomically + apply mode/owner bits.

    The ``.tmp`` file lives in the SAME directory as the target so
    ``os.rename`` is atomic — rename across filesystems is NOT atomic
    and would leave a half-written file readable on failure. ``chown
    root:<web group>`` runs only when the process is root (production
    deploy via ``sudo -n``); in dev/test the file ends up caller-owned.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    if os.geteuid() == 0:
        for group in WEB_GROUPS:
            try:
                gid = grp.getgrnam(group).gr_gid
            except KeyError:
                continue
            os.chown(tmp, 0, gid)
            break
        # Neither group present (custom host): leave default ownership.
    os.replace(tmp, path)


def emit_config(args: argparse.Namespace) -> None:
    """Write the resolved KayakConfig JSON snapshot."""
    cfg = KayakConfig()
    try:
        data = build_config_data(cfg, exclude_secrets=getattr(args, "exclude_secrets", False))
    except RuntimeError as e:
        print(f"ERROR: emit-config failed: {e}", file=sys.stderr)
        sys.exit(1)
    content = _render_json(data)

    if args.dry_run:
        sys.stdout.write(content)
        return

    out_path = Path(args.out)
    if out_path.exists() and out_path.read_text(encoding="utf-8") == content:
        print(f"{out_path}: unchanged")
        return

    _atomic_write(out_path, content)
    print(f"{out_path}: updated")


def show_config(args: argparse.Namespace) -> None:
    """Print the resolved KayakConfig to stdout for human inspection."""
    cfg = KayakConfig()
    try:
        data = build_config_data(cfg)
    except RuntimeError as e:
        print(f"ERROR: show-config failed: {e}", file=sys.stderr)
        sys.exit(1)

    if args.format == "json":
        sys.stdout.write(_render_json(data))
        return

    # Table mode: align field names + values in two columns. Fields
    # present in the model but absent from ``data`` (because their value
    # is ``None``) are shown as ``(unset)`` so the human reader sees the
    # full surface, not just the populated subset.
    width = max(len(name) for name in type(cfg).model_fields)
    for name in type(cfg).model_fields:
        if name in data:
            rendered = data[name]
            if isinstance(rendered, list):
                rendered = ", ".join(str(x) for x in rendered) or "(empty list)"
            print(f"  {name:<{width}}  {rendered}")
        else:
            print(f"  {name:<{width}}  (unset)")
