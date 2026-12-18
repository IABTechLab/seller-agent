"""Buyer and operator cancellation and makegood requests on booked deals."""

import sys
from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api import deps as api_deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.api_key import ApiKeyRole  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from tests.unit.test_curated_deal import _catalog, _make_product  # noqa: E402
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402


def _day(n: int) -> str:
    return (datetime.utcnow().date() + timedelta(days=n)).isoformat()


def _key(role=ApiKeyRole.BUYER, **identity):
    return SimpleNamespace(identity=BuyerIdentity(**identity), role=role)


OWNER = _key(agency_id="agency-1")
OTHER = _key(agency_id="agency-2")
OPERATOR = _key(role=ApiKeyRole.OPERATOR)


def _template_deal(deal_id="DEMO-TPL0001", **fields):
    deal = {
        "deal_id": deal_id,
        "deal_type": "PG",
        "status": "confirmed",
        "product_id": "ctv-premium-sports",
        "actual_price_cpm": 20.0,
        "currency": "USD",
        "impressions": 1_000_000,
        "flight_start": _day(-5),
        "flight_end": _day(25),
        "buyer_tier": "agency",
        "buyer_id": "agency:agency-1",
    }
    deal.update(fields)
    return deal


def _quote_deal(deal_id="DEMO-QTE0001", **fields):
    deal = {
        "deal_id": deal_id,
        "deal_type": "PD",
        "status": "proposed",
        "quote_id": "qt-1",
        "product": {"product_id": "p", "name": "P", "inventory_type": "display"},
        "pricing": {"final_cpm": 10.0, "currency": "USD"},
        "terms": {"impressions": 1_000_000, "flight_start": _day(1), "flight_end": _day(30)},
        "buyer_tier": "agency",
        "expires_at": (datetime.utcnow() + timedelta(days=30)).isoformat() + "Z",
    }
    deal.update(fields)
    return deal


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(side_effect=lambda did, d: store.__setitem__(f"deal:{did}", d))
    storage.get_quote = AsyncMock(side_effect=lambda qid: store.get(f"quote:{qid}"))
    storage.set_quote = AsyncMock(
        side_effect=lambda qid, d, ttl=86400: store.__setitem__(f"quote:{qid}", d)
    )
    storage.list_deals = AsyncMock(
        side_effect=lambda: [v for k, v in store.items() if k.startswith("deal:")]
    )
    storage._store = store
    return storage


@pytest.fixture
def events():
    captured = AsyncMock()
    with patch("ad_seller.events.helpers.emit_event", captured):
        yield captured


@pytest.fixture
def client(mock_storage, events):
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
        yield c
    app.dependency_overrides.clear()


def _as(record):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: record


def _seed(mock_storage, *deals):
    for deal in deals:
        mock_storage._store[f"deal:{deal['deal_id']}"] = deal


async def _cancel(client, deal_id, **body):
    body.setdefault("reason", "campaign paused")
    return await client.post(f"/api/v1/deals/{deal_id}/cancel", json=body)


async def _makegood(client, deal_id, **body):
    payload = {"shortfall_grps": 12.5, "original_daypart": "primetime", "target_demo": "A25-54"}
    payload.update(body)
    return await client.post(f"/api/v1/deals/{deal_id}/makegoods", json=payload)


# =============================================================================
# Cancellation
# =============================================================================


