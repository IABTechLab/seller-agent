"""Flight window rules on every path that creates or changes a deal's dates.

Template, curated and migrated deals, proposals and change requests share
``services.flight_dates`` with quotes.
"""

import sys
from datetime import date, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api import deps as api_deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.api_key import ApiKeyRole  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from ad_seller.services import deal_service  # noqa: E402
from ad_seller.services.flight_dates import (  # noqa: E402
    DEFAULT_FLIGHT_DAYS,
    FlightDateError,
    flight_change_errors,
    require_flight_dates,
    resolve_flight_dates,
)
from tests.unit.test_curated_deal import _catalog as _curated_catalog  # noqa: E402
from tests.unit.test_curated_deal import _curated_request  # noqa: E402
from tests.unit.test_curated_deal import _make_product as _curated_product  # noqa: E402
from tests.unit.test_proposal_error_taxonomy import (  # noqa: E402
    _entries,
    _proposal_data,
    _run_flow,
)
from tests.unit.test_proposal_error_taxonomy import (  # noqa: E402
    _make_product as _proposal_product,
)
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402

TODAY = date(2026, 12, 9)


def _days(n: int) -> str:
    return (datetime.utcnow().date() + timedelta(days=n)).isoformat()


def _diff(field, new_value):
    return SimpleNamespace(field=field, new_value=new_value)


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(side_effect=lambda did, d: store.__setitem__(f"deal:{did}", d))
    storage.get_order = AsyncMock(side_effect=lambda oid: store.get(f"order:{oid}"))
    storage.set_order = AsyncMock(side_effect=lambda oid, d: store.__setitem__(f"order:{oid}", d))
    storage.get_change_request = AsyncMock(
        side_effect=lambda cid: store.get(f"change_request:{cid}")
    )
    storage.set_change_request = AsyncMock(
        side_effect=lambda cid, d: store.__setitem__(f"change_request:{cid}", d)
    )
    storage._store = store
    return storage


@pytest.fixture
def client():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    app.dependency_overrides[api_deps._require_operator_api_key_record] = lambda: None
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


def _deal_keys(mock_storage):
    return sorted(k for k in mock_storage._store if k.startswith("deal:"))


# =============================================================================
# Running flights: allow_past_start, require_flight_dates, flight_change_errors
# =============================================================================


class TestRunningFlightRules:
    def test_inherited_past_start_is_allowed(self):
        assert resolve_flight_dates(
            "2026-11-01", "2026-12-31", today=TODAY, allow_past_start=True
        ) == ("2026-11-01", "2026-12-31")

    def test_inherited_window_that_already_ended_is_rejected(self):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates("2026-10-01", "2026-10-31", today=TODAY, allow_past_start=True)
        assert exc.value.code == "flight_end_in_past"

    def test_end_before_start_is_reported_before_end_in_past(self):
        with pytest.raises(FlightDateError) as exc:
            resolve_flight_dates("2026-10-31", "2026-10-01", today=TODAY, allow_past_start=True)
        assert exc.value.code == "flight_end_before_start"

    def test_require_flight_dates_raises_http_400(self):
        with pytest.raises(HTTPException) as exc:
            require_flight_dates("2020-01-01", "2020-01-31")
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "flight_start_in_past"

    def test_change_without_flight_diffs_has_no_errors(self):
        assert flight_change_errors([_diff("impressions", 5)], "2020-01-01", "2020-01-31") == []

    def test_moving_a_running_flight_end_later_is_valid(self):
        assert flight_change_errors([_diff("flight_end", _days(40))], _days(-20), _days(10)) == []

    def test_new_start_in_the_past_is_an_error(self):
        errors = flight_change_errors([_diff("flight_start", "2020-01-01")], _days(5), _days(30))
        assert len(errors) == 1 and "in the past" in errors[0]

    def test_new_end_before_current_start_is_an_error(self):
        errors = flight_change_errors([_diff("flight_end", _days(3))], _days(10), _days(30))
        assert len(errors) == 1 and "before flight_start" in errors[0]

    def test_shortening_a_running_flight_into_the_past_is_an_error(self):
        errors = flight_change_errors([_diff("flight_end", _days(-5))], _days(-20), _days(10))
        assert len(errors) == 1 and "in the past" in errors[0]

    def test_malformed_new_value_is_an_error(self):
        errors = flight_change_errors([_diff("flight_start", "next week")], _days(5), _days(30))
        assert len(errors) == 1 and "YYYY-MM-DD" in errors[0]

    def test_empty_new_value_is_ignored(self):
        assert flight_change_errors([_diff("flight_start", "")], _days(5), _days(30)) == []


