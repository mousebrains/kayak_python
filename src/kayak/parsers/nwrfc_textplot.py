"""NWRFC textPlot parser for observed inflow/discharge/stage data.

Endpoint: https://www.nwrfc.noaa.gov/station/flowplot/textPlot.cgi?id={LID}&pe={PE}

Returns an HTML table whose left half is observed data and right half
is forecast. Only observed data is stored. The number of value columns
per side depends on the station and ``pe`` (Physical Element) query:

* ``pe=QI`` (inflow) / ``pe=QR`` (river discharge) — 1 value column.
* ``pe=HG`` on a gage-only station — 1 value column (Stage).
* ``pe=HG`` on a rated station — 2 value columns (Stage + Discharge),
  which we emit as gauge + flow for the same timestamp.
* ``pe=TW`` (water temperature) — 1 value column (Temperature), already
  in °F, which is the unit the rest of the pipeline stores.

The column-header row at the top of the table states both the schema and
the timezone, and a page is stored only when that row states both:

* **Schema:** the value columns are read from the header's labels. A
  header that names a column we don't map (``pe=HP``'s "Pool Height",
  say) yields nothing at all: the label is a known-unknown, and guessing
  "flow" there would republish a pool elevation or a temperature as a
  discharge.
* **Timezone:** every row is printed at the one fixed offset named in the
  Observed half's ``Date/Time (PST)`` cell, including rows logged before
  a DST change that the page still shows. Prod data from the 2026-11-01
  changeover settled this (#231). Only that cell counts: the Forecast
  half has its own ``Date/Time (…)`` cell and an "Issued: … PST" stamp,
  and neither describes the observed rows. A page whose Observed cell
  names no zone ``parse_datetime`` knows stores nothing, since the
  alternative is reading local time as UTC, a silent 7-8 hour shift.

A body with no header row (an error page, or a page that has changed
shape) states neither, so it stores nothing. Stale is recoverable; wrong
is not.
"""

import logging
import re
from datetime import UTC, datetime

from kayak.db.models import DataType
from kayak.parsers.base import BaseParser, ObservationRecord
from kayak.parsers.registry import register
from kayak.utils.conversions import TIMEZONE_OFFSETS, parse_datetime, safe_float

logger = logging.getLogger(__name__)

_LABEL_TO_DTYPE = {
    "stage": DataType.gauge,
    "discharge": DataType.flow,
    "inflow": DataType.inflow,
    "temperature": DataType.temperature,
}

# The column-header row: its leading (Observed) Date/Time cell, then the rest.
_HEADER_ROW_RE = re.compile(
    r"<tr>\s*<td[^>]*>\s*(Date/Time[^<]*)</td>((?:\s*<td[^>]*>[^<]*</td>)+)\s*</tr>",
    re.IGNORECASE,
)
_CELL_RE = re.compile(r"<td[^>]*>([^<]*)</td>")
# A data row's opening: what a page has rows of even when its header row isn't
# one _HEADER_ROW_RE recognises.
_DATA_ROW_RE = re.compile(r"<tr>\s*<td[^>]*>\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*</td>")
_ZONE_MARKER_RE = re.compile(r"\(\s*([A-Za-z]+)\s*\)")


def _header_row(text: str) -> tuple[str, list[str]] | None:
    """The header row's Observed Date/Time cell text and the cells after it."""
    m = _HEADER_ROW_RE.search(text)
    if m is None:
        return None
    return m.group(1), _CELL_RE.findall(m.group(2))