class TestCancel:
    async def test_owner_full_cancel(self, client, mock_storage, events):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "cancelled"
        assert body["cancellation"]["impressions_after"] == 0
        stored = mock_storage._store["deal:DEMO-TPL0001"]
        assert stored["status"] == "cancelled"
        assert stored["cancel_reason"] == "campaign paused"
        assert stored["cancellations"][0]["requested_by"] == "agency:agency-1"
        assert events.call_args.kwargs["event_type"].value == "deal.cancelled"

        fetched = await client.get("/api/v1/deals/DEMO-TPL0001")
        assert fetched.json()["deal"]["status"] == "cancelled"

    async def test_owner_partial_cancel_reduces_impressions(self, client, mock_storage):
        deal = _template_deal(
            openrtb_params={"id": "DEMO-TPL0001", "ext": {"impressions": 1_000_000}}
        )
        _seed(mock_storage, deal)
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.3)
        assert resp.status_code == 200, resp.text
        assert resp.json()["remaining_impressions"] == 700_000
        stored = mock_storage._store["deal:DEMO-TPL0001"]
        assert stored["status"] == "confirmed"
        assert stored["impressions"] == 700_000
        assert stored["openrtb_params"]["ext"]["impressions"] == 700_000

    async def test_partial_cancel_on_nested_terms(self, client, mock_storage):
        _seed(mock_storage, _quote_deal(buyer_id="agency:agency-1"))
        _as(OWNER)
        resp = await _cancel(client, "DEMO-QTE0001", cancel_pct=0.25)
        assert resp.status_code == 200, resp.text
        assert mock_storage._store["deal:DEMO-QTE0001"]["terms"]["impressions"] == 750_000

    async def test_future_full_cancel_shortens_the_flight(self, client, mock_storage):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, effective_date=_day(10))
        assert resp.status_code == 200, resp.text
        stored = mock_storage._store["deal:DEMO-TPL0001"]
        assert stored["status"] == "confirmed"
        assert stored["flight_end"] == _day(9)
        assert resp.json()["flight_end"] == _day(9)

    async def test_operator_cancels_a_deal_with_no_owner(self, client, mock_storage):
        _seed(mock_storage, _template_deal(buyer_id=None))
        _as(OPERATOR)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == 200, resp.text
        assert resp.json()["cancellation"]["requested_by"] == "operator"

    async def test_repeated_full_cancel_returns_the_existing_cancellation(
        self, client, mock_storage, events
    ):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        first = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        second = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert second.status_code == 200
        assert second.json() == first.json()
        assert len(mock_storage._store["deal:DEMO-TPL0001"]["cancellations"]) == 1
        assert events.await_count == 1

    async def test_full_cancel_of_bulk_cancelled_deal_is_idempotent(self, client, mock_storage):
        _seed(
            mock_storage,
            _template_deal(
                status="cancelled", cancel_reason="bulk", cancelled_at="2026-12-01T00:00:00Z"
            ),
        )
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == 200
        assert resp.json()["cancellation"]["reason"] == "bulk"

    async def test_idempotency_key_replays_a_partial_cancel(self, client, mock_storage):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        first = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.5, idempotency_key="k-1")
        second = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.5, idempotency_key="k-1")
        assert first.json() == second.json()
        assert mock_storage._store["deal:DEMO-TPL0001"]["impressions"] == 500_000

        conflict = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.2, idempotency_key="k-1")
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error"] == "idempotency_conflict"

    async def test_quote_history_does_not_prove_ownership(self, client, mock_storage):
        _seed(mock_storage, _quote_deal())
        mock_storage._store["quote_history:qt-1"] = {"buyer_id": "agency:agency-1"}
        _as(OWNER)
        assert (await _cancel(client, "DEMO-QTE0001", cancel_pct=1.0)).status_code == 403
        _as(OPERATOR)
        assert (await _cancel(client, "DEMO-QTE0001", cancel_pct=1.0)).status_code == 200

    @pytest.mark.parametrize(
        ("record", "status"),
        [(None, 401), (OTHER, 403)],
    )
    async def test_non_owner_cannot_cancel(self, client, mock_storage, record, status):
        _seed(mock_storage, _template_deal())
        _as(record)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == status
        assert mock_storage._store["deal:DEMO-TPL0001"]["status"] == "confirmed"

    @pytest.mark.parametrize(
        ("deal", "history"),
        [
            (_template_deal(buyer_id=None), None),
            (_quote_deal(), {"buyer_id": "public"}),
            (_quote_deal(), None),
        ],
    )
    async def test_buyer_cannot_cancel_a_deal_with_no_provable_owner(
        self, client, mock_storage, deal, history
    ):
        _seed(mock_storage, dict(deal))
        if history:
            mock_storage._store["quote_history:qt-1"] = history
        _as(OWNER)
        resp = await _cancel(client, deal["deal_id"], cancel_pct=1.0)
        assert resp.status_code == 403
        assert resp.json()["detail"]["error"] == "buyer_mismatch"

    async def test_unknown_deal(self, client, mock_storage):
        _as(OWNER)
        assert (await _cancel(client, "DEMO-NOPE", cancel_pct=1.0)).status_code == 404

    @pytest.mark.parametrize("status", ["deprecated", "expired", "completed", "failed"])
    async def test_closed_deal_cannot_be_cancelled(self, client, mock_storage, status):
        _seed(mock_storage, _template_deal(status=status))
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "deal_not_cancellable"

    async def test_partial_cancel_of_cancelled_deal_conflicts(self, client, mock_storage):
        _seed(mock_storage, _template_deal(status="cancelled"))
        _as(OWNER)
        assert (await _cancel(client, "DEMO-TPL0001", cancel_pct=0.5)).status_code == 409

    async def test_ended_flight_cannot_be_cancelled(self, client, mock_storage):
        _seed(mock_storage, _template_deal(flight_start=_day(-40), flight_end=_day(-10)))
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "flight_ended"

    @pytest.mark.parametrize(
        ("effective_date", "error"),
        [
            ("2020-01-01", "effective_date_in_past"),
            ("2099-12-31", "effective_date_after_flight"),
            ("31/12/2026", "invalid_effective_date"),
        ],
    )
    async def test_bad_effective_date(self, client, mock_storage, effective_date, error):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, effective_date=effective_date)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == error

    async def test_notice_period_is_enforced(self, client, mock_storage):
        _seed(mock_storage, _template_deal(cancellation_window_days=14))
        _as(OWNER)
        early = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, effective_date=_day(7))
        assert early.status_code == 422
        assert early.json()["detail"]["error"] == "cancellation_window"
        ok = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, effective_date=_day(14))
        assert ok.status_code == 200
        assert mock_storage._store["deal:DEMO-TPL0001"]["flight_end"] == _day(13)

    async def test_partial_cancel_needs_an_impression_count(self, client, mock_storage):
        _seed(mock_storage, _template_deal(impressions=None))
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.5)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "impressions_unknown"

    async def test_partial_cancel_that_removes_nothing_is_rejected(self, client, mock_storage):
        _seed(mock_storage, _template_deal(impressions=3))
        _as(OWNER)
        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=0.1)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_cancel_pct"

    @pytest.mark.parametrize(
        "body",
        [
            {"cancel_pct": 0},
            {"cancel_pct": -0.1},
            {"cancel_pct": 1.5},
            {"cancel_pct": "0.5"},
            {"cancel_pct": True},
            {"cancel_pct": None},
            {"cancel_pct": [0.5]},
            {"reason": "x"},
            {"cancel_pct": 1.0, "reason": ""},
            {"cancel_pct": 1.0, "reason": "   "},
            {"cancel_pct": 1.0, "reason": None},
            {"cancel_pct": 1.0, "reason": "x", "idempotency_key": ""},
        ],
    )
    async def test_invalid_body_is_rejected_and_deal_unchanged(self, client, mock_storage, body):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await client.post("/api/v1/deals/DEMO-TPL0001/cancel", json=body)
        assert resp.status_code == 422
        assert mock_storage._store["deal:DEMO-TPL0001"]["status"] == "confirmed"
        assert "cancellations" not in mock_storage._store["deal:DEMO-TPL0001"]