# =============================================================================
# Template deals (REST)
# =============================================================================


class TestTemplateDealFlightDates:
    async def _post(self, client, mock_storage, **dates):
        body = {"deal_type": "PD", "product_id": "ctv-premium-sports", "impressions": 1_000_000}
        body.update(dates)
        app.dependency_overrides[_get_optional_api_key_record] = lambda: SimpleNamespace(
            identity=BuyerIdentity()
        )
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())),
        ):
            return await client.post("/api/v1/deals/from-template", json=body)

    async def test_valid_window_books(self, client, mock_storage):
        resp = await self._post(client, mock_storage, flight_start=_days(7), flight_end=_days(36))
        assert resp.status_code == 201, resp.text
        assert (resp.json()["flight_start"], resp.json()["flight_end"]) == (_days(7), _days(36))

    async def test_start_only_defaults_end_from_start(self, client, mock_storage):
        resp = await self._post(client, mock_storage, flight_start=_days(60))
        assert resp.status_code == 201, resp.text
        assert resp.json()["flight_end"] == _days(60 + DEFAULT_FLIGHT_DAYS)

    @pytest.mark.parametrize(
        ("dates", "code"),
        [
            ({"flight_start": "2020-01-01", "flight_end": "2020-01-31"}, "flight_start_in_past"),
            ({"flight_start": _days(10), "flight_end": _days(3)}, "flight_end_before_start"),
            ({"flight_start": "01/04/2027"}, "invalid_flight_dates"),
        ],
    )
    async def test_invalid_window_is_rejected_and_nothing_booked(
        self, client, mock_storage, dates, code
    ):
        resp = await self._post(client, mock_storage, **dates)
        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == code
        assert _deal_keys(mock_storage) == []


# =============================================================================
# Curated deals (service)
# =============================================================================


class TestCuratedDealFlightDates:
    async def _create(self, mock_storage, **dates):
        catalog = _curated_catalog(_curated_product())
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
        ):
            return await deal_service.create_curated_deal(
                _curated_request(product_id="ctv-premium-sports", **dates), catalog
            )

    async def test_valid_window_is_stored(self, mock_storage):
        result = await self._create(mock_storage, flight_start=_days(7), flight_end=_days(36))
        stored = mock_storage._store[f"deal:{result['deal_id']}"]
        assert (stored["flight_start"], stored["flight_end"]) == (_days(7), _days(36))

    @pytest.mark.parametrize(
        ("dates", "code"),
        [
            ({"flight_start": "2020-01-01", "flight_end": "2020-01-31"}, "flight_start_in_past"),
            ({"flight_start": _days(10), "flight_end": _days(3)}, "flight_end_before_start"),
        ],
    )
    async def test_invalid_window_is_rejected_and_nothing_stored(self, mock_storage, dates, code):
        with pytest.raises(HTTPException) as exc:
            await self._create(mock_storage, **dates)
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == code
        assert _deal_keys(mock_storage) == []


# =============================================================================
# Migrated deals (service)
# =============================================================================


