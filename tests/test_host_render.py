"""Tests for kayak.host_render — the 4C cutover systemd drop-in renderer."""

from __future__ import annotations

import argparse
from pathlib import Path

from kayak.host import HostConfig
from kayak.host_render import engine_unit_names, render_cutover_dropins


def _cutover_host() -> HostConfig:
    """A fully cut-over host.yaml shape (paths flipped off the install root)."""
    return HostConfig(
        service_user="pat",
        service_home="/home/pat",
        release_root="/opt/kayak",
        docroot="/var/cache/kayak/docroot",
        status_output="/home/pat/var/status.html",
        map_layers_dir="/var/cache/kayak/map-layers",
        gauge_metadata_cache="/var/cache/kayak/gauge-metadata/gauges.db",
    )


def _by_unit(h: HostConfig) -> dict[str, str]:
    return {d.unit: d.text for d in render_cutover_dropins(h)}


class TestRenderCutoverDropins:
    def test_exactly_the_eight_engine_consumers(self) -> None:
        units = {d.unit for d in render_cutover_dropins(_cutover_host())}
        assert units == {
            "kayak-pipeline.service",
            "kayak-decimate.service",
            "kayak-editor-retention.service",
            "kayak-fetch-osmb.service",
            "kayak-status.service",
            "kayak-audit-gauges.service",  # the 6th, via #191's promotion
            "kayak-editor-bridge-run.service",  # 7th + 8th, at bridge enablement
            "kayak-editor-bridge-reconcile.service",
        }

    def test_dropin_path_is_the_systemd_override(self) -> None:
        d = render_cutover_dropins(_cutover_host())[0]
        assert d.path == f"{d.unit}.d/cutover.conf"

    def test_every_dropin_resets_then_repoints_execstart_at_the_release_venv(self) -> None:
        for unit, text in _by_unit(_cutover_host()).items():
            # The empty ExecStart= reset must precede the new one (oneshot would
            # otherwise run both the old and new commands).
            assert "\nExecStart=\nExecStart=/opt/kayak/current/venv/bin/levels " in text, unit
            assert "/home/pat/.venv/bin/levels" not in text, unit

    def test_every_dropin_resets_then_sets_readwritepaths(self) -> None:
        for unit, text in _by_unit(_cutover_host()).items():
            assert "\nReadWritePaths=\nReadWritePaths=" in text, unit

    def test_dataset_dir_pinned_to_release_on_every_unit(self) -> None:
        for unit, text in _by_unit(_cutover_host()).items():
            assert "Environment=DATASET_DIR=/opt/kayak/current/dataset" in text, unit

    def test_pipeline_builds_the_shared_docroot(self) -> None:
        t = _by_unit(_cutover_host())["kayak-pipeline.service"]
        assert "ExecStart=/opt/kayak/current/venv/bin/levels pipeline\n" in t
        assert "Environment=OUTPUT_DIR=/var/cache/kayak/docroot" in t
        assert "ReadWritePaths=/var/cache/kayak/docroot /home/pat/DB" in t

    def test_pipeline_sees_the_relocated_map_layers_dir(self) -> None:
        # The build step copies fetched overlay GeoJSON out of MAP_LAYERS_DIR into
        # OUTPUT_DIR/static; without this env it reads the install-root default
        # (empty under the release) and the map's overlay layers vanish. Read only,
        # so the dir must NOT appear in ReadWritePaths (only fetch-osmb writes it).
        t = _by_unit(_cutover_host())["kayak-pipeline.service"]
        assert "Environment=MAP_LAYERS_DIR=/var/cache/kayak/map-layers" in t
        assert "ReadWritePaths=/var/cache/kayak/map-layers" not in t

    def test_pipeline_and_fetch_osmb_agree_on_map_layers_dir(self) -> None:
        # Producer (fetch-osmb) and consumer (pipeline build) must stage/read the
        # same dir — a split is exactly the bug that dropped the overlay layers.
        units = _by_unit(_cutover_host())
        line = "Environment=MAP_LAYERS_DIR=/var/cache/kayak/map-layers"
        assert line in units["kayak-pipeline.service"]
        assert line in units["kayak-fetch-osmb.service"]

    def test_fetch_osmb_relocates_map_layers_off_the_release(self) -> None:
        t = _by_unit(_cutover_host())["kayak-fetch-osmb.service"]
        assert "Environment=MAP_LAYERS_DIR=/var/cache/kayak/map-layers" in t
        assert "ReadWritePaths=/var/cache/kayak/map-layers" in t

    def test_audit_gauges_relocates_cache_and_keeps_email_var(self) -> None:
        t = _by_unit(_cutover_host())["kayak-audit-gauges.service"]
        assert (
            "ExecStart=/opt/kayak/current/venv/bin/levels "
            "audit-gauges --days 16 --email ${AUDIT_EMAIL}\n" in t
        )
        # The cache file relocates; ReadWritePaths grants its parent DIR + the DB.
        assert "Environment=GAUGE_METADATA_CACHE=/var/cache/kayak/gauge-metadata/gauges.db" in t
        assert "ReadWritePaths=/home/pat/DB /var/cache/kayak/gauge-metadata" in t

    def test_status_passes_output_arg_and_grants_its_dir(self) -> None:
        t = _by_unit(_cutover_host())["kayak-status.service"]
        assert (
            "ExecStart=/opt/kayak/current/venv/bin/levels status --output /home/pat/var/status.html\n"
            in t
        )
        assert "ReadWritePaths=/home/pat/var" in t

    def test_db_only_units_grant_only_the_db(self) -> None:
        units = _by_unit(_cutover_host())
        assert "ReadWritePaths=\nReadWritePaths=/home/pat/DB\n" in units["kayak-decimate.service"]
        assert "OUTPUT_DIR" not in units["kayak-decimate.service"]

    def test_editor_units_may_also_write_the_split_editor_db(self) -> None:
        # Separation C: in split mode editor.db lives in editor_db_dir. The "-"
        # makes systemd skip the grant while the directory doesn't exist.
        units = _by_unit(_cutover_host())
        for u in (
            "kayak-editor-retention.service",
            "kayak-editor-bridge-run.service",
            "kayak-editor-bridge-reconcile.service",
        ):
            assert "ReadWritePaths=\nReadWritePaths=/home/pat/DB -/home/pat/DB-web\n" in units[u], u
            assert "OUTPUT_DIR" not in units[u], u

    def test_pipeline_may_write_the_web_snapshot_dir(self) -> None:
        t = _by_unit(_cutover_host())["kayak-pipeline.service"]
        assert "ReadWritePaths=/var/cache/kayak/docroot /home/pat/DB -/var/cache/kayak/web\n" in t

    def test_split_dirs_follow_host_config(self) -> None:
        h = HostConfig(web_db_dir="/srv/web", editor_db_dir="/srv/editor")
        units = _by_unit(h)
        assert " -/srv/web\n" in units["kayak-pipeline.service"]
        assert " -/srv/editor\n" in units["kayak-editor-retention.service"]

    def test_defaults_render_the_current_live_shape(self) -> None:
        # With no host.yaml override the renderer still points at /opt/kayak/current
        # (release_root default) but the relocatable caches keep their live
        # repo-relative values — keep-current-then-flip.
        t = _by_unit(HostConfig())["kayak-fetch-osmb.service"]
        assert "Environment=MAP_LAYERS_DIR=/home/pat/kayak/var/osmb" in t
        g = _by_unit(HostConfig())["kayak-audit-gauges.service"]
        assert (
            "Environment=GAUGE_METADATA_CACHE=/home/pat/kayak/Gauge-metadata-cache/gauges.db" in g
        )

    def test_alternate_service_user_and_home_flow_through(self) -> None:
        h = HostConfig(service_home="/srv/kayak", release_root="/srv/releases")
        t = _by_unit(h)["kayak-decimate.service"]
        assert "ExecStart=/srv/releases/current/venv/bin/levels decimate\n" in t
        assert "ReadWritePaths=/srv/kayak/DB" in t