# =============================================================================
# Makegoods
# =============================================================================


class TestMakegood:
    async def test_owner_request_is_recorded_for_review(self, client, mock_storage, events):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await _makegood(client, "DEMO-TPL0001", preferred_dayparts=["prime_access"])
        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["status"] == "pending_review"
        assert body["makegood_id"].startswith("mg-")
        assert body["requested_by"] == "agency:agency-1"
        stored = mock_storage._store["deal:DEMO-TPL0001"]
        assert stored["makegood_requests"] == [body]
        assert stored["status"] == "confirmed"
        assert events.call_args.kwargs["event_type"].value == "deal.makegood_requested"

        listed = await client.get("/api/v1/deals/DEMO-TPL0001/makegoods")
        assert listed.status_code == 200
        assert listed.json()["makegood_requests"] == [body]

    async def test_completed_deal_can_request_a_makegood(self, client, mock_storage):
        _seed(mock_storage, _template_deal(status="completed"))
        _as(OWNER)
        assert (await _makegood(client, "DEMO-TPL0001")).status_code == 202

    async def test_idempotency_key_replays(self, client, mock_storage):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        first = await _makegood(client, "DEMO-TPL0001", idempotency_key="mg-k")
        second = await _makegood(client, "DEMO-TPL0001", idempotency_key="mg-k")
        assert first.json() == second.json()
        assert len(mock_storage._store["deal:DEMO-TPL0001"]["makegood_requests"]) == 1

    @pytest.mark.parametrize("status", ["cancelled", "deprecated", "expired", "failed"])
    async def test_ineligible_deal(self, client, mock_storage, status):
        _seed(mock_storage, _template_deal(status=status))
        _as(OWNER)
        resp = await _makegood(client, "DEMO-TPL0001")
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "deal_not_eligible"

    @pytest.mark.parametrize(("record", "status"), [(None, 401), (OTHER, 403)])
    async def test_non_owner_cannot_request_or_list(self, client, mock_storage, record, status):
        _seed(mock_storage, _template_deal())
        _as(record)
        assert (await _makegood(client, "DEMO-TPL0001")).status_code == status
        assert (await client.get("/api/v1/deals/DEMO-TPL0001/makegoods")).status_code == status
        assert "makegood_requests" not in mock_storage._store["deal:DEMO-TPL0001"]

    @pytest.mark.parametrize(
        "body",
        [
            {"shortfall_grps": 0},
            {"shortfall_grps": -1},
            {"shortfall_grps": "5"},
            {"shortfall_grps": True},
            {"original_daypart": "lunch"},
            {"target_demo": "adults"},
            {"target_demo": 2554},
            {"preferred_dayparts": "primetime"},
            {"preferred_dayparts": ["lunch"]},
            {"original_daypart": None},
        ],
    )
    async def test_invalid_body_is_rejected(self, client, mock_storage, body):
        _seed(mock_storage, _template_deal())
        _as(OWNER)
        resp = await _makegood(client, "DEMO-TPL0001", **body)
        assert resp.status_code == 422
        assert "makegood_requests" not in mock_storage._store["deal:DEMO-TPL0001"]


