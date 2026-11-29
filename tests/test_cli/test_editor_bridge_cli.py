"""CLI coverage for ``levels editor-bridge`` (status + the disabled run-once gate)."""

from __future__ import annotations

from argparse import Namespace

import pytest

from kayak.cli import editor_bridge as cli
from kayak.config import KayakConfig
from kayak.db.models import BridgeState, ChangeRequest, ChangeRequestBridge, ChangeTarget
from kayak.editor_bridge.worker import RowOutcome


# Run every test here in both database layouts: one file, and split mode
# (EDITOR_DATABASE_URL), where the editor tables live in their own database.
@pytest.fixture
def session(both_modes_session):
    return both_modes_session


def test_run_once_disabled_is_clean_noop(monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=False))
    rc = cli.cmd_run_once(Namespace(limit=10))
    assert rc == 0
    assert "disabled" in capsys.readouterr().out


def test_run_once_escalates_exit_code_on_infra_error(monkeypatch, session):
    # The safety-critical wire: an escalating outcome (infra failure) must make
    # cmd_run_once exit non-zero so the systemd OnFailure chain alerts.
    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=True))
    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(
        cli.worker,
        "run_once",
        lambda *a, **k: [RowOutcome(1, 1, "queued", "infra error", escalate=True)],
    )
    assert cli.cmd_run_once(Namespace(limit=10)) == 1


def test_status_prints_counts_by_state(session, editor, monkeypatch, capsys):
    cr = ChangeRequest(
        target_type=ChangeTarget.reach,
        target_id=1,
        editor_id=editor.id,
        payload_json="{}",
        status="approved",
    )
    session.add(cr)
    session.flush()
    session.add(ChangeRequestBridge(change_request_id=cr.id, state=BridgeState.queued))
    session.flush()

    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    cli.cmd_status(Namespace())

    out = capsys.readouterr().out
    assert "queued" in out
    assert "1" in out


def test_reconcile_disabled_is_noop(monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=False))
    assert cli.cmd_reconcile(Namespace()) == 0
    assert "disabled" in capsys.readouterr().out


def test_reconcile_escalates_on_read_failure(monkeypatch, session):
    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=True))
    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(
        cli.worker,
        "reconcile",
        lambda *a, **k: [RowOutcome(1, 1, "pr_open", "read failed", escalate=True)],
    )
    assert cli.cmd_reconcile(Namespace()) == 1


def test_mark_deployed_reports_outcomes(monkeypatch, session, capsys):
    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=True))
    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(
        cli.worker,
        "mark_deployed",
        lambda *a, **k: [RowOutcome(1, 7, "deployed", "deployed")],
    )
    rc = cli.cmd_mark_deployed(Namespace(dataset_ref="abc", dataset_repo=None))
    assert rc == 0
    assert "deployed" in capsys.readouterr().out


def test_cmd_mark_deployed_reports_unresolvable_merged(
    monkeypatch, session, editor, tmp_path, capsys
):
    # A merged row + a non-git --dataset-repo → 0 deployed but N still merged →
    # the misconfig must be visible (not the bare "no merged rows" message).
    cr = ChangeRequest(
        target_type=ChangeTarget.reach,
        target_id=1,
        editor_id=editor.id,
        payload_json="{}",
        status="approved",
        applied_json="{}",
    )
    session.add(cr)
    session.flush()
    session.add(
        ChangeRequestBridge(
            change_request_id=cr.id, state=BridgeState.merged, pr_merge_sha="a" * 40
        )
    )
    session.flush()

    monkeypatch.setattr(cli, "get_config", lambda: KayakConfig(editor_bridge_enabled=True))
    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    notgit = tmp_path / "notgit"
    notgit.mkdir()

    rc = cli.cmd_mark_deployed(Namespace(dataset_ref="b" * 40, dataset_repo=str(notgit)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "none resolvable" in out
    assert "1 merged row" in out


def test_cmd_queue_requeues_recoverable_row(session, editor, monkeypatch, capsys):
    cr = ChangeRequest(
        target_type=ChangeTarget.reach,
        target_id=1,
        editor_id=editor.id,
        payload_json="{}",
        status="approved",
    )
    session.add(cr)
    session.flush()
    session.add(ChangeRequestBridge(change_request_id=cr.id, state=BridgeState.worker_error))
    session.flush()

    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    rc = cli.cmd_queue(Namespace(cr=cr.id))

    assert rc == 0
    assert "requeued" in capsys.readouterr().out


def test_cmd_queue_missing_row_exits_nonzero(session, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_session", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    rc = cli.cmd_queue(Namespace(cr=424242))
    assert rc == 1
    assert "no bridge row" in capsys.readouterr().out