class TestEngineUnitNames:
    def test_matches_the_rendered_dropins_exactly(self) -> None:
        # The deployer's cutover gate sources its must-run-from-current set from
        # this; it must equal the units render-units actually re-points, with no
        # drift (D-CONSUMER).
        assert engine_unit_names() == [d.unit for d in render_cutover_dropins(HostConfig())]
        assert engine_unit_names() == [
            "kayak-pipeline.service",
            "kayak-decimate.service",
            "kayak-editor-retention.service",
            "kayak-fetch-osmb.service",
            "kayak-status.service",
            "kayak-audit-gauges.service",
            "kayak-editor-bridge-run.service",
            "kayak-editor-bridge-reconcile.service",
        ]

    def test_includes_the_promoted_audit_gauges(self) -> None:
        # audit-gauges joined the engine set when #191 made it a `levels`
        # subcommand — the gate must verify it runs from current too.
        assert "kayak-audit-gauges.service" in engine_unit_names()


class TestRenderUnitsListUnits:
    def test_list_units_prints_engine_services(self, capsys) -> None:
        from kayak.cli import render_units as cli

        rc = cli.render_units(argparse.Namespace(list_units=True, out_dir=None, host_config=None))
        assert rc == 0
        out = capsys.readouterr().out.splitlines()
        assert out == engine_unit_names()

    def test_list_units_ignores_a_bad_host_config(self, tmp_path: Path, capsys) -> None:
        # --list-units must not load host.yaml (deployer calls it pre-config).
        from kayak.cli import render_units as cli

        bad = tmp_path / "host.yaml"
        bad.write_text("release_root: not-absolute\n")
        rc = cli.render_units(argparse.Namespace(list_units=True, out_dir=None, host_config=bad))
        assert rc == 0
        assert capsys.readouterr().out.splitlines() == engine_unit_names()