# =============================================================================
# Booking records the owner
# =============================================================================


class TestBookingRecordsOwner:
    async def test_template_booking_records_the_buyer(self, client, mock_storage):
        _as(OWNER)
        with patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())):
            resp = await client.post(
                "/api/v1/deals/from-template",
                json={
                    "deal_type": "PD",
                    "product_id": "ctv-premium-sports",
                    "impressions": 100_000,
                },
            )
        assert resp.status_code == 201, resp.text
        assert (
            mock_storage._store[f"deal:{resp.json()['deal_id']}"]["buyer_id"] == "agency:agency-1"
        )

    async def test_quote_booking_records_the_buyer(self, client, mock_storage):
        from tests.unit.test_deal_booking_endpoints import (
            _advertiser_key_record,
            _make_available_quote,
        )

        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _as(_advertiser_key_record())
        resp = await client.post(
            "/api/v1/deals", json={"idempotency_key": "idem-own", "quote_id": quote["quote_id"]}
        )
        assert resp.status_code == 200, resp.text
        deal_id = resp.json()["deal"]["deal_id"]
        assert (
            mock_storage._store[f"deal:{deal_id}"]["buyer_id"]
            == "agency:agency-test-1|advertiser:adv-test-1|seat:seat-test-1"
        )

    async def test_owner_who_booked_can_cancel_end_to_end(self, client, mock_storage):
        _as(OWNER)
        with patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())):
            booked = await client.post(
                "/api/v1/deals/from-template",
                json={
                    "deal_type": "PD",
                    "product_id": "ctv-premium-sports",
                    "impressions": 100_000,
                },
            )
        deal_id = booked.json()["deal_id"]
        _as(OTHER)
        assert (await _cancel(client, deal_id, cancel_pct=1.0)).status_code == 403
        _as(OWNER)
        assert (await _cancel(client, deal_id, cancel_pct=1.0)).status_code == 200


