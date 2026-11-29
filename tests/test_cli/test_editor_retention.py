"""Tests for the ``levels editor-retention`` CLI."""

from __future__ import annotations

import hashlib
import os
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from kayak.cli.editor_retention import MAIL_SEND_LOG_KEEP_DAYS, editor_retention
from kayak.db.models import EditorMagicLink, EditorSession, MailSendLog


# Run every test here in both database layouts: one file, and split mode
# (EDITOR_DATABASE_URL), where the editor tables live in their own database.
@pytest.fixture
def session(both_modes_session):
    return both_modes_session


def _run(session, days: int = 90, dry_run: bool = False) -> None:
    args = Namespace(days=days, dry_run=dry_run)
    with (
        patch("kayak.cli.editor_retention.get_session", return_value=session),
        patch.object(session, "close", lambda: None),
        patch.object(session, "commit", session.flush),
    ):
        editor_retention(args)


def _mk_session(session, editor, *, expires_at: datetime) -> EditorSession:
    es = EditorSession(
        editor_id=editor.id,
        token_hash=hashlib.sha256(os.urandom(32)).hexdigest(),
        expires_at=expires_at,
        ip="127.0.0.1",
        user_agent="test-agent",
    )
    session.add(es)
    session.flush()
    return es


def _mk_magic_link(session, editor, *, expires_at: datetime) -> EditorMagicLink:
    ml = EditorMagicLink(
        editor_id=editor.id,
        token_hash=hashlib.sha256(os.urandom(32)).hexdigest(),
        expires_at=expires_at,
        ip_issued="127.0.0.1",
    )
    session.add(ml)
    session.flush()
    return ml


def test_purges_old_session_rows(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    old = _mk_session(session, editor, expires_at=now - timedelta(days=100))
    new = _mk_session(session, editor, expires_at=now - timedelta(days=10))
    old_id, new_id = old.id, new.id

    _run(session, days=90)

    remaining = {row[0] for row in session.execute(select(EditorSession.id)).all()}
    assert old_id not in remaining
    assert new_id in remaining


def test_purges_old_magic_link_rows(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    old = _mk_magic_link(session, editor, expires_at=now - timedelta(days=100))
    new = _mk_magic_link(session, editor, expires_at=now - timedelta(days=1))
    old_id, new_id = old.id, new.id

    _run(session, days=90)

    remaining = {row[0] for row in session.execute(select(EditorMagicLink.id)).all()}
    assert old_id not in remaining
    assert new_id in remaining


def test_dry_run_does_not_delete(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    _mk_session(session, editor, expires_at=now - timedelta(days=200))
    _mk_magic_link(session, editor, expires_at=now - timedelta(days=200))

    _run(session, days=90, dry_run=True)

    n_sess = session.execute(select(EditorSession)).all()
    n_ml = session.execute(select(EditorMagicLink)).all()
    assert len(n_sess) == 1
    assert len(n_ml) == 1


def test_custom_days_window(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    a = _mk_session(session, editor, expires_at=now - timedelta(days=200))
    b = _mk_session(session, editor, expires_at=now - timedelta(days=120))
    c = _mk_session(session, editor, expires_at=now - timedelta(days=30))

    _run(session, days=150)  # only delete things older than 150 days

    remaining = {row[0] for row in session.execute(select(EditorSession.id)).all()}
    # `a` (200d old) is purged; `b` (120d) and `c` (30d) survive.
    assert a.id not in remaining
    assert b.id in remaining
    assert c.id in remaining


def test_rejects_invalid_days(session, editor):
    with pytest.raises(ValueError):
        _run(session, days=0)


def test_purges_old_mail_send_log_rows_independent_of_days(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    old = MailSendLog(
        kind="login", ip="127.0.0.1", created_at=now - timedelta(days=MAIL_SEND_LOG_KEEP_DAYS + 1)
    )
    new = MailSendLog(kind="contact", ip="127.0.0.1", created_at=now - timedelta(hours=1))
    session.add_all([old, new])
    session.flush()
    old_id, new_id = old.id, new.id

    # --days governs magic-link/session retention only; mail-log keeps 7 days.
    _run(session, days=365)

    remaining = {row[0] for row in session.execute(select(MailSendLog.id)).all()}
    assert old_id not in remaining
    assert new_id in remaining


def test_dry_run_keeps_mail_send_log(session, editor):
    now = datetime.now(UTC).replace(tzinfo=None)
    old = MailSendLog(kind="login", ip=None, created_at=now - timedelta(days=30))
    session.add(old)
    session.flush()
    old_id = old.id

    _run(session, dry_run=True)

    remaining = {row[0] for row in session.execute(select(MailSendLog.id)).all()}
    assert old_id in remaining


def _mk_editor(session, email, status, *, age_days, logged_in=False):
    from kayak.db.models import Editor

    now = datetime.now(UTC).replace(tzinfo=None)
    ed = Editor(
        email=email,
        status=status,
        created_at=now - timedelta(days=age_days),
        last_login_at=now if logged_in else None,
    )
    session.add(ed)
    session.flush()
    return ed


def test_purges_only_old_never_verified_pending_editors(session):
    from kayak.cli.editor_retention import UNVERIFIED_EDITOR_KEEP_DAYS
    from kayak.db.models import ChangeRequest, ChangeTarget, Editor, EditorStatus

    old = UNVERIFIED_EDITOR_KEEP_DAYS + 5
    stale = _mk_editor(session, "stale@example.com", EditorStatus.pending, age_days=old)
    ml = _mk_magic_link(session, stale, expires_at=datetime.now(UTC).replace(tzinfo=None))
    recent = _mk_editor(session, "recent@example.com", EditorStatus.pending, age_days=2)
    verified = _mk_editor(
        session, "verified@example.com", EditorStatus.pending, age_days=old, logged_in=True
    )
    approved = _mk_editor(session, "approved@example.com", EditorStatus.full, age_days=old)
    with_cr = _mk_editor(session, "proposer@example.com", EditorStatus.pending, age_days=old)
    session.add(
        ChangeRequest(
            target_type=next(iter(ChangeTarget)),
            target_id=1,
            editor_id=with_cr.id,
            payload_json="{}",
        )
    )
    session.flush()
    stale_id, ml_id = stale.id, ml.id
    keep = {recent.id, verified.id, approved.id, with_cr.id}

    _run(session)

    remaining = {row[0] for row in session.execute(select(Editor.id)).all()}
    assert stale_id not in remaining
    assert keep <= remaining
    links = {row[0] for row in session.execute(select(EditorMagicLink.id)).all()}
    assert ml_id not in links


def test_dry_run_keeps_unverified_editors(session):
    from kayak.db.models import Editor, EditorStatus

    stale = _mk_editor(session, "stale2@example.com", EditorStatus.pending, age_days=400)
    stale_id = stale.id
    _run(session, dry_run=True)
    assert stale_id in {row[0] for row in session.execute(select(Editor.id)).all()}
