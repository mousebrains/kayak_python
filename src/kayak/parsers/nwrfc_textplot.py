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

The schema is inferred from the column-header row at the top of the
table. A page with *no* header row falls back to a 1-column flow/inflow
heuristic (covers truncated/error bodies and test fixtures). A page whose
header row *is* present but names a column we don't map — ``pe=HP``'s
"Pool Height", say — yields nothing at all: the label is a known-unknown,
and guessing "flow" there would republish a pool elevation or a
temperature as a discharge. Stale is recoverable; wrong is not.

Timestamps are Pacific wall-clock time, resolved row by row against
``America/Los_Angeles`` (issue #231). The page carries one ``(PDT)`` or
``(PST)`` marker for its whole ~11-day span, naming the zone in force when
it was generated, so a page fetched in the days after a DST transition
mislabels the rows logged before it. Applying that one fixed offset to every
row put them an hour off. The marker is used only as evidence that the page
is Pacific local time; the offset comes from ``zoneinfo`` per row. In the
repeated fall-back hour the two copies of each stamp are told apart by
their order on the page. A page with no marker at all stores nothing, for
the same reason as an unmapped column: the alternative was stamping local
time as UTC, a silent 7-8 hour shift.
"""

import logging
import re
from collections import Counter
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from kayak.db.models import DataType
from kayak.parsers.base import BaseParser, ObservationRecord
from kayak.parsers.registry import register
from kayak.utils.conversions import parse_datetime, safe_float

logger = logging.getLogger(__name__)

# NWRFC publishes every textPlot page in Pacific wall-clock time.
_PACIFIC = ZoneInfo("America/Los_Angeles")

_LABEL_TO_DTYPE = {
    "stage": DataType.gauge,
    "discharge": DataType.flow,
    "inflow": DataType.inflow,
    "temperature": DataType.temperature,
}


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
        text_lower = text.lower()
        pacific_marked = "(pdt)" in text_lower or "(pst)" in text_lower

        value_dtypes = self._infer_value_columns(text)
        if not value_dtypes:
            # Header named a column we don't map (already logged). Refuse the
            # page rather than let a zero-width row regex quietly match nothing.
            return []

        # Build the row regex: datetime + N value cells (one <td> each).
        value_re = r"\s*<td[^>]*>\s*([\d.]+)\s*</td>" * len(value_dtypes)
        pattern = (
            r"<tr>\s*"
            r"<td[^>]*>\s*([\d]{4}-[\d]{2}-[\d]{2}\s+[\d]{2}:[\d]{2})\s*</td>" + value_re
        )

        rows = _naive_rows(pattern, text)
        if not rows:
            return []
        if not pacific_marked:
            logger.error(
                "textPlot page for %s carries no (PDT)/(PST) marker; storing nothing "
                "rather than guessing its timezone (%d rows)",
                station,
                len(rows),
            )
            return []

        stamps = _resolve_pacific([naive for naive, _ in rows], station)
        records: list[ObservationRecord] = []
        for (_, m), when in zip(rows, stamps, strict=True):
            if when > now:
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

        Returns ``[]`` when that header is present but names a column
        outside ``_LABEL_TO_DTYPE``. The heuristic below is only for
        bodies with *no* header — truncated, error pages, or the
        simplified shape used in unit tests — where a 1-column
        flow/inflow guess is the best available. Once a header has
        parsed, the page has told us its schema, and an unmapped label
        means we don't understand it: emitting nothing (a visibly stale
        gauge) beats relabelling the column as flow. Note this refusal is
        per-page and total, because the 1-column fallback would otherwise
        re-capture column 1 under the wrong type and corrupt an adjacent
        *known* column too.
        """
        m = re.search(
            r"<tr>\s*<td[^>]*>\s*Date/Time[^<]*</td>"
            r"((?:\s*<td[^>]*>[^<]*</td>)+)\s*</tr>",
            text,
            re.IGNORECASE,
        )
        if m is not None:
            cells = re.findall(r"<td[^>]*>([^<]*)</td>", m.group(1))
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
            # Unconditional: a header that parsed is the page stating its
            # schema, so the heuristic below must stay out of it. An empty
            # observed half (forecast_split == 0) is still a statement — it
            # says there are no observed columns — and returning [] here is
            # what keeps `if dtypes:` from quietly handing it to the flow
            # guess, the one shape this whole method argues against.
            return dtypes

        # Reached only when the body carries no header row at all: truncated
        # responses, error pages, the simplified unit fixtures.
        if ">inflow<" in text.lower():
            return [DataType.inflow]
        return [DataType.flow]

    @staticmethod
    def _extract_station(url: str) -> str:
        """Extract station LID from textPlot URL query string."""
        m = re.search(r"[?&]id=([^&]+)", url)
        return m.group(1) if m else ""


def _naive_rows(pattern: str, text: str) -> list[tuple[datetime, re.Match[str]]]:
    """Each data row with its naive (still zone-less) wall-clock stamp."""
    rows: list[tuple[datetime, re.Match[str]]] = []
    for m in re.finditer(pattern, text):
        naive = parse_datetime(m.group(1).strip(), assume_naive=True)
        if naive is not None:
            rows.append((naive, m))
    return rows


def _resolve_pacific(naives: list[datetime], station: str) -> list[datetime]:
    """Resolve the page's naive Pacific wall-clock stamps to UTC, row by row.

    Each stamp takes the offset in force at that instant, which is what makes
    a page spanning a DST transition come out right (#231).

    The fall-back hour (01:00-01:59 on the first Sunday of November) happens
    twice, so a wall-clock page lists each of its stamps twice. Page order
    tells the copies apart: the first copy met is the earlier instant (PDT,
    ``fold=0``) on an oldest-first page and the later one (PST, ``fold=1``)
    on a newest-first page, which is how NWRFC orders its observed rows.
    A stamp seen only once in that hour cannot be placed with certainty and
    gets the same "first copy" rule.

    A stamp inside the spring-forward gap (02:00-02:59 on the second Sunday
    of March) cannot occur in wall-clock time at all. Seeing one means the
    page is not wall-clock local after all; it is logged so that the next
    transition confirms or refutes the assumption behind this function.
    zoneinfo resolves it with the pre-transition offset.
    """
    descending = len(naives) > 1 and naives[0] > naives[-1]
    first_fold = 1 if descending else 0
    seen: Counter[datetime] = Counter()
    gap_rows = 0
    out: list[datetime] = []
    for naive in naives:
        early = naive.replace(tzinfo=_PACIFIC, fold=0)
        late = naive.replace(tzinfo=_PACIFIC, fold=1)
        if early.utcoffset() == late.utcoffset():
            aware = early
        elif early.astimezone(UTC).astimezone(_PACIFIC).replace(tzinfo=None) == naive:
            # Ambiguous (fall back): both readings are real instants.
            fold = first_fold if seen[naive] == 0 else 1 - first_fold
            seen[naive] += 1
            aware = naive.replace(tzinfo=_PACIFIC, fold=fold)
        else:
            # Nonexistent (spring forward): no instant has this wall time.
            gap_rows += 1
            aware = early
        out.append(aware.astimezone(UTC))
    if gap_rows:
        logger.warning(
            "textPlot page for %s has %d row(s) stamped inside the spring-forward "
            "gap, which wall-clock Pacific time cannot produce; its rows may carry "
            "a fixed offset instead (see #231)",
            station,
            gap_rows,
        )
    return out