class TestRenderUnitsCli:
    def test_writes_dropin_files(self, tmp_path: Path) -> None:
        from kayak.cli import render_units as cli

        rc = cli.render_units(
            argparse.Namespace(out_dir=tmp_path, host_config=None, list_units=False)
        )
        assert rc == 0
        written = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        assert "kayak-pipeline.service.d/cutover.conf" in written
        assert "kayak-editor-bridge-run.service.d/cutover.conf" in written
        assert len(written) == 8
        body = (tmp_path / "kayak-pipeline.service.d/cutover.conf").read_text()
        assert "[Service]" in body and "ExecStart=" in body

    def test_manifest_to_stdout_when_no_out_dir(self, capsys) -> None:
        from kayak.cli import render_units as cli

        rc = cli.render_units(argparse.Namespace(out_dir=None, host_config=None, list_units=False))
        assert rc == 0
        out = capsys.readouterr().out
        assert "# ==> kayak-pipeline.service.d/cutover.conf" in out

    def test_malformed_host_config_is_clean_error(self, tmp_path: Path, capsys) -> None:
        from kayak.cli import render_units as cli

        bad = tmp_path / "host.yaml"
        bad.write_text("release_root: not-absolute\n")
        rc = cli.render_units(argparse.Namespace(out_dir=None, host_config=bad, list_units=False))
        assert rc == 1
        assert "host config invalid" in capsys.readouterr().err

    def test_warns_when_release_current_missing(self, tmp_path: Path, capsys) -> None:
        from kayak.cli import render_units as cli

        hy = tmp_path / "host.yaml"
        hy.write_text(f"release_root: {tmp_path}/opt\n")  # no opt/current
        rc = cli.render_units(
            argparse.Namespace(out_dir=tmp_path / "out", host_config=hy, list_units=False)
        )
        assert rc == 0
        assert "does not exist yet" in capsys.readouterr().err

    def test_no_warning_when_release_current_exists(self, tmp_path: Path, capsys) -> None:
        from kayak.cli import render_units as cli

        (tmp_path / "opt" / "current").mkdir(parents=True)
        hy = tmp_path / "host.yaml"
        hy.write_text(f"release_root: {tmp_path}/opt\n")
        rc = cli.render_units(
            argparse.Namespace(out_dir=tmp_path / "out", host_config=hy, list_units=False)
        )
        assert rc == 0
        assert "does not exist yet" not in capsys.readouterr().err
