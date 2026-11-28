"""Session-free tests for NWRFCTextPlotParser.parse_records (T3.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from kayak.db.models import DataType
from kayak.parsers.base import ObservationRecord
from kayak.parsers.nwrfc_textplot import NWRFCTextPlotParser

_PINNED_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC)
_URL = "https://www.nwrfc.noaa.gov/station/flowplot/textPlot.cgi?id=TESTW&pe=QR"


def _new_parser(url: str = _URL) -> NWRFCTextPlotParser:
    return NWRFCTextPlotParser(url=url, session=None)  # type: ignore[arg-type]


def test_parse_records_flow_simple_header():
    """1-column Discharge header: each row → one flow record."""
    payload = """\
<html><body><table>
<tr><td>Date/Time (PDT)</td><td>Discharge</td><td>Date/Time (PDT)</td><td>Discharge</td></tr>
<tr>
<td>2026-06-15 06:00</td>
<td>1520.0</td>
<td>2026-06-15 18:00</td>
<td>1600</td>
</tr>
</table></body></html>
"""
    # 06:00 PDT (UTC-7) = 13:00 UTC, before _PINNED_NOW.
    records = _new_parser().parse_records(payload, now=_PINNED_NOW)
    assert records == [
        ObservationRecord("TESTW", DataType.flow, datetime(2026, 6, 15, 13, 0, tzinfo=UTC), 1520.0),
    ]


def test_parse_records_inflow_header():
    """A 1-column Inflow header yields DataType.inflow."""
    payload = """\
<html><body><table>
<tr><td>Date/Time (PDT)</td><td>Inflow</td><td>Date/Time (PDT)</td><td>Inflow</td></tr>
<tr>
<td>2026-06-15 06:00</td>
<td>800.0</td>
<td></td><td></td>
</tr>
</table></body></html>
"""
    records = _new_parser().parse_records(payload, now=_PINNED_NOW)
    assert [r.data_type for r in records] == [DataType.inflow]
    assert records[0].value == 800.0


def test_parse_records_hg_stage_and_discharge_pairs():
    """pe=HG rated station: 2-column header yields paired gauge + flow."""
    payload = """\
<html><body><table>
<tr><td colspan="3" align="left">Observed</td><td colspan="3" align="left">Forecast/Trend</td></tr>
<tr><td>Date/Time (PDT)</td><td>Stage</td><td>Discharge</td>
    <td>Date/Time (PDT)</td><td>Stage</td><td>Discharge</td></tr>
<tr><td>2026-06-15 06:45</td><td>10.03</td><td>2807</td>
    <td>2026-06-15 17:00</td><td>10.01</td><td>2774</td></tr>
</table></body></html>
"""
    # PDT = UTC-7 → 2026-06-15 06:45 PDT = 13:45 UTC, < _PINNED_NOW (14:00 UTC).
    records = _new_parser(
        url="https://www.nwrfc.noaa.gov/station/flowplot/textPlot.cgi?id=EUGO3&pe=HG"
    ).parse_records(payload, now=_PINNED_NOW)
    when_pdt = datetime(2026, 6, 15, 6, 45, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert records == [
        ObservationRecord("EUGO3", DataType.gauge, when_pdt, 10.03),
        ObservationRecord("EUGO3", DataType.flow, when_pdt, 2807.0),
    ]


def test_parse_records_future_timestamps_dropped():
    payload = """\
<html><body><table>
<tr><td>Date/Time (PDT)</td><td>Discharge</td></tr>
<tr><td>2099-01-01 00:00</td><td>9999.0</td></tr>
</table></body></html>
"""
    assert _new_parser().parse_records(payload, now=_PINNED_NOW) == []


def test_parse_records_negative_values_dropped():
    payload = """\