@register("nwrfc.textplot")
class NWRFCTextPlotParser(BaseParser):
    """NW River Forecast Center HTML table parser.

    Parses observed-data HTML tables from the NWRFC textPlot endpoint.
    Reads the column-header row to decide which DataType each value cell
    represents, then walks each data row capturing the leading observed
    columns. Forecast columns sit later in the row and aren't anchored
    to ``<tr>``, so they're naturally skipped.
    """

    name = "nwrfc.textplot"

    def parse_records(
        self,
        text: str,
        *,
        now: datetime | None = None,
    ) -> list[ObservationRecord]:
        """Pure: HTML → records. No session, no DB.

        Returns ``[]`` for empty/malformed bodies — the regex-based
        extraction is tolerant by design (no exceptions to catch).
        """
        if now is None:
            now = datetime.now(UTC)

        station = self._extract_station(self.url)

        value_dtypes = self._infer_value_columns(text)
        if not value_dtypes:
            # No header row, or it named a column we don't map (already logged).
            # Refuse the page rather than let a zero-width row regex quietly
            # match nothing. A page with data rows but no header row we
            # recognise (say NWRFC changed its markup) is an error too, or the
            # gauge would just go stale with nothing in the log.
            if _header_row(text) is None and (n := len(_DATA_ROW_RE.findall(text))):
                logger.error(
                    "textPlot page for %s: %d data rows but no header row recognised; "
                    "storing nothing",
                    self._extract_station(self.url),
                    n,
                )
            return []

        # Build the row regex: datetime + N value cells (one <td> each).
        value_re = r"\s*<td[^>]*>\s*([\d.]+)\s*</td>" * len(value_dtypes)
        pattern = (
            r"<tr>\s*"
            r"<td[^>]*>\s*([\d]{4}-[\d]{2}-[\d]{2}\s+[\d]{2}:[\d]{2})\s*</td>" + value_re
        )
        rows = list(re.finditer(pattern, text))

        zone = self._observed_zone(text)
        if zone is None:
            if rows:
                header = _header_row(text)
                logger.error(
                    "textPlot page for %s: Observed header %r names no known timezone; "
                    "storing nothing rather than guessing (%d rows)",
                    station,
                    header[0].strip() if header else None,
                    len(rows),
                )
            return []

        records: list[ObservationRecord] = []
        for m in rows:
            when = parse_datetime(m.group(1).strip(), tz_name=zone)
            if when is None or when > now:
                continue
            for i, dt in enumerate(value_dtypes):
                val = safe_float(m.group(i + 2))
                if val is None or val < 0:
                    continue
                records.append(ObservationRecord(station, dt, when, val))
        return records

    @staticmethod
    def _infer_value_columns(text: str) -> list[DataType]:
        """Pick a DataType for each observed value column.

        Real NWRFC pages carry one header row like::

            <tr><td>Date/Time (PDT)</td><td>Stage</td><td>Discharge</td>
                <td>Date/Time (PDT)</td><td>Stage</td><td>Discharge</td></tr>

        The observed columns are everything up to the *second* Date/Time
        cell (which begins the forecast half).

        Returns ``[]`` when there is no header row, and when the header
        names a column outside ``_LABEL_TO_DTYPE``. An unmapped label means
        we don't understand the page: emitting nothing (a visibly stale
        gauge) beats relabelling the column as flow. The refusal is
        per-page and total, so an unmapped column can't take a *known*
        neighbour down with it under the wrong type. A body with no header
        row used to get a 1-column flow/inflow guess. It no longer does,
        because such a body names no timezone either, so
        ``parse_records`` could not store it anyway.
        """
        header = _header_row(text)
        if header is None:
            return []
        cells = header[1]
        forecast_split = next(
            (i for i, c in enumerate(cells) if "date/time" in c.lower()),
            len(cells),
        )
        observed = [c.strip() for c in cells[:forecast_split]]
        dtypes: list[DataType] = []
        for c in observed:
            dt = _LABEL_TO_DTYPE.get(c.lower())
            if dt is None:
                logger.error(
                    "unmapped textPlot column %r in header %r; storing nothing",
                    c,
                    observed,
                )
                return []
            dtypes.append(dt)
        # An empty observed half (forecast_split == 0) returns [] too: it says
        # the page has no observed columns.
        return dtypes

    @staticmethod
    def _observed_zone(text: str) -> str | None:
        """The timezone named by the Observed Date/Time cell, e.g. ``"PST"``.

        NWRFC prints every observed row at that one fixed offset (#231), so
        it is the only marker that describes them. The Forecast half's own
        ``Date/Time (…)`` cell, and anything else on the page, is ignored.
        Returns ``None`` when there is no header row, when the cell names no
        zone, and when the zone isn't one ``parse_datetime`` knows.
        """
        header = _header_row(text)
        if header is None:
            return None
        m = _ZONE_MARKER_RE.search(header[0])
        if m is None:
            return None
        zone = m.group(1).upper()
        # Only real zone labels: TIMEZONE_OFFSETS also holds USBR's one-letter
        # codes (P, M, ...), and "(P)" here would otherwise be read as one.
        return zone if len(zone) >= 3 and zone in TIMEZONE_OFFSETS else None

    @staticmethod
    def _extract_station(url: str) -> str:
        """Extract station LID from textPlot URL query string."""
        m = re.search(r"[?&]id=([^&]+)", url)
        return m.group(1) if m else ""