# =============================================================================
# Review follow-ups: owner identity, cancelled volume, auth before lookup
# =============================================================================

AGENCY_X = _key(agency_id="ag-2", advertiser_id="adv-shared")
AGENCY_Y = _key(agency_id="ag-3", advertiser_id="adv-shared")
AGENCY_X_ROTATED = _key(agency_id="ag-2", advertiser_id="adv-shared")


class TestOwnerIdentity:
    @pytest.mark.parametrize(
        ("identity", "owner"),
        [
            ({"agency_id": "ag-2", "advertiser_id": "adv-1"}, "agency:ag-2|advertiser:adv-1"),
            (
                {"seat_id": "s-1", "advertiser_id": "adv-1", "agency_id": "ag-2"},
                "agency:ag-2|advertiser:adv-1|seat:s-1",
            ),
            ({"advertiser_id": "adv-1"}, "advertiser:adv-1"),
            ({"seat_id": "s-1"}, "seat:s-1"),
            ({"agency_id": "ag-2", "agency_name": "Agency Two"}, "agency:ag-2"),
            ({}, None),
        ],
    )
    def test_owner_is_every_identity_field_in_a_fixed_order(self, identity, owner):
        from ad_seller.services.deal_lifecycle_service import owner_identity

        assert owner_identity(BuyerIdentity(**identity)) == owner

    def test_agencies_sharing_an_advertiser_are_different_owners(self):
        from ad_seller.services.deal_lifecycle_service import owner_key

        assert owner_key(AGENCY_X) != owner_key(AGENCY_Y)
        assert owner_key(AGENCY_X) == owner_key(AGENCY_X_ROTATED)


class TestSharedAdvertiser:
    async def _book_template(self, client, record):
        _as(record)
        with patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())):
            booked = await client.post(
                "/api/v1/deals/from-template",
                json={
                    "deal_type": "PD",
                    "product_id": "ctv-premium-sports",
                    "impressions": 100_000,
                },
            )
        assert booked.status_code == 201, booked.text
        return booked.json()["deal_id"]

    async def test_other_agency_cannot_cancel_makegood_or_list(self, client, mock_storage):
        deal_id = await self._book_template(client, AGENCY_X)
        _as(AGENCY_Y)

        cancel = await _cancel(client, deal_id, cancel_pct=0.3)
        makegood = await _makegood(client, deal_id)
        listed = await client.get(f"/api/v1/deals/{deal_id}/makegoods")

        assert [cancel.status_code, makegood.status_code, listed.status_code] == [403, 403, 403]
        assert {r.json()["detail"]["error"] for r in (cancel, makegood, listed)} == {
            "buyer_mismatch"
        }
        stored = mock_storage._store[f"deal:{deal_id}"]
        assert stored["impressions"] == 100_000
        assert not stored.get("makegood_requests")

    async def test_other_agency_cannot_cancel_a_quote_booked_deal(self, client, mock_storage):
        from tests.unit.test_deal_booking_endpoints import _make_available_quote

        quote = _make_available_quote(buyer_tier="agency")
        quote["terms"].update(flight_start=_day(5), flight_end=_day(35))
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _as(AGENCY_X)
        resp = await client.post(
            "/api/v1/deals", json={"idempotency_key": "idem-shared", "quote_id": quote["quote_id"]}
        )
        assert resp.status_code == 200, resp.text
        deal_id = resp.json()["deal"]["deal_id"]

        _as(AGENCY_Y)
        assert (await _cancel(client, deal_id, cancel_pct=1.0)).status_code == 403
        _as(AGENCY_X_ROTATED)
        assert (await _cancel(client, deal_id, cancel_pct=1.0)).status_code == 200

    async def test_same_identity_on_a_new_key_is_the_owner(self, client, mock_storage):
        deal_id = await self._book_template(client, AGENCY_X)
        _as(AGENCY_X_ROTATED)

        assert (await _cancel(client, deal_id, cancel_pct=0.5)).status_code == 200


