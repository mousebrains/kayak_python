"""DB-path tests for the WA Dept. of Ecology (wa.gov) ReadDataV2 JSON parser."""

import json
import logging
from datetime import UTC, datetime, timedelta

from kayak.db.models import DataType, FetchUrl, LatestObservation, Observation, Source
from kayak.parsers.wa_gov import WaGovParser

_URL = (
    "https://apps.ecology.wa.gov/continuousflowandwq/StationDetails/ReadDataV2"
    "?StationCD=30C070&ParamArray=7ab97297-38d5-4f37-a925-1137c3895ff0"
)


def _make_source(session, name="30C070_WTM_FM", tz="Etc/GMT+8"):
    fu = FetchUrl(url=_URL, parser="wa.gov", is_active=True)
    session.add(fu)
    session.flush()
    src = Source(name=name, fetch_url_id=fu.id, timezone=tz)
    session.add(src)
    session.flush()
    return src


def _payload(param, unit, points, uid="7ab97297-38d5-4f37-a925-1137c3895ff0"):
    return json.dumps(
        [
            {
                "description": {"uniqueId": uid, "parameterIdentifier": param, "unit": unit},
                "results": [{"d": d, "v": v, "g": -1, "a": 800} for d, v in points],
            }
        ]
    )


def _pst(hours_back: int) -> str:
    """A recent naive PST (UTC-8) timestamp, as Ecology writes them."""
    when = datetime.now(UTC) - timedelta(hours=hours_back) - timedelta(hours=8)
    return when.replace(minute=0, second=0, microsecond=0, tzinfo=None).isoformat()


def _parser(session, src):
    return WaGovParser(
        url=_URL,
        session=session,
        source_id=src.id,
        source_map={src.name: src.id},
        source_tz_map={src.name: src.timezone},
    )


def test_stores_on_lone_source_converted_and_localized(session):
    """The series GUID differs from the source name; the single-source URL
    still attributes every point to its source, converts °C → °F, and stores
    PST + 8 h as UTC."""
    src = _make_source(session)
    t1, t2 = _pst(3), _pst(2)
    count = _parser(session, src).parse(_payload("Water Temp", "degC", [(t1, 5.0), (t2, 6.0)]))
    assert count == 2

    rows = (
        session.query(Observation)
        .filter_by(source_id=src.id, data_type=DataType.temperature)
        .order_by(Observation.observed_at)
        .all()
    )
    assert [r.value for r in rows] == [41.0, 42.8]
    stored = rows[0].observed_at.replace(tzinfo=UTC)
    assert stored == datetime.fromisoformat(t1).replace(tzinfo=UTC) + timedelta(hours=8)

    latest = session.get(LatestObservation, (src.id, DataType.temperature))
    assert latest is not None
    assert latest.value == 42.8


def test_gage_height_stored_as_gauge(session):
    src = _make_source(session, name="30C070_STG_FM")
    assert _parser(session, src).parse(_payload("Gage Height", "ft", [(_pst(1), 4.05)])) == 1
    (row,) = session.query(Observation).filter_by(source_id=src.id).all()
    assert (row.data_type, row.value) == (DataType.gauge, 4.05)


def test_html_error_page_logged_and_stores_nothing(session, caplog):
    src = _make_source(session)
    html = "<html><head><title>403 Forbidden</title></head><body></body></html>"
    with caplog.at_level(logging.ERROR, logger="kayak.parsers.wa_gov"):
        assert _parser(session, src).parse(html) == 0
    assert "JSON parse error" in caplog.text
    assert session.query(Observation).filter_by(source_id=src.id).count() == 0


def test_empty_results_store_nothing(session):
    src = _make_source(session)
    assert _parser(session, src).parse(_payload("Water Temp", "degC", [])) == 0