def _migrate_request(**overrides):
    fields = dict(
        deal_type=None,
        product_id=None,
        max_cpm=None,
        impressions=None,
        flight_start=None,
        flight_end=None,
        buyer_seat_ids=None,
        reason="replace",
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestMigrateDealFlightDates:
    async def _migrate(self, mock_storage, old_dates, **overrides):
        mock_storage._store["deal:DEAL-OLD"] = {
            "deal_id": "DEAL-OLD",
            "deal_type": "PD",
            "status": "confirmed",
            "product_id": "ctv-premium-sports",
            "actual_price_cpm": 30.0,
            "impressions": 1_000_000,
            **old_dates,
        }
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
        ):
            return await deal_service.migrate_deal(
                "DEAL-OLD", _migrate_request(**overrides), _mock_catalog()
            )

    async def test_running_deal_keeps_its_past_start(self, mock_storage):
        result = await self._migrate(
            mock_storage, {"flight_start": _days(-20), "flight_end": _days(10)}
        )
        assert (result["new_deal"]["flight_start"], result["new_deal"]["flight_end"]) == (
            _days(-20),
            _days(10),
        )

    async def test_new_dates_replace_the_old_window(self, mock_storage):
        result = await self._migrate(
            mock_storage,
            {"flight_start": _days(-20), "flight_end": _days(10)},
            flight_start=_days(5),
            flight_end=_days(40),
        )
        assert (result["new_deal"]["flight_start"], result["new_deal"]["flight_end"]) == (
            _days(5),
            _days(40),
        )

    async def test_quote_booked_deal_keeps_its_window_from_terms(self, mock_storage):
        result = await self._migrate(
            mock_storage, {"terms": {"flight_start": _days(5), "flight_end": _days(35)}}
        )
        assert (result["new_deal"]["flight_start"], result["new_deal"]["flight_end"]) == (
            _days(5),
            _days(35),
        )

    async def test_old_deal_without_dates_gets_defaults(self, mock_storage):
        result = await self._migrate(mock_storage, {})
        assert result["new_deal"]["flight_start"] == _days(0)
        assert result["new_deal"]["flight_end"] == _days(DEFAULT_FLIGHT_DAYS)

    @pytest.mark.parametrize(
        ("old_dates", "overrides", "code"),
        [
            ({"flight_start": _days(-60), "flight_end": _days(-30)}, {}, "flight_end_in_past"),
            ({}, {"flight_start": "2020-01-01"}, "flight_start_in_past"),
            (
                {"flight_start": _days(-20), "flight_end": _days(10)},
                {"flight_end": _days(-25)},
                "flight_end_before_start",
            ),
        ],
    )
    async def test_invalid_window_leaves_the_old_deal_untouched(
        self, mock_storage, old_dates, overrides, code
    ):
        with pytest.raises(HTTPException) as exc:
            await self._migrate(mock_storage, old_dates, **overrides)
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == code
        assert _deal_keys(mock_storage) == ["deal:DEAL-OLD"]
        assert mock_storage._store["deal:DEAL-OLD"]["status"] == "confirmed"


# =============================================================================
# Proposals (flow)
# =============================================================================