class TestCancelledVolume:
    async def test_full_cancel_today_reports_nothing_remaining(self, client, mock_storage):
        _seed(mock_storage, _template_deal())
        _as(OWNER)

        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, idempotency_key="full-1")
        replay = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, idempotency_key="full-1")
        repeat = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0)

        assert resp.json()["status"] == "cancelled"
        assert [r.json()["remaining_impressions"] for r in (resp, replay, repeat)] == [0, 0, 0]
        stored = mock_storage._store["deal:DEMO-TPL0001"]
        booked = _template_deal()["impressions"]
        assert stored["impressions"] == booked
        assert stored["cancellations"][-1]["impressions_after"] == 0
        assert stored["cancellations"][-1]["impressions_before"] == booked

    async def test_future_full_cancel_keeps_the_volume(self, client, mock_storage):
        _seed(mock_storage, _template_deal())
        _as(OWNER)

        resp = await _cancel(client, "DEMO-TPL0001", cancel_pct=1.0, effective_date=_day(5))

        assert resp.json()["status"] != "cancelled"
        assert resp.json()["remaining_impressions"] == _template_deal()["impressions"]


class TestAuthBeforeLookup:
    @pytest.mark.parametrize("deal_id", ["DEMO-NOPE", "DEMO-TPL0001"])
    async def test_no_key_is_401_whether_or_not_the_deal_exists(
        self, client, mock_storage, deal_id
    ):
        _seed(mock_storage, _template_deal())
        _as(None)

        statuses = [
            (await _cancel(client, deal_id, cancel_pct=1.0)).status_code,
            (await _makegood(client, deal_id)).status_code,
            (await client.get(f"/api/v1/deals/{deal_id}/makegoods")).status_code,
        ]

        assert statuses == [401, 401, 401]

    async def test_with_a_key_unknown_deal_is_404(self, client, mock_storage):
        _as(OWNER)

        statuses = [
            (await _cancel(client, "DEMO-NOPE", cancel_pct=1.0)).status_code,
            (await _makegood(client, "DEMO-NOPE")).status_code,
            (await client.get("/api/v1/deals/DEMO-NOPE/makegoods")).status_code,
        ]

        assert statuses == [404, 404, 404]


_MIGRATION_CATALOG = _catalog(
    _make_product(product_id="ctv-premium-sports", floor_cpm=5.0),
    _make_product(product_id="p", floor_cpm=5.0),
)


