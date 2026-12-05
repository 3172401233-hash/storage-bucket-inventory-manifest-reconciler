"""Time parsing helpers.

All timestamps are normalised to timezone-aware UTC :class:`datetime` objects so
that inventories produced in different time zones (for example an S3 inventory
run at 02:00 UTC vs. a local event time in ``+08:00``) can be compared safely.

The module only uses the Python standard library and stays compatible with
Python 3.8.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Optional

UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_DATE_ONLY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_TZ_OFFSET = re.compile(r"([+-])(\d{2}):?(\d{2})$")
_COMMON_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%d %H:%M:%S%z",
)


def to_utc(value: datetime) -> datetime:
    """Return a timezone-aware datetime converted to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_time(value: Any, field_name: str = "time") -> Optional[datetime]:
    """Parse a timestamp from common wire formats.

    Accepts ``datetime``/``date`` instances, epoch seconds (or milliseconds),
    date-only strings and ISO-8601 strings with ``Z`` or numeric offsets.
    Naive timestamps are assumed to be UTC.  ``None``/empty strings yield
    ``None``.

    Raises ``ValueError`` for values that cannot be interpreted.
    """
    if value is None or value == "":
        return None

    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, bool):
        raise ValueError("invalid timestamp %r for %s" % (value, field_name))
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1_000_000_000_000:  # milliseconds since epoch
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, tz=UTC)

    text = str(value).strip()
    if not text:
        return None

    match = _DATE_ONLY.match(text)
    if match:
        return datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            tzinfo=UTC,
        )

    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    elif "T" not in candidate and " " in candidate:
        candidate = candidate.replace(" ", "T", 1)

    # Python 3.8's fromisoformat only accepts offsets shaped ``+HH:MM``.
    offset_match = _TZ_OFFSET.search(candidate)
    if offset_match and ":" not in candidate[offset_match.start():]:
        candidate = candidate[: offset_match.start()] + (
            offset_match.group(1)
            + offset_match.group(2)
            + ":"
            + offset_match.group(3)
        )

    try:
        return to_utc(datetime.fromisoformat(candidate))
    except ValueError:
        pass

    for fmt in _COMMON_FORMATS:
        try:
            return to_utc(datetime.strptime(text, fmt))
        except ValueError:
            continue

    raise ValueError("unparseable timestamp %r for %s" % (value, field_name))


def format_time(value: Optional[datetime]) -> Optional[str]:
    """Render a datetime as a compact UTC ISO-8601 string (or ``None``)."""
    if value is None:
        return None
    utc_value = to_utc(value)
    if utc_value.microsecond:
        return utc_value.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0") + "Z"
    return utc_value.strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch() -> datetime:
    """The Unix epoch in UTC, used as a deterministic sort fallback."""
    return EPOCH
