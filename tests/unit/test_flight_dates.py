"""Flight window rules for quotes: no past starts, no end before start."""

import sys
from datetime import date, datetime, timedelta
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.services import quote_service  # noqa: E402
from ad_seller.services.flight_dates import (  # noqa: E402
    DEFAULT_FLIGHT_DAYS,
    FlightDateError,
    resolve_flight_dates,
)

TODAY = date(2026, 12, 9)


def _days(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def _real_days(n: int) -> str:
    return (datetime.utcnow().date() + timedelta(days=n)).isoformat()


# =============================================================================
# resolve_flight_dates
# =============================================================================


class TestResolveFlightDates:
    def test_future_window_is_returned_unchanged(self):
        assert resolve_flight_dates(_days(7), _days(30), today=TODAY) == (_days(7), _days(30))

    def test_start_today_is_accepted(self):
        assert resolve_flight_dates(_days(0), _days(1), today=TODAY) == (_days(0), _days(1))

    def test_one_day_flight_is_accepted(self):
        assert resolve_flight_dates(_days(5), _days(5), today=TODAY) == (_days(5), _days(5))

    def test_start_one_day_back_is_accepted_for_time_zones_behind_utc(self):
        assert resolve_flight_dates(_days(-1), _days(10), today=TODAY)[0] == _days(-1)

    @pytest.mark.parametrize(
        "value",
        ["2027-01-01", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00+05:30", "2027-01-01T00:00:00"],
    )
    def test_dates_and_midnight_date_times_resolve_to_the_date(self, value):
        assert resolve_flight_dates(value, "2027-01-31", today=TODAY) == (
            "2027-01-01",
            "2027-01-31",
        )

    @pytest.mark.parametrize(
        "value",
        [
            "2027-01-01T10:30:00Z",
            "2027-01-01T00:00:01Z",
            "2027-01-01T23:59:59+05:30",
            "01/01/2027",
            "2027-13-01T00:00:00Z",
        ],
    )
    def test_time_of_day_and_garbage_are_invalid(self, value):
        with pytest.raises(FlightDateError) as err:
            resolve_flight_dates(value, "2027-01-31", today=TODAY)
        assert err.value.code == "invalid_flight_dates"

    def test_rule_matches_the_shared_quote_model(self):
        from iab_agentic_primitives.protocol import QuoteRequest

        for value in ["2027-01-01T00:00:00Z", "2027-01-01T00:00:00+05:30", "2027-01-01T10:30:00Z"]:
            try:
                wire = QuoteRequest(
                    idempotency_key="k", product_id="p", deal_type="PD", flight_start=value
                ).flight_start.isoformat()
            except ValueError:
                wire = None
            try:
                ours = resolve_flight_dates(value, "2027-01-31", today=TODAY)[0]
            except FlightDateError:
                ours = None
            assert ours == wire, value

    def test_no_dates_default_to_today_plus_default_length(self):
        assert resolve_flight_dates(None, None, today=TODAY) == (
            _days(0),
            _days(DEFAULT_FLIGHT_DAYS),
        )

    def test_empty_strings_are_treated_as_missing(self):
        assert resolve_flight_dates("", "", today=TODAY) == (_days(0), _days(DEFAULT_FLIGHT_DAYS))

    def test_default_end_follows_the_start_not_today(self):
        assert resolve_flight_dates(_days(60), None, today=TODAY) == (
            _days(60),
            _days(60 + DEFAULT_FLIGHT_DAYS),
        )

    def test_only_end_defaults_start_to_today(self):
        assert resolve_flight_dates(None, _days(10), today=TODAY) == (_days(0), _days(10))

    def test_date_objects_are_accepted(self):
        assert resolve_flight_dates(TODAY, TODAY + timedelta(days=3), today=TODAY) == (
            _days(0),
            _days(3),
        )

    def test_datetime_values_are_reduced_to_dates(self):
        assert resolve_flight_dates(datetime(2026, 12, 20, 23, 30), None, today=TODAY) == (
            "2026-12-20",
            "2027-01-19",
        )

    def test_year_rollover(self):
        today = date(2026, 12, 31)
        assert resolve_flight_dates("2027-01-01", "2027-01-31", today=today) == (
            "2027-01-01",
            "2027-01-31",
        )

    def test_leap_day_start_default_end(self):
        assert resolve_flight_dates("2028-02-29", None, today=TODAY) == (
            "2028-02-29",
            "2028-03-30",
        )

    @pytest.mark.parametrize("start", [_days(-2), "2025-01-01"])
    def test_start_in_the_past_is_rejected(self, start):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates(start, _days(10), today=TODAY)
        assert exc.value.code == "flight_start_in_past"

    def test_end_before_start_is_rejected(self):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates(_days(10), _days(3), today=TODAY)
        assert exc.value.code == "flight_end_before_start"

    def test_past_end_with_default_start_is_rejected(self):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates(None, _days(-1), today=TODAY)
        assert exc.value.code == "flight_end_before_start"

    def test_past_start_is_reported_before_inverted_window(self):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates("2025-03-10", "2025-03-01", today=TODAY)
        assert exc.value.code == "flight_start_in_past"

    @pytest.mark.parametrize(
        "value",
        [
            "2027-02-30",
            "2027-13-01",
            "01/04/2027",
            "tomorrow",
            "   ",
            20270104,
            True,
            ["2027-01-04"],
        ],
    )
    def test_non_dates_are_rejected(self, value):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates(value, None, today=TODAY)
        assert exc.value.code == "invalid_flight_dates"

    def test_today_defaults_to_the_utc_date(self):
        start, _ = resolve_flight_dates(None, None)
        assert start == datetime.utcnow().date().isoformat()


# =============================================================================
# quote_service.create_quote
# =============================================================================


def _product():
    from ad_seller.models.core import DealType, PricingModel
    from ad_seller.models.flow_state import ProductDefinition

    return ProductDefinition(
        product_id="disp-1",
        name="Display",
        inventory_type="display",
        supported_deal_types=[DealType.PREFERRED_DEAL],
        supported_pricing_models=[PricingModel.CPM],
        base_cpm=12.0,
        floor_cpm=8.0,
        minimum_impressions=10_000,
    )


def _catalog():
    return {"products": {"disp-1": _product()}, "inventory_types": ["display"]}


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_quote = AsyncMock(side_effect=lambda qid: store.get(f"quote:{qid}"))
    storage.set_quote = AsyncMock(
        side_effect=lambda qid, data, ttl=86400: store.__setitem__(f"quote:{qid}", data)
    )
    storage._store = store
    return storage


@pytest.fixture
def client():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


def _public():
    from ad_seller.models.buyer_identity import BuyerContext, BuyerIdentity

    return BuyerContext(identity=BuyerIdentity(), is_authenticated=False)


def _request(flight_start=None, flight_end=None):
    request = MagicMock()
    request.product_id = "disp-1"
    request.deal_type = "PD"
    request.impressions = 100_000
    request.flight_start = flight_start
    request.flight_end = flight_end
    request.target_cpm = None
    return request


class TestCreateQuoteFlightDates:
    async def test_valid_window_is_stored_on_the_quote(self, mock_storage):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            quote = await quote_service.create_quote(
                _request(_real_days(7), _real_days(36)), _public(), _catalog()
            )
        stored = mock_storage._store[f"quote:{quote['quote_id']}"]
        assert stored["terms"]["flight_start"] == _real_days(7)
        assert stored["terms"]["flight_end"] == _real_days(36)

    async def test_start_only_gets_end_relative_to_start(self, mock_storage):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            quote = await quote_service.create_quote(
                _request(_real_days(60), None), _public(), _catalog()
            )
        assert quote["terms"]["flight_end"] == _real_days(60 + DEFAULT_FLIGHT_DAYS)

    @pytest.mark.parametrize(
        ("start", "end", "code"),
        [
            ("2025-01-01", "2025-01-31", "flight_start_in_past"),
            (_real_days(10), _real_days(3), "flight_end_before_start"),
            ("not-a-date", None, "invalid_flight_dates"),
        ],
    )
    async def test_invalid_window_is_rejected_before_anything_is_stored(
        self, mock_storage, start, end, code
    ):
        from fastapi import HTTPException

        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            pytest.raises(HTTPException) as exc,
        ):
            await quote_service.create_quote(_request(start, end), _public(), _catalog())
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == code
        assert mock_storage._store == {}


# =============================================================================
# POST /api/v1/quotes
# =============================================================================


# Keyless quote requests take the anonymous PUBLIC-tier path, which is opt-in.
@pytest.mark.usefixtures("anonymous_buyer_writes")
class TestQuoteEndpointFlightDates:
    async def _post(self, client, mock_storage, **fields):
        body = {"product_id": "disp-1", "deal_type": "PD", "impressions": 100_000}
        body.update(fields)
        body.setdefault("idempotency_key", "idem-flight-1")
        with (
            patch(
                "ad_seller.interfaces.api.main._get_static_product_catalog",
                return_value=_catalog(),
            ),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            return await client.post("/api/v1/quotes", json=body)

    async def test_valid_window(self, client, mock_storage):
        resp = await self._post(
            client, mock_storage, flight_start=_real_days(7), flight_end=_real_days(36)
        )
        assert resp.status_code == 200
        terms = resp.json()["quote"]["terms"]
        assert (terms["flight_start"], terms["flight_end"]) == (_real_days(7), _real_days(36))

    async def test_no_dates_use_defaults(self, client, mock_storage):
        resp = await self._post(client, mock_storage)
        assert resp.status_code == 200
        terms = resp.json()["quote"]["terms"]
        assert terms["flight_start"] == _real_days(0)
        assert terms["flight_end"] == _real_days(DEFAULT_FLIGHT_DAYS)

    async def test_past_start_is_400(self, client, mock_storage):
        resp = await self._post(
            client, mock_storage, flight_start="2025-01-01", flight_end="2025-01-31"
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "flight_start_in_past"
        assert not any(k.startswith("quote:") for k in mock_storage._store)

    async def test_end_before_start_is_400(self, client, mock_storage):
        resp = await self._post(
            client, mock_storage, flight_start=_real_days(10), flight_end=_real_days(3)
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "flight_end_before_start"
        assert not any(k.startswith("quote:") for k in mock_storage._store)

    @pytest.mark.parametrize(
        "value", ["2027-02-30", "2027-13-01", "01/04/2027", "", "   ", 12, True, ["x"], {}]
    )
    async def test_malformed_dates_are_rejected_at_the_wire(self, client, mock_storage, value):
        resp = await self._post(client, mock_storage, flight_start=value)
        assert resp.status_code == 422

    async def test_replay_of_valid_quote_returns_the_same_quote(self, client, mock_storage):
        window = {"flight_start": _real_days(7), "flight_end": _real_days(36)}
        first = await self._post(client, mock_storage, **window)
        second = await self._post(client, mock_storage, **window)
        assert first.status_code == second.status_code == 200
        assert first.json()["quote"]["quote_id"] == second.json()["quote"]["quote_id"]