class TestMigratedDealKeepsOwner:
    """A deal replaced by migration still belongs to the buyer that booked the original."""

    OWNER_ID = "agency:ag-2|advertiser:adv-shared"

    async def _migrate(self, mock_storage, deal_id, **overrides):
        fields = dict(
            deal_type=None,
            product_id=None,
            max_cpm=None,
            impressions=None,
            flight_start=None,
            flight_end=None,
            buyer_seat_ids=None,
            reason="better path",
        )
        fields.update(overrides)
        request = SimpleNamespace(**fields)
        from ad_seller.services import deal_service

        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(deal_service, "_seller_cpm", AsyncMock(return_value=12.0)),
        ):
            result = await deal_service.migrate_deal(deal_id, request, _MIGRATION_CATALOG)
        return result["new_deal_id"]

    @pytest.mark.parametrize(
        "deal",
        [
            _quote_deal(buyer_id=OWNER_ID),
            _template_deal(buyer_id=OWNER_ID),
        ],
        ids=["quote-booked", "template"],
    )
    async def test_owner_can_cancel_and_makegood_the_replacement(self, client, mock_storage, deal):
        _seed(mock_storage, dict(deal))
        booked = deal.get("impressions") or deal["terms"]["impressions"]
        new_id = await self._migrate(mock_storage, deal["deal_id"])

        replacement = mock_storage._store[f"deal:{new_id}"]
        assert (replacement["buyer_id"], replacement["impressions"]) == (self.OWNER_ID, booked)

        _as(AGENCY_Y)
        assert (await _cancel(client, new_id, cancel_pct=0.3)).status_code == 403

        _as(AGENCY_X_ROTATED)
        makegood = await _makegood(client, new_id)
        cancel = await _cancel(client, new_id, cancel_pct=0.3)
        assert makegood.status_code == 202, makegood.text
        assert cancel.status_code == 200, cancel.text
        assert cancel.json()["remaining_impressions"] == round(booked * 0.7)

    async def test_operator_can_cancel_part_of_a_migrated_quote_deal(self, client, mock_storage):
        _seed(mock_storage, _quote_deal(buyer_id=self.OWNER_ID))
        new_id = await self._migrate(mock_storage, "DEMO-QTE0001")
        _as(OPERATOR)

        resp = await _cancel(client, new_id, cancel_pct=0.5)

        assert resp.status_code == 200, resp.text
        assert resp.json()["remaining_impressions"] == 500_000

    async def test_requested_impressions_still_win(self, client, mock_storage):
        _seed(mock_storage, _quote_deal(buyer_id=self.OWNER_ID))

        new_id = await self._migrate(mock_storage, "DEMO-QTE0001", impressions=250_000)

        assert mock_storage._store[f"deal:{new_id}"]["impressions"] == 250_000

    async def test_ownerless_deal_stays_ownerless(self, client, mock_storage):
        _seed(mock_storage, _template_deal(buyer_id=None))

        new_id = await self._migrate(mock_storage, "DEMO-TPL0001")

        assert mock_storage._store[f"deal:{new_id}"]["buyer_id"] is None
        _as(AGENCY_X)
        assert (await _cancel(client, new_id, cancel_pct=1.0)).status_code == 403

    async def test_owner_survives_two_migrations(self, client, mock_storage):
        _seed(mock_storage, _quote_deal(buyer_id=self.OWNER_ID))
        first = await self._migrate(mock_storage, "DEMO-QTE0001")
        second = await self._migrate(mock_storage, first, reason="second hop")

        replacement = mock_storage._store[f"deal:{second}"]
        assert (replacement["buyer_id"], replacement["impressions"]) == (self.OWNER_ID, 1_000_000)
        _as(AGENCY_X_ROTATED)
        assert (await _cancel(client, second, cancel_pct=0.5)).status_code == 200
        _as(AGENCY_Y)
        assert (await _cancel(client, second, cancel_pct=0.5)).status_code == 403

    async def test_mcp_migration_keeps_the_owner(self, client, mock_storage):
        import json

        from ad_seller.interfaces.mcp_server import migrate_deal as mcp_migrate_deal

        _seed(mock_storage, _quote_deal(buyer_id=self.OWNER_ID))
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch(
                "ad_seller.interfaces.mcp_server._static_catalog",
                AsyncMock(return_value=_MIGRATION_CATALOG),
            ),
        ):
            result = json.loads(await mcp_migrate_deal("DEMO-QTE0001", reason="via mcp"))

        new_id = result["new_deal_id"]
        replacement = mock_storage._store[f"deal:{new_id}"]
        assert (replacement["buyer_id"], replacement["impressions"]) == (self.OWNER_ID, 1_000_000)
        _as(AGENCY_X_ROTATED)
        assert (await _cancel(client, new_id, cancel_pct=0.3)).status_code == 200


