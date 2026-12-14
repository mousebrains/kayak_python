"""Session-free tests for WaGovParser (Ecology ReadDataV2 JSON): parse_records
and the request_url window."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlsplit

import pytest

from kayak.db.models import DataType
from kayak.parsers.base import ObservationRecord
from kayak.parsers.wa_gov import WaGovParser

_GUID = "df0ec2ca-0627-4826-bd10-c087b8ab29e0"
_URL = (
    "https://apps.ecology.wa.gov/continuousflowandwq/StationDetails/ReadDataV2"
    f"?StationCD=29C100&ParamArray={_GUID}"
)


def _point(d: str, v: object, g: object = -1) -> dict:
    return {"d": d, "v": v, "g": g, "a": 800, "m": 1, "waterYear": 2027}


def _series(param: str, unit: str, points: list[dict], uid: str = _GUID) -> dict:
    return {
        "description": {
            "uniqueId": uid,
            "label": "MERGED",
            "parameterIdentifier": param,
            "parameterDisplayName": param,
            "unit": unit,
            "grades": {"-1": "Unspecified"},
            "approvals": {"800": "Working"},
        },
        "results": points,
    }


def _parse(*series: dict, tz: str | None = None) -> list[ObservationRecord]:
    parser = WaGovParser(
        url=_URL,
        session=None,  # type: ignore[arg-type]  # parse_records never touches it
        source_tz_map={"29C100_STG_FM": tz} if tz else None,
    )
    return parser.parse_records(json.dumps(list(series)))


class TestParseRecords:
    def test_gage_height_is_gauge(self):
        (rec,) = _parse(_series("Gage Height", "ft", [_point("2026-12-13T21:15:00", 5.09)]))
        assert rec == ObservationRecord(_GUID, DataType.gauge, datetime(2026, 12, 13, 21, 15), 5.09)

    def test_discharge_is_flow(self):
        (rec,) = _parse(_series("Discharge", "ft^3/s", [_point("2026-12-13T21:15:00", 591.722)]))
        assert rec.data_type == DataType.flow
        assert rec.value == 591.722

    def test_water_temp_celsius_converted(self):
        (rec,) = _parse(_series("Water Temp", "degC", [_point("2026-12-13T21:15:00", 6.35)]))
        assert rec.data_type == DataType.temperature
        assert rec.value == 43.4  # 6.35 °C, rounded to 0.1 °F

    def test_water_temp_fahrenheit_passes_through(self):
        (rec,) = _parse(_series("Water Temp", "degF", [_point("2026-12-13T21:15:00", 43.4)]))
        assert rec.value == 43.4

    def test_naive_pst_localized_to_utc(self):
        """A lone source tz (Etc/GMT+8 = PST all year) is applied: +8 h to UTC,
        in July too (no DST)."""
        recs = _parse(
            _series(
                "Gage Height",
                "ft",
                [_point("2026-12-13T21:15:00", 5.0), _point("2026-07-01T12:00:00", 4.0)],
            ),
            tz="Etc/GMT+8",
        )
        assert [r.observed_at for r in recs] == [
            datetime(2026, 12, 14, 5, 15, tzinfo=UTC),
            datetime(2026, 7, 1, 20, 0, tzinfo=UTC),
        ]

    def test_offset_timestamp_kept_aware(self):
        (rec,) = _parse(
            _series("Gage Height", "ft", [_point("2026-12-13T21:15:00-08:00", 5.0)]),
            tz="Etc/GMT+8",
        )
        assert rec.observed_at == datetime(2026, 12, 14, 5, 15, tzinfo=UTC)

    def test_unusable_grade_dropped_other_grades_kept(self):
        recs = _parse(
            _series(
                "Gage Height",
                "ft",
                [
                    _point("2026-12-13T00:00:00", 1.0, g=-2),
                    _point("2026-12-13T00:15:00", 2.0, g=-1),
                    _point("2026-12-13T00:30:00", 3.0, g=10),
                    _point("2026-12-13T00:45:00", 4.0, g=None),
                ],
            )
        )
        assert [r.value for r in recs] == [2.0, 3.0, 4.0]

    @pytest.mark.parametrize("bad", [None, "5.0", True, [], {}])
    def test_non_numeric_value_dropped(self, bad):
        assert _parse(_series("Gage Height", "ft", [_point("2026-12-13T00:00:00", bad)])) == []

    def test_non_finite_value_dropped(self):
        # json.dumps writes NaN / Infinity, and json.loads reads them back.
        points = [_point("2026-12-13T00:00:00", float("nan"))]
        points.append(_point("2026-12-13T00:15:00", float("inf")))
        assert _parse(_series("Gage Height", "ft", points)) == []

    @pytest.mark.parametrize("bad", [None, "", "12/13/2026 00:00", "not a date"])
    def test_bad_timestamp_dropped(self, bad):
        assert _parse(_series("Gage Height", "ft", [_point(bad, 1.0)])) == []

    def test_non_dict_points_skipped(self):
        points: list = [["2026-12-13T00:00:00", 1.0], _point("2026-12-13T00:15:00", 2.0)]
        assert [r.value for r in _parse(_series("Gage Height", "ft", points))] == [2.0]

    @pytest.mark.parametrize(
        ("param", "unit"),
        [("Air Temp", "degC"), ("Gage Height", "m"), ("Discharge", "m^3/s"), ("Water Temp", "K")],
    )
    def test_unsupported_series_skipped_with_warning(self, param, unit, caplog):
        with caplog.at_level(logging.WARNING, logger="kayak.parsers.wa_gov"):
            recs = _parse(_series(param, unit, [_point("2026-12-13T00:00:00", 1.0)]))
        assert recs == []
        assert "unsupported parameter" in caplog.text

    def test_multiple_series_each_keyed_by_guid(self):
        recs = _parse(
            _series("Gage Height", "ft", [_point("2026-12-13T00:00:00", 5.0)], uid="g-stage"),
            _series("Water Temp", "degC", [_point("2026-12-13T00:00:00", 0.0)], uid="g-temp"),
        )
        assert [(r.station, r.data_type, r.value) for r in recs] == [
            ("g-stage", DataType.gauge, 5.0),
            ("g-temp", DataType.temperature, 32.0),
        ]

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "<html><body><h1>403 Forbidden</h1></body></html>",
            "{}",
            '{"description": {}, "results": []}',
            "[1, 2, 3]",
            '[{"description": "x", "results": []}]',
            '[{"description": {"parameterIdentifier": "Gage Height", "unit": "ft"}}]',
        ],
    )
    def test_malformed_payload_returns_empty(self, text):
        parser = WaGovParser(url=_URL, session=None)  # type: ignore[arg-type]
        assert parser.parse_records(text) == []


def _period(url: str) -> tuple[str, str]:
    query = dict(parse_qsl(urlsplit(url).query))
    return query["PeriodStart"], query["PeriodEnd"]


class TestRequestUrl:
    NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)  # 2026-12-13 22:00 PST

    def test_opts_into_latest_observation(self):
        assert WaGovParser.wants_latest_observation is True

    def test_current_source_gets_short_window(self):
        url = WaGovParser.request_url(_URL, latest=self.NOW - timedelta(hours=2), now=self.NOW)
        # now - 1 day (Dec 13) minus the 1-day pad → Dec 12; now + pad → Dec 15.
        assert _period(url) == ("2026-12-12", "2026-12-15")

    def test_window_reaches_back_over_a_gap(self):
        latest = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
        url = WaGovParser.request_url(_URL, latest=latest, now=self.NOW)
        assert _period(url) == ("2026-11-28", "2026-12-15")

    def test_naive_latest_read_as_utc(self):
        latest = datetime(2026, 11, 29, 20, 0)  # SQLite hands it back naive
        url = WaGovParser.request_url(_URL, latest=latest, now=self.NOW)
        assert _period(url) == ("2026-11-28", "2026-12-15")

    def test_daily_refresh_hour_reaches_back_28_days(self):
        """The 11 UTC run re-requests 28 days, picking up points Ecology posts
        or edits late. Every other hour keeps the short window."""
        refresh = datetime(2026, 12, 14, 11, 12, tzinfo=UTC)
        url = WaGovParser.request_url(_URL, latest=refresh - timedelta(hours=2), now=refresh)
        assert _period(url) == ("2026-11-15", "2026-12-15")  # now - 28 d - 1 d
        url = WaGovParser.request_url(
            _URL, latest=refresh - timedelta(hours=2), now=refresh + timedelta(hours=1)
        )
        assert _period(url) == ("2026-12-12", "2026-12-15")

    def test_refresh_hour_still_honors_an_older_gap(self):
        refresh = datetime(2026, 12, 14, 11, 12, tzinfo=UTC)
        latest = refresh - timedelta(days=40)
        url = WaGovParser.request_url(_URL, latest=latest, now=refresh)
        assert _period(url) == ("2026-11-03", "2026-12-15")  # latest - 1 d

    def test_window_capped_at_max_lookback(self):
        latest = self.NOW - timedelta(days=400)
        url = WaGovParser.request_url(_URL, latest=latest, now=self.NOW)
        assert _period(url) == ("2026-10-14", "2026-12-15")  # now - 60 d - 1 d

    def test_no_observations_gets_max_window(self):
        url = WaGovParser.request_url(_URL, latest=None, now=self.NOW)
        assert _period(url) == ("2026-10-14", "2026-12-15")

    def test_keeps_other_params_and_replaces_existing_period(self):
        url = (
            "https://apps.ecology.wa.gov/continuousflowandwq/StationDetails/ReadDataV2"
            "?StationCD=29C100&periodStart=2020-01-01&ParamArray=a&ParamArray=b"
            "&PeriodEnd=2020-01-02"
        )
        out = WaGovParser.request_url(url, latest=self.NOW, now=self.NOW)
        parts = urlsplit(out)
        assert parts.netloc == "apps.ecology.wa.gov"
        assert parts.path == "/continuousflowandwq/StationDetails/ReadDataV2"
        assert parse_qsl(parts.query) == [
            ("StationCD", "29C100"),
            ("ParamArray", "a"),
            ("ParamArray", "b"),
            ("PeriodStart", "2026-12-12"),
            ("PeriodEnd", "2026-12-15"),
        ]
