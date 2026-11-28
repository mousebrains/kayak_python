"""Session-free tests for NWRFCTextPlotParser.parse_records (T3.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
<caption>Observed (PDT)</caption>
<tr><td>Discharge</td><td>Forecast</td></tr>
<tr>
<td>2026-06-15 06:00</td>
<td>1520.0</td>
<td>2026-06-15 18:00</td>
<td>1600</td>
</tr>
</table></body></html>
"""
    # Pacific wall time: 06:00 PDT = 13:00 UTC, < _PINNED_NOW (14:00 UTC).
    records = _new_parser().parse_records(payload, now=_PINNED_NOW)
    assert records == [
        ObservationRecord("TESTW", DataType.flow, datetime(2026, 6, 15, 13, 0, tzinfo=UTC), 1520.0),
    ]


def test_page_without_a_zone_marker_stores_nothing(caplog):
    """No (PDT)/(PST) marker → refuse the page rather than stamp it as UTC.

    The old behaviour read the naive stamp as UTC: a silent 7-8 h shift for
    Pacific local time, past any later correction because the value was
    already tz-aware (#231's adjacent hazard).
    """
    payload = """\
<html><body><table>
<tr><td>Discharge</td></tr>
<tr><td>2026-06-15 06:00</td><td>1520.0</td></tr>
</table></body></html>
"""
    with caplog.at_level("ERROR"):
        assert _new_parser().parse_records(payload, now=_PINNED_NOW) == []
    assert "no (PDT)/(PST) marker" in caplog.text


def test_parse_records_inflow_keyword_fallback():
    """No header → '>inflow<' substring forces DataType.inflow."""
    payload = """\
<html><body><table>
<caption>Observed (PDT)</caption>
<tr><td>Inflow</td><td>Forecast</td></tr>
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
<tr><td>Discharge</td></tr>
<tr><td>2099-01-01 00:00</td><td>9999.0</td></tr>
</table></body></html>
"""
    assert _new_parser().parse_records(payload, now=_PINNED_NOW) == []


def test_parse_records_negative_values_dropped():
    payload = """\
<html><body><table>
<tr><td>Discharge</td></tr>
<tr><td>2026-06-15 12:00</td><td>-100.0</td></tr>
</table></body></html>
"""
    assert _new_parser().parse_records(payload, now=_PINNED_NOW) == []


def test_parse_records_empty_or_garbage_returns_empty():
    parser = _new_parser()
    assert parser.parse_records("", now=_PINNED_NOW) == []
    assert parser.parse_records("<!doctype html><h1>502 Bad Gateway</h1>", now=_PINNED_NOW) == []


# --- DST: per-row Pacific resolution (#231) ---------------------------------

_HG_URL = "https://www.nwrfc.noaa.gov/station/flowplot/textPlot.cgi?id=EUGO3&pe=HG"
_LATER = datetime(2027, 6, 1, tzinfo=UTC)  # every fixture row is in the past


def _hg_page(marker: str, stamps: list[str]) -> str:
    """Stage-only observed half, one row per stamp, page order as given."""
    rows = "\n".join(f"<tr><td>{s}</td><td>{i}.0</td></tr>" for i, s in enumerate(stamps))
    return (
        "<html><body><table>\n"
        f"<tr><td>Date/Time ({marker})</td><td>Stage</td>"
        f"<td>Date/Time ({marker})</td><td>Stage</td></tr>\n"
        f"{rows}\n</table></body></html>\n"
    )


def _utc_times(payload: str) -> list[datetime]:
    return [r.observed_at for r in _new_parser(_HG_URL).parse_records(payload, now=_LATER)]


def test_rows_before_a_fall_transition_keep_pdt_under_a_pst_header():
    """The issue's own example: a page fetched after 2026-11-01 says (PST).

    2026-10-31 08:00 was PDT (UTC-7) → 15:00 UTC. The fixed page-wide offset
    stamped it 16:00 UTC. A post-transition row stays PST (UTC-8).
    """
    assert _utc_times(_hg_page("PST", ["2026-11-02 08:00", "2026-10-31 08:00"])) == [
        datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
        datetime(2026, 10, 31, 15, 0, tzinfo=UTC),
    ]


def test_rows_before_a_spring_transition_keep_pst_under_a_pdt_header():
    """Mirror case: after 2027-03-14 the page says (PDT); earlier rows were PST."""
    assert _utc_times(_hg_page("PDT", ["2027-03-15 08:00", "2027-03-12 08:00"])) == [
        datetime(2027, 3, 15, 15, 0, tzinfo=UTC),
        datetime(2027, 3, 12, 16, 0, tzinfo=UTC),
    ]


_FALL_BACK_WALL = [  # oldest first: 00:30 PDT ... 01:45 PDT, 01:00 PST ... 02:15 PST
    "2026-11-01 00:30",
    "2026-11-01 00:45",
    "2026-11-01 01:00",
    "2026-11-01 01:15",
    "2026-11-01 01:30",
    "2026-11-01 01:45",
    "2026-11-01 01:00",
    "2026-11-01 01:15",
    "2026-11-01 01:30",
    "2026-11-01 01:45",
    "2026-11-01 02:00",
    "2026-11-01 02:15",
]
# 00:30 PDT = 07:30 UTC, then every 15 minutes through 02:15 PST = 10:15 UTC.
_FALL_BACK_UTC = [
    datetime(2026, 11, 1, 7, 30, tzinfo=UTC) + i * timedelta(minutes=15) for i in range(12)
]


def test_repeated_fall_back_hour_newest_first():
    """NWRFC's order: the first copy of 01:xx met is the later (PST) one."""
    assert _utc_times(_hg_page("PST", _FALL_BACK_WALL[::-1])) == _FALL_BACK_UTC[::-1]


def test_repeated_fall_back_hour_oldest_first():
    assert _utc_times(_hg_page("PST", _FALL_BACK_WALL)) == _FALL_BACK_UTC


def test_spring_forward_page_is_continuous_in_utc():
    """01:45 PST is followed by 03:00 PDT: 15 minutes, not 75."""
    times = _utc_times(_hg_page("PDT", ["2027-03-14 03:00", "2027-03-14 01:45"]))
    assert times == [
        datetime(2027, 3, 14, 10, 0, tzinfo=UTC),
        datetime(2027, 3, 14, 9, 45, tzinfo=UTC),
    ]


def test_stamp_inside_the_spring_forward_gap_is_flagged(caplog):
    """02:30 on 2027-03-14 doesn't exist in Pacific wall time.

    Seeing one is evidence against #231's wall-clock reading of these pages,
    so it is logged. It is still resolved (zoneinfo uses the pre-transition
    offset: 02:30 PST = 10:30 UTC).
    """
    with caplog.at_level("WARNING"):
        times = _utc_times(_hg_page("PDT", ["2027-03-14 02:30"]))
    assert times == [datetime(2027, 3, 14, 10, 30, tzinfo=UTC)]
    assert "spring-forward gap" in caplog.text