class TestBulkCancelIsOperatorOnly:
    """POST /api/v1/deals/bulk can't cancel around the owner check on /cancel."""

    OWNER_ID = "agency:ag-2|advertiser:adv-shared"

    async def _bulk(self, client, *operations, role=None, mock_storage=None):
        from tests.unit.test_operator_auth import _auth, _seed_key

        headers = {}
        if role is not None:
            headers = _auth(_seed_key(mock_storage._store, role=role, key_id=f"k-{role.value}"))
        return await client.post(
            "/api/v1/deals/bulk", json={"operations": list(operations)}, headers=headers
        )

    @pytest.mark.parametrize(
        ("role", "status"),
        [(None, 401), (ApiKeyRole.BUYER, 403)],
        ids=["anonymous", "buyer-key"],
    )
    async def test_non_operator_bulk_cancel_leaves_the_deal(
        self, client, mock_storage, role, status
    ):
        _seed(mock_storage, _template_deal(buyer_id=self.OWNER_ID))

        resp = await self._bulk(
            client,
            {"action": "cancel", "deal_id": "DEMO-TPL0001"},
            role=role,
            mock_storage=mock_storage,
        )

        assert resp.status_code == status, resp.text
        assert mock_storage._store["deal:DEMO-TPL0001"]["status"] == "confirmed"

    async def test_operator_bulk_cancel_cancels(self, client, mock_storage):
        _seed(mock_storage, _template_deal(buyer_id=self.OWNER_ID))

        resp = await self._bulk(
            client,
            {"action": "cancel", "deal_id": "DEMO-TPL0001"},
            role=ApiKeyRole.OPERATOR,
            mock_storage=mock_storage,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["results"][0]["success"] is True
        assert mock_storage._store["deal:DEMO-TPL0001"]["status"] == "cancelled"

    async def test_unknown_deal_is_refused_before_lookup(self, client, mock_storage):
        resp = await self._bulk(client, {"action": "cancel", "deal_id": "DEMO-NOPE"})

        assert resp.status_code == 401
        assert "not found" not in resp.text

    async def test_operator_batch_runs_every_operation(self, client, mock_storage):
        _seed(mock_storage, _template_deal(buyer_id=self.OWNER_ID))

        resp = await self._bulk(
            client,
            {"action": "update", "deal_id": "DEMO-TPL0001", "notes": "renewed"},
            {"action": "cancel", "deal_id": "DEMO-TPL0001"},
            role=ApiKeyRole.OPERATOR,
            mock_storage=mock_storage,
        )

        assert [r["success"] for r in resp.json()["results"]] == [True, True]
        deal = mock_storage._store["deal:DEMO-TPL0001"]
        assert (deal["notes"], deal["status"]) == ("renewed", "cancelled")

    async def test_service_refuses_cancel_unless_allowed(self, mock_storage):
        from ad_seller.services import deal_service

        _seed(mock_storage, _template_deal(buyer_id=self.OWNER_ID))
        op = SimpleNamespace(action="cancel", deal_id="DEMO-TPL0001", quote_id=None, notes=None)
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            (result,) = await deal_service.bulk_deal_operations([op])

        assert result["success"] is False
        assert mock_storage._store["deal:DEMO-TPL0001"]["status"] == "confirmed"

    @pytest.mark.parametrize(
        ("headers", "cancelled"),
        [({}, False), ("buyer", False), ("operator", True), (None, True)],
        ids=["http-no-key", "http-buyer-key", "http-operator-key", "local-stdio"],
    )
    async def test_mcp_bulk_cancel(self, mock_storage, headers, cancelled):
        import json

        from ad_seller.interfaces import mcp_server
        from tests.unit.test_operator_auth import _auth, _fake_mcp_context, _seed_key

        _seed(mock_storage, _template_deal(buyer_id=self.OWNER_ID))
        if headers == "buyer":
            headers = _auth(_seed_key(mock_storage._store, role=ApiKeyRole.BUYER, key_id="k-b"))
        elif headers == "operator":
            headers = _auth(_seed_key(mock_storage._store, role=ApiKeyRole.OPERATOR, key_id="k-o"))
        if headers is not None:
            headers = {k.lower(): v for k, v in headers.items()}
        ctx = _fake_mcp_context(headers=headers)
        with (
            patch.object(mcp_server.mcp, "get_context", return_value=ctx),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            out = json.loads(
                await mcp_server.bulk_deal_operations(
                    json.dumps([{"action": "cancel", "deal_id": "DEMO-TPL0001"}])
                )
            )

        status = mock_storage._store["deal:DEMO-TPL0001"]["status"]
        assert (status == "cancelled") is cancelled, out