class TestProposalFlightDates:
    async def test_valid_window_passes_receive_stage(self):
        result = await _run_flow(
            _proposal_data(start_date=_days(7), end_date=_days(36)),
            products={"ctv-premium-sports": _proposal_product()},
        )
        assert not _entries(result, stage="receive_proposal")

    @pytest.mark.parametrize(
        ("start", "end", "code"),
        [
            ("2020-01-01", "2020-01-31", "flight_start_in_past"),
            (_days(10), _days(3), "flight_end_before_start"),
            ("01/08/2027", _days(30), "invalid_flight_dates"),
        ],
    )
    async def test_invalid_window_fails_with_a_causeful_error(self, start, end, code):
        result = await _run_flow(
            _proposal_data(start_date=start, end_date=end),
            products={"ctv-premium-sports": _proposal_product()},
        )
        assert result["status"] == "failed"
        assert _entries(result, code=code, stage="receive_proposal"), result["errors"]

    @pytest.mark.parametrize("suffix", ["T00:00:00Z", "T00:00:00+05:30", "T00:00:00"])
    async def test_midnight_date_times_are_accepted(self, suffix):
        result = await _run_flow(
            _proposal_data(start_date=_days(7) + suffix, end_date=_days(36) + suffix),
            products={"ctv-premium-sports": _proposal_product()},
        )
        assert not _entries(result, stage="receive_proposal"), result["errors"]

    @pytest.mark.parametrize(
        ("start", "end", "code"),
        [
            ("2020-01-01T00:00:00Z", "2020-01-31T00:00:00Z", "flight_start_in_past"),
            (_days(10) + "T00:00:00Z", _days(3) + "T00:00:00Z", "flight_end_before_start"),
            (_days(7) + "T10:30:00Z", _days(36), "invalid_flight_dates"),
        ],
    )
    async def test_date_time_windows_get_the_same_errors_as_dates(self, start, end, code):
        result = await _run_flow(
            _proposal_data(start_date=start, end_date=end),
            products={"ctv-premium-sports": _proposal_product()},
        )
        assert result["status"] == "failed"
        assert _entries(result, code=code, stage="receive_proposal"), result["errors"]

    async def test_missing_dates_still_report_missing_fields(self):
        data = _proposal_data()
        del data["start_date"]
        result = await _run_flow(data, products={"ctv-premium-sports": _proposal_product()})
        assert _entries(result, code="missing_required_fields", stage="receive_proposal")
        assert not _entries(result, code="invalid_flight_dates")


# =============================================================================
# Change requests (REST)
# =============================================================================


class TestChangeRequestFlightDates:
    def _seed(self, mock_storage, deal_dates):
        mock_storage._store["order:ORD-1"] = {
            "order_id": "ORD-1",
            "status": "booked",
            "deal_id": "DEAL-1",
            "metadata": {},
            "audit_log": {"order_id": "ORD-1", "transitions": []},
        }
        mock_storage._store["deal:DEAL-1"] = {"deal_id": "DEAL-1", **deal_dates}

    async def _post(self, client, mock_storage, diffs):
        app.dependency_overrides[_get_optional_api_key_record] = lambda: SimpleNamespace(
            role=ApiKeyRole.OPERATOR
        )
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            return await client.post(
                "/api/v1/change-requests",
                json={
                    "idempotency_key": f"idem-{len(mock_storage._store)}",
                    "order_id": "ORD-1",
                    "change_type": "flight_dates",
                    "diffs": diffs,
                    "reason": "schedule change",
                },
            )

    async def test_extending_a_running_flight_is_accepted(self, client, mock_storage):
        self._seed(mock_storage, {"flight_start": _days(-20), "flight_end": _days(10)})
        resp = await self._post(
            client,
            mock_storage,
            [{"field": "flight_end", "old_value": _days(10), "new_value": _days(40)}],
        )
        assert resp.status_code == 200, resp.text

    async def test_quote_booked_deal_dates_are_read_from_terms(self, client, mock_storage):
        self._seed(mock_storage, {"terms": {"flight_start": _days(-20), "flight_end": _days(10)}})
        resp = await self._post(
            client,
            mock_storage,
            [{"field": "flight_end", "old_value": _days(10), "new_value": _days(-5)}],
        )
        assert resp.status_code == 422
        errors = resp.json()["detail"]["validation_errors"]
        assert any("flight_end" in e and "in the past" in e for e in errors), errors

    @pytest.mark.parametrize(
        ("field", "new_value", "error", "fragment"),
        [
            ("flight_start", "2020-01-01", "validation_failed", "in the past"),
            ("flight_end", "2020-01-31", "invalid_flight_window", "before flight_start"),
            ("flight_start", "next week", "invalid_value", "YYYY-MM-DD"),
        ],
    )
    async def test_invalid_new_dates_fail_validation(
        self, client, mock_storage, field, new_value, error, fragment
    ):
        self._seed(mock_storage, {"flight_start": _days(5), "flight_end": _days(35)})
        resp = await self._post(
            client, mock_storage, [{"field": field, "old_value": None, "new_value": new_value}]
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == error
        assert fragment in " ".join(detail.get("validation_errors") or [detail.get("message", "")])
