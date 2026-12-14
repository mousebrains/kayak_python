"""Washington State Dept. of Ecology parser (Freshwater DataStream JSON).

Ecology's redesigned station pages (``continuousflowandwq/StationDetails``)
load their data from a JSON endpoint, one time series per ``ParamArray`` GUID::

    https://apps.ecology.wa.gov/continuousflowandwq/StationDetails/ReadDataV2
        ?StationCD=30C070&ParamArray=<time-series GUID>
        &PeriodStart=YYYY-MM-DD&PeriodEnd=YYYY-MM-DD

It replaced the real-time text files
(``StationData/Prod/<sta>/<sta>_{STG,DSG,WTM}_FM.TXT``), which stopped
updating on 2026-11-29. The dataset's URL carries ``StationCD`` and one
``ParamArray``; ``request_url`` adds the ``PeriodStart`` / ``PeriodEnd`` window
on each run. The GUIDs are the values of the parameter checkboxes
(``input[name=chkParam]``) on the station's ``StationDetails?sta=<sta>`` page.

Response shape: a list with one entry per requested series::

    [{"description": {"uniqueId": "<GUID>", "parameterIdentifier": "Gage Height",
                      "unit": "ft", "grades": {"-1": "Unspecified"},
                      "approvals": {"800": "Working"}, ...},
      "results": [{"d": "2026-12-13T21:15:00", "v": 5.09, "g": -1, "a": 800,
                   "m": 1, "waterYear": 2027}, ...]}]

``d`` is naive Pacific *standard* time all year (no DST). The source rows set
``timezone: Etc/GMT+8``, and ``_localize`` applies it. This was checked on
2026-12-13: the timestamps match the old text files at zero offset, and both
DST changeover days have 96 unique 15-minute points.

Quality: the old files' numeric 1-199 quality band is gone. Every point seen
so far, including a year of reviewed history, is grade -1 "Unspecified" and
approval 800 "Working". The parser drops grade -2 "Unusable" points and keeps
the rest.
"""

import json
import logging
import math
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from kayak.db.models import DataType
from kayak.parsers.base import BaseParser, ObservationRecord
from kayak.parsers.registry import register
from kayak.utils.conversions import celsius_to_fahrenheit

logger = logging.getLogger(__name__)

# parameterIdentifier → (data type, accepted units). A series with any other
# parameter or unit is skipped with a warning, never guessed at.
_PARAMETERS: dict[str, tuple[DataType, frozenset[str]]] = {
    "Discharge": (DataType.flow, frozenset({"ft^3/s"})),
    "Gage Height": (DataType.gauge, frozenset({"ft"})),
    "Water Temp": (DataType.temperature, frozenset({"degC", "degF"})),
}

_UNUSABLE_GRADE = -2

# Request window. Normally a day back from now; after a gap, back to the
# newest stored observation, but never more than _MAX_LOOKBACK. Each end is
# then padded by a calendar day: the period is in Ecology's PST dates, so the
# padding covers the 8-hour UTC offset and gives a day of overlap.
#
# Once a day (the run in _REFRESH_HOUR_UTC; the pipeline runs hourly) the
# window reaches back _REFRESH_LOOKBACK instead. That picks up points Ecology
# posts late (e.g. a logger download after a site visit fills an upstream
# telemetry hole, after newer points have already landed) and edits to recent
# provisional data. The old water-year files caught both on every run. 28
# days plus the pad stays inside decimate's 30-day keep-everything window, so
# the refresh never re-inserts points decimate has already thinned.
_MIN_LOOKBACK = timedelta(days=1)
_REFRESH_LOOKBACK = timedelta(days=28)
_REFRESH_HOUR_UTC = 11  # 03:12 PST with the pipeline at *:12
_MAX_LOOKBACK = timedelta(days=60)
_PAD = timedelta(days=1)
_PERIOD_KEYS = frozenset({"periodstart", "periodend"})


