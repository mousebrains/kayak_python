"""Property-based tests for the wa.gov (WA Ecology ReadDataV2 JSON) parser.

Invariants: parse_records never raises on point dicts of any shape. A point
becomes a record exactly when its grade isn't -2 ("Unusable"), its value is a
finite number, and its timestamp parses. ``request_url`` always yields a
period that ends after ``now``, starts no later than a day before ``now``,
covers the newest stored point (or reaches the 60-day cap), and spans at most
the cap plus padding.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qsl, urlsplit

from hypothesis import given, settings
from hypothesis import strategies as st

from kayak.parsers.wa_gov import WaGovParser

_HSETTINGS = settings(derandomize=True, database=None, deadline=None, max_examples=100)

_URL = "https://apps.ecology.wa.gov/continuousflowandwq/StationDetails/ReadDataV2?ParamArray=g"

_json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**6), max_value=10**6),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12),
)
_timestamps = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31)).map(
    lambda d: d.replace(microsecond=0).isoformat()
)


def _parse(points: list) -> list:
    payload = [
        {
            "description": {"uniqueId": "g", "parameterIdentifier": "Gage Height", "unit": "ft"},
            "results": points,
        }
    ]
    parser = WaGovParser(url=_URL, session=None)  # type: ignore[arg-type]
    return parser.parse_records(json.dumps(payload))


@_HSETTINGS
@given(
    st.lists(
        st.dictionaries(st.sampled_from(["d", "v", "g", "a", "m", "x"]), _json_scalars),
        max_size=8,
    )
)
def test_never_raises_on_arbitrary_points(points):
    _parse(points)


@_HSETTINGS
@given(
    d=_timestamps,
    v=st.one_of(
        st.floats(allow_nan=True, allow_infinity=True), st.integers(-(10**6), 10**6), st.none()
    ),
    g=st.one_of(st.integers(min_value=-3, max_value=20), st.none()),
)
def test_kept_iff_usable_finite_number(d, v, g):
    recs = _parse([{"d": d, "v": v, "g": g, "a": 800}])
    usable = v is not None and math.isfinite(v) and g != -2
    assert len(recs) == (1 if usable else 0)
    if usable:
        assert recs[0].value == float(v)
        assert recs[0].observed_at == datetime.fromisoformat(d)


@_HSETTINGS
@given(
    now=st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2035, 1, 1)),
    lag=st.one_of(st.none(), st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=900))),
)
def test_request_window_bounds(now, lag):
    now = now.replace(tzinfo=UTC)
    latest = None if lag is None else now - lag
    url = WaGovParser.request_url(_URL, latest=latest, now=now)
    query = dict(parse_qsl(urlsplit(url).query))
    start = date.fromisoformat(query["PeriodStart"])
    end = date.fromisoformat(query["PeriodEnd"])
    assert query["ParamArray"] == "g"
    assert end > now.date()
    assert start <= (now - timedelta(days=1)).date()
    assert (end - start).days <= 60 + 3
    # The window covers the newest stored point (in Ecology's PST dates), or
    # reaches the 60-day cap when that point is older.
    if latest is not None and latest >= now - timedelta(days=60):
        assert start <= (latest - timedelta(hours=8)).date()
    else:
        assert start <= (now - timedelta(days=60)).date()
