"""AQUARIUS WebPortal bulk-export CSV parser.

Aquatic Informatics' WebPortal is the public data site several operators run.
Single feed today: Idaho Power's portal (``idastream.idahopower.com``). A plain
GET with no sign-in returns one or more time series as CSV::

    https://idastream.idahopower.com/Export/BulkExport
        ?DateRange=Days7&TimeZone=0&Interval=PointsAsRecorded&ExportFormat=csv
        &Datasets[0].DatasetName=Flow HR.15@13167505
        &Datasets[0].Calculation=Instantaneous&Datasets[0].UnitId=

Response shape: a title row, three rows naming each column's location id,
location name and series label, a header row with the time zone and units, then
the points (CRLF line ends)::

    #Bulk Export - Points as recorded,
    ,13167505
    ,"E Fk Bruneau Riv nr Hot Springs, ID"
    ,Flow HR.15
    Timestamp (UTC),Value (ft^3/s)
    2026-12-29 01:00:00,4.56

Records are keyed by location id. Three things to know:

* **Time zone.** ``TimeZone=0`` in the URL asks for UTC, and the header then says
  ``Timestamp (UTC)``. Any other header is refused with an error, because its
  points would be stored hours off. Checked on 2026-12-28: a point matches the
  same reading republished elsewhere with an explicit UTC time.
* **Wrong series name.** The portal answers an unknown ``DatasetName`` with a
  200 and a CSV that has no series columns. That is logged as an error; it would
  otherwise look like a quiet gauge.
* **Missing points.** They come as an empty cell or ``NaN`` and are dropped.
  Zero is a real reading (the East Fork Bruneau dries up in late summer).
"""

import csv
import logging
import re

from kayak.db.models import DataType
from kayak.parsers.base import BaseParser, ObservationRecord
from kayak.parsers.registry import register
from kayak.utils.conversions import parse_datetime, safe_float

logger = logging.getLogger(__name__)

_TIME_HEADER = "Timestamp (UTC)"
_VALUE_HEADER_RE = re.compile(r"^Value \((?P<unit>.+)\)$")

# Column unit → data type. A series in any other unit is skipped with a warning,
# never guessed at: "ft" alone could be a river stage or a reservoir elevation.
_UNITS: dict[str, DataType] = {"ft^3/s": DataType.flow}


@register("aquarius")
class AquariusParser(BaseParser):
    """AQUARIUS WebPortal bulk-export CSV parser (flow, UTC timestamps)."""

    name = "aquarius"

    def parse_records(self, text: str) -> list[ObservationRecord]:
        rows = list(csv.reader(text.splitlines()))
        header = next(
            (i for i, r in enumerate(rows) if r and r[0].strip().startswith("Timestamp")), None
        )
        if header is None:
            logger.error("No AQUARIUS timestamp header in the response from %s", self.url)
            return []
        if rows[header][0].strip() != _TIME_HEADER:
            logger.error(
                "AQUARIUS export from %s is not in UTC (%r); check TimeZone=0 in the URL",
                self.url,
                rows[header][0],
            )
            return []

        columns = self._columns(rows[:header], rows[header])
        records: list[ObservationRecord] = []
        for row in rows[header + 1 :]:
            when = parse_datetime(row[0]) if row else None
            if when is None:
                continue
            for i, (station, data_type) in columns.items():
                val = safe_float(row[i]) if i < len(row) else None
                if val is not None and val >= 0:
                    records.append(ObservationRecord(station, data_type, when, val))
        return records

    def _columns(
        self, preamble: list[list[str]], header: list[str]
    ) -> dict[int, tuple[str, DataType]]:
        """Map each usable column index to its (location id, data type)."""
        if len(header) < 2:
            logger.error("AQUARIUS export from %s has no series; check DatasetName", self.url)
            return {}
        # The location-id row is the first one after the "#Bulk Export" title.
        ids = next((r for r in preamble if r and not r[0].startswith("#")), [])
        columns: dict[int, tuple[str, DataType]] = {}
        for i, cell in enumerate(header[1:], start=1):
            station = ids[i].strip() if i < len(ids) else ""
            match = _VALUE_HEADER_RE.match(cell.strip())
            data_type = _UNITS.get(match["unit"]) if match else None
            if not station or data_type is None:
                logger.warning(
                    "Skipping AQUARIUS column %d (%r, station %r) from %s",
                    i,
                    cell,
                    station,
                    self.url,
                )
                continue
            columns[i] = (station, data_type)
        return columns
