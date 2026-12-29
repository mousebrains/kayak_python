"""Tests for the AQUARIUS WebPortal bulk-export CSV parser."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from kayak.db.models import DataType, FetchUrl, Observation, Source
from kayak.parsers.aquarius import AquariusParser
from kayak.parsers.base import ObservationRecord
from kayak.parsers.registry import ensure_all_loaded, get_parser_class

_URL = (
    "https://idastream.idahopower.com/Export/BulkExport?DateRange=Days7&TimeZone=0"
    "&Interval=PointsAsRecorded&ExportFormat=csv"
    "&Datasets%5B0%5D.DatasetName=Flow%20HR.15%4013167505"
    "&Datasets%5B0%5D.Calculation=Instantaneous&Datasets%5B0%5D.UnitId="
)
_NAME = '"E Fk Bruneau Riv nr Hot Springs, ID"'


def _new_parser() -> AquariusParser:
    return AquariusParser(url=_URL, session=None)  # type: ignore[arg-type]


def _export(*points: str, time: str = "Timestamp (UTC)", unit: str = "ft^3/s") -> str:
    """A one-series response, laid out as the live portal sends it (CRLF)."""
    rows = [
        "#Bulk Export - Points as recorded,",
        ",13167505",
        f",{_NAME}",
        ",Flow HR.15",
        f"{time},Value ({unit})",
        *points,
    ]
    return "\r\n".join(rows) + "\r\n"


def _flow(hour: int, value: float, station: str = "13167505") -> ObservationRecord:
    return ObservationRecord(
        station, DataType.flow, datetime(2026, 12, 29, hour, tzinfo=UTC), value
    )


def test_registered():
    ensure_all_loaded()
    assert get_parser_class("aquarius") is AquariusParser


def test_reads_utc_flow_points():
    text = _export("2026-12-29 00:00:00,4.8", "2026-12-29 01:00:00,4.56")
    assert _new_parser().parse_records(text) == [_flow(0, 4.8), _flow(1, 4.56)]


def test_drops_missing_and_negative_but_keeps_zero():
    text = _export(
        "2026-12-29 00:00:00,NaN",
        "2026-12-29 01:00:00,",
        "2026-12-29 02:00:00,-1",
        "not a time,5",
        "2026-12-29 03:00:00,0",
        "2026-12-29 04:00:00",
    )
    assert _new_parser().parse_records(text) == [_flow(3, 0.0)]


def test_two_series_keep_their_own_station():
    text = (
        "#Bulk Export - Points as recorded,,\r\n"
        ",13167505,13164600\r\n"
        f",{_NAME},Sheep Creek\r\n"
        ",Flow HR.15,Flow HR.15\r\n"
        "Timestamp (UTC),Value (ft^3/s),Value (ft^3/s)\r\n"
        "2026-12-29 01:00:00,4.56,\r\n"
        "2026-12-29 02:00:00,4.6,7\r\n"
    )
    assert _new_parser().parse_records(text) == [
        _flow(1, 4.56),
        _flow(2, 4.6),
        _flow(2, 7.0, "13164600"),
    ]


@pytest.mark.parametrize("time", ["Timestamp (UTC-07:00)", "Timestamp"])
def test_refuses_an_export_that_is_not_utc(time, caplog):
    with caplog.at_level(logging.ERROR):
        assert _new_parser().parse_records(_export("2026-12-29 01:00:00,4.56", time=time)) == []
    assert "not in UTC" in caplog.text


def test_skips_a_unit_it_does_not_know(caplog):
    with caplog.at_level(logging.WARNING):
        assert _new_parser().parse_records(_export("2026-12-29 01:00:00,3.1", unit="ft")) == []
    assert "Skipping AQUARIUS column" in caplog.text


def test_unknown_series_is_an_error(caplog):
    # What the portal really returns, with status 200, for a bad DatasetName.
    text = "#Bulk Export - Points as recorded\r\n\r\n\r\n\r\nTimestamp (UTC)\r\n"
    with caplog.at_level(logging.ERROR):
        assert _new_parser().parse_records(text) == []
    assert "check DatasetName" in caplog.text


@pytest.mark.parametrize("text", ["", "<!DOCTYPE html>\n<html><title>No Access</title></html>"])
def test_not_an_export_is_an_error(text, caplog):
    with caplog.at_level(logging.ERROR):
        assert _new_parser().parse_records(text) == []
    assert "No AQUARIUS timestamp header" in caplog.text


def test_parse_stores_observations(session):
    fetch_url = FetchUrl(url=_URL, parser="aquarius", is_active=True)
    session.add(fetch_url)
    session.flush()
    source = Source(name="13167505", agency="Idaho Power", fetch_url_id=fetch_url.id)
    session.add(source)
    session.flush()
    parser = AquariusParser(url=_URL, session=session, source_map={"13167505": source.id})
    assert parser.parse(_export("2026-12-29 01:00:00,4.56")) == 1
    session.flush()
    obs = session.query(Observation).filter_by(source_id=source.id).one()
    assert (obs.data_type, obs.value) == (DataType.flow, 4.56)
    assert obs.observed_at.replace(tzinfo=UTC) == datetime(2026, 12, 29, 1, tzinfo=UTC)