<html><body><table>
<tr><td>Date/Time (PDT)</td><td>Discharge</td></tr>
<tr><td>2026-06-15 06:00</td><td>-100.0</td></tr>
</table></body></html>
"""
    assert _new_parser().parse_records(payload, now=_PINNED_NOW) == []


def test_parse_records_empty_or_garbage_returns_empty():
    parser = _new_parser()
    assert parser.parse_records("", now=_PINNED_NOW) == []
    assert parser.parse_records("<!doctype html><h1>502 Bad Gateway</h1>", now=_PINNED_NOW) == []


# --- Timezone: the Observed header's marker, at a fixed offset (#231) ------

_AFTER_FALL_CHANGE = datetime(2026, 11, 15, tzinfo=UTC)


def _two_half_page(
    observed_cell: str, forecast_cell: str, rows: list[tuple[str, float]], preamble: str = ""
) -> str:
    """A page shaped like the live one: Observed half, then Forecast half."""
    body = "".join(
        f'<tr><td align="right">{when}</td><td align="right">{value}</td>'
        f'<td>&nbsp;&nbsp;&nbsp;&nbsp;2026-12-01 00:00</td><td align="right">1</td></tr>\n'
        for when, value in rows
    )
    return (
        f"<html><body>{preamble}<table>\n"
        '<tr><td colspan="2" align="left">Observed</td>'
        '<td colspan="2" align="left">Forecast/Trend</td></tr>\n'
        f'<tr><td>{observed_cell}</td><td align="right">Discharge</td>'
        f'<td align="left">{forecast_cell}</td><td align="right">Discharge</td></tr>\n'
        f"{body}</table></body></html>\n"
    )


def _stamps(payload: str, now: datetime = _AFTER_FALL_CHANGE) -> list[datetime]:
    return [r.observed_at for r in _new_parser().parse_records(payload, now=now)]


def test_zone_comes_from_the_observed_header_not_the_forecast_one():
    """A Forecast header still saying (PDT) must not set the observed rows' zone.

    The old parser took "(pdt)" from anywhere on the page first, so this page
    stored 17:00 UTC.
    """
    payload = _two_half_page(
        "Date/Time (PST)",
        "&nbsp;&nbsp;&nbsp;&nbsp;Date/Time (PDT)",
        [("2026-11-02 10:00", 5000.0)],
    )
    assert _stamps(payload) == [datetime(2026, 11, 2, 18, 0, tzinfo=UTC)]


def test_a_zone_marker_elsewhere_on_the_page_is_ignored():
    payload = _two_half_page(
        "Date/Time (PST)",
        "Date/Time (PST)",
        [("2026-11-02 10:00", 5000.0)],
        preamble="Forecast issued 2026-10-31 07:15 (PDT)<br>",
    )
    assert _stamps(payload) == [datetime(2026, 11, 2, 18, 0, tzinfo=UTC)]


def test_every_row_takes_the_headers_fixed_offset_across_a_changeover():
    """Rows logged before a DST change keep the header's offset, not their own.

    Settled on prod data from the 2026-11-01 changeover (#231): NWRFC prints a
    (PST) page's pre-change rows at UTC-8 too. Resolving each row against
    America/Los_Angeles instead (#253, closed) would have put ~11 days of rows an
    hour early after every fall change and an hour late after every spring one.
    """
    fall = _two_half_page(
        "Date/Time (PST)",
        "Date/Time (PST)",
        [("2026-11-01 10:00", 5000.0), ("2026-10-31 08:00", 4900.0)],
    )
    assert _stamps(fall) == [
        datetime(2026, 11, 1, 18, 0, tzinfo=UTC),
        datetime(2026, 10, 31, 16, 0, tzinfo=UTC),
    ]
    spring = _two_half_page(
        "Date/Time (PDT)",
        "Date/Time (PDT)",
        [("2026-03-09 12:00", 3000.0), ("2026-03-01 12:00", 2900.0)],
    )
    assert _stamps(spring, now=datetime(2026, 3, 20, tzinfo=UTC)) == [
        datetime(2026, 3, 9, 19, 0, tzinfo=UTC),
        datetime(2026, 3, 1, 19, 0, tzinfo=UTC),
    ]


def test_unmarked_observed_header_returns_no_records():
    """The Forecast half's marker doesn't stand in for a missing Observed one."""
    payload = _two_half_page("Date/Time", "Date/Time (PDT)", [("2026-11-02 10:00", 5000.0)])
    assert _new_parser().parse_records(payload, now=_AFTER_FALL_CHANGE) == []


def test_unknown_zone_returns_no_records_and_logs_once(caplog):
    payload = _two_half_page(
        "Date/Time (XYZ)",
        "Date/Time (XYZ)",
        [("2026-11-02 10:00", 5000.0), ("2026-11-02 09:45", 4990.0)],
    )
    with caplog.at_level("ERROR"):
        assert _new_parser().parse_records(payload, now=_AFTER_FALL_CHANGE) == []
    messages = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(messages) == 1, messages
    assert "'Date/Time (XYZ)'" in messages[0]
    assert "2 rows" in messages[0]


def test_any_zone_parse_datetime_knows_is_honoured():
    """Not only Pacific: a Mountain-time page reads at its own offset."""
    payload = _two_half_page("Date/Time (mdt)", "Date/Time (MDT)", [("2026-06-15 07:00", 100.0)])
    assert _stamps(payload, now=_PINNED_NOW) == [datetime(2026, 6, 15, 13, 0, tzinfo=UTC)]
