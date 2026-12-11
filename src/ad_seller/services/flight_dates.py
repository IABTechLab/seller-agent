"""Flight window resolution and validation.

Flight dates are ISO 8601 calendar dates without a time zone, and both ends
are inclusive. "Today" is the UTC date, with one day of grace so a start of
today in any time zone (UTC-12 to UTC+14) is accepted.
"""

from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Optional

from fastapi import HTTPException

DEFAULT_FLIGHT_DAYS = 30
START_GRACE_DAYS = 1


class FlightDateError(ValueError):
    """A flight window that can't be booked."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _parse(value: object, field: str) -> date:
    """A flight date from a date, or an ISO 8601 date-time at midnight.

    Same rule as the shared ``QuoteRequest`` model, so quotes and proposals
    accept the same values: a date-time is reduced to its date only when its
    time is midnight (any UTC offset); a time of day is rejected.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            pass
        else:
            if moment.time() == time():
                return moment.date()
    raise FlightDateError(
        "invalid_flight_dates",
        f"{field} must be a YYYY-MM-DD date or a date-time at midnight, got {value!r}.",
    )


def resolve_flight_dates(
    flight_start: object,
    flight_end: object,
    today: Optional[date] = None,
    *,
    allow_past_start: bool = False,
) -> tuple[str, str]:
    """Return the ``(flight_start, flight_end)`` window as ISO dates.

    A missing start defaults to today and a missing end to
    ``DEFAULT_FLIGHT_DAYS`` after the start. ``allow_past_start`` is for a
    window that keeps the start of a flight already running: the start may
    then be in the past, but the end may not.

    Raises:
        FlightDateError: ``invalid_flight_dates`` for a value that isn't a
            calendar date, ``flight_start_in_past`` for a start more than
            ``START_GRACE_DAYS`` before today, ``flight_end_before_start``
            for an end before the start, ``flight_end_in_past`` for an end
            more than ``START_GRACE_DAYS`` before today.
    """
    today = today or datetime.utcnow().date()
    start = today if flight_start in (None, "") else _parse(flight_start, "flight_start")
    end = (
        start + timedelta(days=DEFAULT_FLIGHT_DAYS)
        if flight_end in (None, "")
        else _parse(flight_end, "flight_end")
    )
    earliest = today - timedelta(days=START_GRACE_DAYS)
    if start < earliest and not allow_past_start:
        raise FlightDateError(
            "flight_start_in_past",
            f"flight_start {start.isoformat()} is in the past (earliest allowed "
            f"{earliest.isoformat()}).",
        )
    if end < start:
        raise FlightDateError(
            "flight_end_before_start",
            f"flight_end {end.isoformat()} is before flight_start {start.isoformat()}.",
        )
    if end < earliest:
        raise FlightDateError(
            "flight_end_in_past",
            f"flight_end {end.isoformat()} is in the past (earliest allowed "
            f"{earliest.isoformat()}).",
        )
    return start.isoformat(), end.isoformat()


def require_flight_dates(
    flight_start: object,
    flight_end: object,
    *,
    allow_past_start: bool = False,
) -> tuple[str, str]:
    """:func:`resolve_flight_dates` for API handlers: errors become HTTP 400."""
    try:
        return resolve_flight_dates(flight_start, flight_end, allow_past_start=allow_past_start)
    except FlightDateError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": exc.code, "message": exc.message},
        ) from exc


def flight_change_errors(
    diffs: Iterable[Any], current_start: object, current_end: object
) -> list[str]:
    """Validation errors for the flight dates a change request proposes.

    ``diffs`` are change request field diffs (``field``/``new_value``). The
    proposed window is the new values over the current ones. A start that
    isn't changed may already be in the past.
    """
    proposed = {
        diff.field: diff.new_value
        for diff in diffs
        if diff.field in ("flight_start", "flight_end") and diff.new_value not in (None, "")
    }
    if not proposed:
        return []
    try:
        resolve_flight_dates(
            proposed.get("flight_start", current_start),
            proposed.get("flight_end", current_end),
            allow_past_start="flight_start" not in proposed,
        )
    except FlightDateError as exc:
        return [exc.message]
    return []
