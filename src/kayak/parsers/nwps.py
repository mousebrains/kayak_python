"""NWPS API parser for NOAA National Water Prediction Service.

Endpoint: https://api.water.noaa.gov/nwps/v1/gauges/{LID}/stageflow/observed

Returns JSON with stage (ft) and flow (kcfs) observations. Most gauges put stage
in ``primary`` and flow in ``secondary``. Flow-only gauges, such as EFBI1 and
EFJI1, swap them, so the units decide which is which.
Only observed data is stored — forecasts are not used.
"""

import json
import logging
import re
from datetime import UTC, datetime

from kayak.db.models import DataType
from kayak.parsers.base import BaseParser, ObservationRecord
from kayak.parsers.registry import register
from kayak.utils.conversions import kcfs_to_cfs, parse_datetime

logger = logging.getLogger(__name__)

# Sentinel values used by NWPS API for unavailable data
_MISSING_VALUES = {-999, -9999}

_STAGE_UNITS = ("ft",)
_FLOW_UNITS = ("kcfs", "cfs")


@register("nwps")
class NWPSParser(BaseParser):
    """NOAA National Water Prediction Service API parser.

    Parses JSON from the NWPS stageflow/observed endpoint. Extracts stage
    (ft) and flow (cfs or kcfs, converted to cfs). Sentinel values -999
    and -9999 are treated as missing data.

    T3.1 status: ``parse_records`` is the pure entry point;
    ``parse`` is a thin wrapper that feeds the records through the
    legacy ``dump_to_db``/``_flush_buffer`` path so the rest of the
    pipeline (latest-observation cache, gauge cache, unknown-station
    drop+record path) keeps working unchanged.
    """

    name = "nwps"

    def parse_records(
        self,
        text: str,
        *,
        now: datetime | None = None,
    ) -> list[ObservationRecord]:
        """Pure: text → records. No session, no DB, no logging side-effects.

        ``now`` defaults to ``datetime.now(UTC)``; tests pin it to
        defeat the clock-drift races that bit the property-test sweep
        (commit ``33e4998``).
        """
        if now is None:
            now = datetime.now(UTC)

        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return []

        # Extract station LID from URL path: .../gauges/{LID}/stageflow/...
        station = self._extract_station(self.url)

        units = {
            "primary": (data.get("primaryUnits") or "").lower(),
            "secondary": (data.get("secondaryUnits") or "").lower(),
        }
        stage_field = next((f for f, u in units.items() if u in _STAGE_UNITS), None)
        flow_field = next((f for f, u in units.items() if u in _FLOW_UNITS), None)
        flow_is_kcfs = flow_field is not None and units[flow_field] == "kcfs"

        records: list[ObservationRecord] = []
        for entry in data.get("data") or []:
            valid_time = entry.get("validTime")
            if not valid_time:
                continue

            # Strip trailing "Z" — parse_datetime handles UTC by default
            when = parse_datetime(valid_time.rstrip("Z"))
            if when is None or when > now:
                continue

            stage, flow = self._extract_stage_and_flow(entry, stage_field, flow_field, flow_is_kcfs)
            if stage is not None:
                records.append(ObservationRecord(station, DataType.gauge, when, stage))
            if flow is not None:
                records.append(ObservationRecord(station, DataType.flow, when, flow))

        return records

    def parse(self, text: str) -> int:
        """Override to keep the prior JSON-parse-error log line.

        The pure ``parse_records`` returns ``[]`` silently on malformed
        input so test callers don't have to suppress logs; this wrapper
        re-runs ``json.loads`` once (cheap) to emit the ERROR before
        delegating to ``super().parse()``.
        """
        try:
            json.loads(text)
        except (json.JSONDecodeError, TypeError):
            logger.error("JSON parse error for %s", self.url)
            return 0
        return super().parse(text)

    @staticmethod
    def _extract_stage_and_flow(
        entry: dict,
        stage_field: str | None,
        flow_field: str | None,
        flow_is_kcfs: bool,
    ) -> tuple[float | None, float | None]:
        """Extract (stage_ft, flow_cfs) from one NWPS entry.

        ``stage_field`` / ``flow_field`` name the entry key ("primary" or
        "secondary") that holds each one, or None when the gauge has neither.
        Returns None for either component when the unit dispatch says it's
        not present, the value is missing, or the value fails a unit
        sanity check (negative flow). Conversion from kcfs to cfs happens
        here so the caller only sees cfs.
        """
        stage: float | None = None
        if stage_field is not None:
            value = entry.get(stage_field)
            if value is not None and value not in _MISSING_VALUES:
                stage = float(value)

        flow: float | None = None
        if flow_field is not None:
            value = entry.get(flow_field)
            if value is not None and value not in _MISSING_VALUES:
                cfs = kcfs_to_cfs(float(value)) if flow_is_kcfs else float(value)
                if cfs >= 0:
                    flow = cfs

        return stage, flow

    @staticmethod
    def _extract_station(url: str) -> str:
        """Extract station LID from NWPS URL path."""
        m = re.search(r"/gauges/([^/]+)", url)
        return m.group(1) if m else ""
