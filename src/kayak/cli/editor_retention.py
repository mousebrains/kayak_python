"""Retention purge for editor_session, editor_magic_link, mail_send_log and
never-verified editor rows.

Usage:
    levels editor-retention                # commit (default)
    levels editor-retention --dry-run      # print counts only
    levels editor-retention --days 180     # override 90-day window

Per `docs/security/decisions.md` D-T4.3:
- 4.3b: editor_magic_link rows where expires_at < now - 90 days → DELETE.
  Conventional incident-discovery window for credential issuance logs.
- 4.3c: editor_session rows where expires_at < now - 90 days → DELETE.
  No FK references editor_session.id, so hard-delete is safe.
- mail_send_log rows older than MAIL_SEND_LOG_KEEP_DAYS (7) → DELETE.
  Only the global outbound-mail caps (PHP includes/mail_quota.php, hourly
  and daily windows) read them, so a week is ample; keeping them short
  also keeps the stored requester IPs short-lived. Independent of --days.
- editor rows still 'pending' that NEVER signed in (last_login_at NULL),
  created more than UNVERIFIED_EDITOR_KEEP_DAYS (30) ago, with no
  change_request rows → DELETE (with their magic links). issue_magic_link()
  creates the row when a link is REQUESTED, before the address is proven,
  so anonymous requests otherwise grow the table without bound and bury
  real sign-ups in admin (hardening review 2026-11-27). Approved, banned
  and maintainer rows are never touched. Independent of --days.
- 4.3a (edit_history.changed_by) is OUT OF SCOPE for this command — that
  field's PII linkage is severed at editor-row deletion time, not via
  retention decay. See `levels delete-editor`.

Intended cadence: daily via kayak-editor-retention.timer.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select

from kayak.db.engine import get_session
from kayak.db.models import (
    ChangeRequest,
    Editor,
    EditorMagicLink,
    EditorSession,
    EditorStatus,
    MailSendLog,
)

MAIL_SEND_LOG_KEEP_DAYS = 7
UNVERIFIED_EDITOR_KEEP_DAYS = 30

logger = logging.getLogger(__name__)


def addArgs(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "editor-retention",
        help="Purge expired editor_session + editor_magic_link rows (per D-T4.3)",
    )
    parser.set_defaults(func=editor_retention)
    parser.add_argument(
        "--days",
        type=int,
        default=90,
        help="Delete rows whose expires_at is older than this many days ago (default: 90)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print counts only; do not delete",
    )


def editor_retention(args: argparse.Namespace) -> None:
    if args.days < 1:
        raise ValueError("--days must be >= 1")

    now = datetime.now(UTC).replace(tzinfo=None)
    cutoff = now - timedelta(days=args.days)
    mail_cutoff = now - timedelta(days=MAIL_SEND_LOG_KEEP_DAYS)
    unverified_cutoff = now - timedelta(days=UNVERIFIED_EDITOR_KEEP_DAYS)
    logger.info(
        "editor-retention cutoff: expires_at < %s (%d days ago)",
        cutoff.isoformat(),
        args.days,
    )

    unverified = (
        Editor.status == EditorStatus.pending,
        Editor.last_login_at.is_(None),
        Editor.created_at < unverified_cutoff,
        ~select(ChangeRequest.id).where(ChangeRequest.editor_id == Editor.id).exists(),
    )

    session = get_session()
    try:
        n_links = session.execute(
            select(func.count())
            .select_from(EditorMagicLink)
            .where(EditorMagicLink.expires_at < cutoff)
        ).scalar_one()
        n_sessions = session.execute(
            select(func.count()).select_from(EditorSession).where(EditorSession.expires_at < cutoff)
        ).scalar_one()
        n_mail = session.execute(
            select(func.count())
            .select_from(MailSendLog)
            .where(MailSendLog.created_at < mail_cutoff)
        ).scalar_one()
        n_unverified = session.execute(
            select(func.count()).select_from(Editor).where(*unverified)
        ).scalar_one()

        logger.info(
            "would delete: %d magic-link rows, %d session rows, %d mail-log rows, "
            "%d unverified editors",
            n_links,
            n_sessions,
            n_mail,
            n_unverified,
        )

        if args.dry_run:
            print(
                f"[DRY RUN] cutoff={cutoff.isoformat()}: "
                f"{n_links} magic-link rows, {n_sessions} session rows, "
                f"{n_mail} mail-log rows, {n_unverified} unverified editors would be deleted"
            )
            return

        if n_links:
            session.execute(delete(EditorMagicLink).where(EditorMagicLink.expires_at < cutoff))
        if n_sessions:
            session.execute(delete(EditorSession).where(EditorSession.expires_at < cutoff))
        if n_mail:
            session.execute(delete(MailSendLog).where(MailSendLog.created_at < mail_cutoff))
        if n_unverified:
            ids = [row[0] for row in session.execute(select(Editor.id).where(*unverified)).all()]
            # Delete their magic links explicitly so the purge does not depend
            # on SQLite foreign_keys being ON for the ON DELETE CASCADE.
            session.execute(delete(EditorMagicLink).where(EditorMagicLink.editor_id.in_(ids)))
            session.execute(delete(Editor).where(Editor.id.in_(ids)))
        session.commit()
        logger.info(
            "deleted %d magic-link rows, %d session rows, %d mail-log rows, %d unverified editors",
            n_links,
            n_sessions,
            n_mail,
            n_unverified,
        )
        print(
            f"editor-retention: deleted {n_links} magic-link rows, "
            f"{n_sessions} session rows (cutoff {cutoff.isoformat()}), "
            f"{n_mail} mail-log rows (cutoff {mail_cutoff.isoformat()}), "
            f"{n_unverified} unverified editors (cutoff {unverified_cutoff.isoformat()})"
        )
    finally:
        session.close()
