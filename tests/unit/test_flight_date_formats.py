"""Flight dates must round-trip through the quote and proposal APIs."""

from datetime import date

import pytest

from ad_seller.services.flight_dates import FlightDateError, resolve_flight_dates


@pytest.mark.parametrize(
    "value",
    [
        "20280101",
        "2028-W01-1",
        " 2028-01-01",
        "2028-01-01 ",
        "20280101T00:00:00Z",
        "2028-W01-1T00:00:00",
        "2028-01-01T12:00:00Z",
        "2027-02-29",
    ],
)
def test_rejects_noncanonical_flight_dates(value):
    with pytest.raises(FlightDateError) as exc:
        resolve_flight_dates(value, "2028-03-01", today=date(2027, 1, 1))
    assert exc.value.code == "invalid_flight_dates"


def test_midnight_keeps_the_local_calendar_date():
    assert resolve_flight_dates(
        "2028-02-29T00:00:00+09:00", "2028-03-01T00:00:00Z", today=date(2028, 2, 1)
    ) == ("2028-02-29", "2028-03-01")