@register("wa.gov")
class WaGovParser(BaseParser):
    """WA Dept. of Ecology Freshwater DataStream (``ReadDataV2``) JSON parser."""

    name = "wa.gov"
    wants_latest_observation = True

    @classmethod
    def request_url(cls, url: str, *, latest: datetime | None, now: datetime) -> str:
        """Add this run's ``PeriodStart`` / ``PeriodEnd`` to the dataset URL.

        The window starts a day back (``_REFRESH_LOOKBACK`` in the daily
        refresh hour), or at ``latest`` if that is older, so a gap left by an
        outage fills on the next run. It reaches back at most
        ``_MAX_LOOKBACK``. ``latest`` is None for a source with no
        observations; that also gets the full ``_MAX_LOOKBACK``. Any period
        already in the URL is replaced.
        """
        oldest = now - _MAX_LOOKBACK
        lookback = _REFRESH_LOOKBACK if now.hour == _REFRESH_HOUR_UTC else _MIN_LOOKBACK
        start = now - lookback
        if latest is None:
            start = oldest
        else:
            if latest.tzinfo is None:
                latest = latest.replace(tzinfo=now.tzinfo)
            start = max(min(start, latest), oldest)
        parts = urlsplit(url)
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.lower() not in _PERIOD_KEYS
        ]
        query.append(("PeriodStart", (start - _PAD).date().isoformat()))
        query.append(("PeriodEnd", (now + _PAD).date().isoformat()))
        return urlunsplit(parts._replace(query=urlencode(query)))

    def parse(self, text: str) -> int:
        """Log a JSON decode failure (e.g. an HTML error page) before parsing."""
        try:
            json.loads(text)
        except (json.JSONDecodeError, TypeError):
            logger.error("JSON parse error for %s", self.url)
            return 0
        return super().parse(text)

    def parse_records(self, text: str) -> list[ObservationRecord]:
        """Pure: ReadDataV2 JSON → records. No session, no DB.

        Each series' ``description.uniqueId`` (the time-series GUID) is the
        record's station. On the normal one-series-per-URL ``fetch_url`` row,
        the lone source takes every record whatever its station name. Naive
        timestamps are localized through ``source_tz_map``.
        """
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(payload, list):
            return []
        records: list[ObservationRecord] = []
        for series in payload:
            if isinstance(series, dict):
                records.extend(self._series_records(series))
        return records

    def _series_records(self, series: dict) -> list[ObservationRecord]:
        """Records for one ``{"description", "results"}`` entry."""
        description = series.get("description")
        results = series.get("results")
        if not isinstance(description, dict) or not isinstance(results, list):
            return []
        param = description.get("parameterIdentifier")
        unit = description.get("unit")
        station = str(description.get("uniqueId") or "")
        mapping = _PARAMETERS.get(str(param))
        if mapping is None or unit not in mapping[1]:
            logger.warning(
                "Skipping wa.gov series %s: unsupported parameter %r / unit %r on %s",
                station,
                param,
                unit,
                self.url,
            )
            return []
        data_type = mapping[0]
        to_fahrenheit = unit == "degC"
        records: list[ObservationRecord] = []
        for point in results:
            record = self._point_record(point, station, data_type, to_fahrenheit)
            if record is not None:
                records.append(record)
        return records

    def _point_record(
        self, point: object, station: str, data_type: DataType, to_fahrenheit: bool
    ) -> ObservationRecord | None:
        """One ``{"d", "v", "g", ...}`` point, or None if it is unusable."""
        if not isinstance(point, dict) or point.get("g") == _UNUSABLE_GRADE:
            return None
        value = point.get("v")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        if not math.isfinite(value):
            return None
        try:
            when = datetime.fromisoformat(str(point.get("d")))
        except ValueError:
            return None
        val = float(value)
        if to_fahrenheit:
            val = celsius_to_fahrenheit(val)
        return ObservationRecord(station, data_type, self._localize(when, station), val)
