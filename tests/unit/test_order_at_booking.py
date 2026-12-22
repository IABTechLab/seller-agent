"""Every booked deal is traded under one order that carries the deal's terms.

Booking a deal (quote, template, curated, bulk or migration) opens an
``approved`` order linked both ways. The order's terms are read from the
deal, so they follow any later change to it. A deal that stops trading
(bulk cancel, deprecation, migration) cancels its order where the state
machine allows. A change request can name the deal instead of the order.
"""

import sys
from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_broken_flows = ["ad_seller.flows.execution_activation_flow"]
for _mod_name in _broken_flows:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        _cls_name = _mod_name.rsplit(".", 1)[-1].replace("_", " ").title().replace(" ", "")
        setattr(_stub, _cls_name, type(_cls_name, (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.events.bus import InMemoryEventBus  # noqa: E402
from ad_seller.interfaces.api import deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.api_key import ApiKeyRole  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from ad_seller.services import order_service  # noqa: E402
from ad_seller.services.order_service import order_terms  # noqa: E402
from ad_seller.storage.sqlite_backend import SQLiteBackend  # noqa: E402
from tests.unit.test_deal_booking_endpoints import (  # noqa: E402
    _authenticate,
    _make_available_quote,
)
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402


@pytest.fixture
async def storage(tmp_path):
    backend = SQLiteBackend(f"sqlite:///{tmp_path}/orders.db")
    await backend.connect()
    return backend


@pytest.fixture
def client(storage):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    app.dependency_overrides[deps._require_operator_api_key_record] = lambda: SimpleNamespace(
        role=ApiKeyRole.OPERATOR, identity=BuyerIdentity()
    )
    with (
        patch("ad_seller.storage.factory.get_storage", return_value=storage),
        patch(
            "ad_seller.interfaces.api.main._get_static_product_catalog",
            return_value=_mock_catalog(),
        ),
        patch("ad_seller.events.bus.get_event_bus", AsyncMock(return_value=InMemoryEventBus())),
    ):
        yield httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


def _as_operator():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: MagicMock(
        role=ApiKeyRole.OPERATOR
    )


def _as_buyer():
    _authenticate()


async def _book_quote(client, storage, quote_id="qt-order-1", key="idem-1", **overrides):
    quote = _make_available_quote(quote_id=quote_id, **overrides)
    await storage.set_quote(quote_id, quote)
    _authenticate()
    resp = await client.post("/api/v1/deals", json={"idempotency_key": key, "quote_id": quote_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["deal"]["deal_id"]


async def _orders(storage):
    return await storage.list_orders()


class TestOrderTerms:
    def test_quote_booked_deal(self):
        deal = {
            "deal_id": "D1",
            "deal_type": "PG",
            "status": "proposed",
            "product": {"product_id": "ctv-premium-sports"},
            "pricing": {"final_cpm": 28.26, "currency": "EUR"},
            "terms": {
                "impressions": 5_000_000,
                "flight_start": "2099-04-01",
                "flight_end": "2099-04-30",
            },
        }
        terms = order_terms(deal, "ORD-1")
        assert terms == {
            "deal_status": "proposed",
            "currency": "EUR",
            "budget": 141_300.0,
            "start_date": "2099-04-01",
            "end_date": "2099-04-30",
            "lines": [
                {
                    "line_id": "ORD-1-L1",
                    "product_id": "ctv-premium-sports",
                    "deal_type": "PG",
                    "pricing_model": "cpm",
                    "rate": 28.26,
                    "quantity": 5_000_000,
                    "cost": 141_300.0,
                    "start_date": "2099-04-01",
                    "end_date": "2099-04-30",
                }
            ],
        }

    def test_flat_deal(self):
        deal = {
            "deal_id": "D2",
            "deal_type": "PD",
            "status": "confirmed",
            "product_id": "inv-article-display",
            "actual_price_cpm": 12.5,
            "currency": "GBP",
            "impressions": 400_000,
            "flight_start": "2099-01-01",
            "flight_end": "2099-01-31",
        }
        terms = order_terms(deal, "ORD-2")
        assert (terms["currency"], terms["budget"]) == ("GBP", 5000.0)
        line = terms["lines"][0]
        assert (line["product_id"], line["rate"], line["quantity"]) == (
            "inv-article-display",
            12.5,
            400_000,
        )
        assert (terms["start_date"], terms["end_date"]) == ("2099-01-01", "2099-01-31")

    def test_flat_price_wins_over_nested_pricing(self):
        deal = {"actual_price_cpm": 9.0, "pricing": {"final_cpm": 30.0}, "impressions": 1000}
        assert order_terms(deal, "O")["lines"][0]["rate"] == 9.0

    def test_curated_deal_uses_total_cpm(self):
        deal = {"total_cpm": 14.0, "base_cpm": 10.0, "impressions": 2000, "currency": "USD"}
        terms = order_terms(deal, "O")
        assert terms["lines"][0]["rate"] == 14.0
        assert terms["budget"] == 28.0

    def test_no_impression_goal_has_no_budget(self):
        terms = order_terms({"actual_price_cpm": 9.0, "deal_type": "PA"}, "O")
        assert terms["budget"] is None
        assert terms["lines"][0]["cost"] is None

    def test_currency_falls_back_to_seller_default(self):
        settings = MagicMock(default_currency="EUR")
        with patch("ad_seller.config.get_settings", return_value=settings):
            assert order_terms({"actual_price_cpm": 1.0}, "O")["currency"] == "EUR"

    def test_no_deal_has_no_terms(self):
        assert order_terms(None, "O") is None


class TestBookingOpensOrder:
    async def test_quote_booking_opens_approved_order(self, client, storage):
        deal_id = await _book_quote(client, storage)

        deal = await storage.get_deal(deal_id)
        order = await storage.get_order(deal["order_id"])
        assert order["deal_id"] == deal_id
        assert order["quote_id"] == "qt-order-1"
        assert order["status"] == "approved"
        moves = [(t["from_status"], t["to_status"]) for t in order["audit_log"]["transitions"]]
        assert moves == [("draft", "submitted"), ("submitted", "approved")]
        assert "qt-order-1" in order["audit_log"]["transitions"][0]["reason"]

    async def test_buyer_finds_order_by_deal_with_terms(self, client, storage):
        deal_id = await _book_quote(client, storage)

        _as_operator()
        resp = await client.get("/api/v1/orders", params={"deal_id": deal_id})

        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        terms = body["orders"][0]["terms"]
        assert terms["budget"] == 141_300.0
        assert terms["lines"][0]["product_id"] == "ctv-premium-sports"
        assert terms["lines"][0]["quantity"] == 5_000_000
        assert (terms["start_date"], terms["end_date"]) == ("2026-04-01", "2026-04-30")

    async def test_get_order_carries_terms(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        _as_operator()
        resp = await client.get(f"/api/v1/orders/{order_id}")

        assert resp.status_code == 200
        assert resp.json()["terms"]["lines"][0]["rate"] == 28.26

    async def test_unknown_deal_lists_no_orders(self, client, storage):
        await _book_quote(client, storage)
        resp = await client.get("/api/v1/orders", params={"deal_id": "DEMO-NOPE"})
        assert resp.json() == {"orders": [], "count": 0}

    async def test_order_follows_deal_changes(self, client, storage):
        deal_id = await _book_quote(client, storage)
        deal = await storage.get_deal(deal_id)
        deal["terms"]["impressions"] = 2_000_000
        deal["terms"]["flight_end"] = "2026-05-15"
        await storage.set_deal(deal_id, deal)

        terms = (await order_service.get_order(deal["order_id"], include_terms=True))["terms"]

        assert terms["lines"][0]["quantity"] == 2_000_000
        assert terms["end_date"] == "2026-05-15"
        assert terms["budget"] == 56_520.0

    async def test_idempotent_retry_keeps_one_order(self, client, storage):
        quote = _make_available_quote(quote_id="qt-retry")
        await storage.set_quote("qt-retry", quote)
        _authenticate()
        body = {"idempotency_key": "same-key", "quote_id": "qt-retry"}
        first = await client.post("/api/v1/deals", json=body)
        second = await client.post("/api/v1/deals", json=body)

        assert first.json()["deal"]["deal_id"] == second.json()["deal"]["deal_id"]
        assert len(await _orders(storage)) == 1

    async def test_rejected_bookings_open_no_order(self, client, storage):
        await storage.set_quote(
            "qt-booked", _make_available_quote(quote_id="qt-booked", status="booked")
        )
        expired_at = (datetime.utcnow() - timedelta(hours=1)).isoformat() + "Z"
        await storage.set_quote(
            "qt-expired", _make_available_quote(quote_id="qt-expired", expires_at=expired_at)
        )
        _authenticate()

        booked = await client.post(
            "/api/v1/deals", json={"idempotency_key": "a", "quote_id": "qt-booked"}
        )
        expired = await client.post(
            "/api/v1/deals", json={"idempotency_key": "b", "quote_id": "qt-expired"}
        )
        missing = await client.post(
            "/api/v1/deals", json={"idempotency_key": "c", "quote_id": "qt-none"}
        )

        assert (booked.status_code, expired.status_code, missing.status_code) == (409, 410, 404)
        assert await _orders(storage) == []

    async def test_failed_order_write_stores_no_deal(self, client, storage):
        await storage.set_quote("qt-fail", _make_available_quote(quote_id="qt-fail"))
        _authenticate()

        with patch.object(storage, "set_order", AsyncMock(side_effect=RuntimeError("disk full"))):
            with pytest.raises(RuntimeError):
                await client.post(
                    "/api/v1/deals", json={"idempotency_key": "f", "quote_id": "qt-fail"}
                )

        assert await storage.list_deals() == []
        assert (await storage.get_quote("qt-fail"))["status"] == "available"

    async def test_template_booking_opens_order(self, client, storage):
        _authenticate()
        resp = await client.post(
            "/api/v1/deals/from-template",
            json={"deal_type": "PD", "product_id": "ctv-premium-sports", "impressions": 1_000_000},
        )

        assert resp.status_code == 201, resp.text
        body = resp.json()
        deal = await storage.get_deal(body["deal_id"])
        assert body["order_id"] == deal["order_id"]
        order = await order_service.get_order(body["order_id"], include_terms=True)
        assert order["status"] == "approved"
        assert order["terms"]["lines"][0]["rate"] == body["actual_price_cpm"]
        assert order["terms"]["lines"][0]["quantity"] == 1_000_000

    async def test_curated_deal_opens_order(self, client, storage):
        resp = await client.post(
            "/api/v1/deals/curated",
            json={
                "curator_id": "agent-range",
                "product_id": "ctv-premium-sports",
                "impressions": 100_000,
            },
        )

        assert resp.status_code == 201, resp.text
        body = resp.json()
        order = await order_service.get_order(body["order_id"], include_terms=True)
        assert order["deal_id"] == body["deal_id"]
        assert order["status"] == "approved"
        assert order["terms"]["lines"][0]["rate"] == body["pricing"]["total_cpm"]

    async def test_bulk_create_opens_order_per_booked_deal(self, client, storage):
        await storage.set_quote("qt-bulk", _make_available_quote(quote_id="qt-bulk"))

        resp = await client.post(
            "/api/v1/deals/bulk",
            json={
                "operations": [
                    {"action": "create", "quote_id": "qt-bulk"},
                    {"action": "create", "quote_id": "qt-missing"},
                ]
            },
        )

        results = resp.json()["results"]
        assert [r["success"] for r in results] == [True, False]
        orders = await _orders(storage)
        assert [o["deal_id"] for o in orders] == [results[0]["deal_id"]]
        assert (await storage.get_deal(results[0]["deal_id"]))["order_id"] == orders[0]["order_id"]


class TestDealStopsTrading:
    async def test_bulk_cancel_cancels_order(self, client, storage):
        deal_id = await _book_quote(client, storage)
        _as_operator()

        await client.post(
            "/api/v1/deals/bulk",
            json={
                "operations": [{"action": "cancel", "deal_id": deal_id, "notes": "budget pulled"}]
            },
        )

        order = (await order_service.list_orders(deal_id=deal_id, include_terms=True))["orders"][0]
        assert order["status"] == "cancelled"
        last = order["audit_log"]["transitions"][-1]
        assert (last["from_status"], last["to_status"]) == ("approved", "cancelled")
        assert "budget pulled" in last["reason"]
        assert order["terms"]["deal_status"] == "cancelled"

    async def test_migration_opens_new_order_and_cancels_old(self, client, storage):
        terms = {
            "impressions": 5_000_000,
            "flight_start": "2099-04-01",
            "flight_end": "2099-04-30",
            "guaranteed": False,
        }
        old_id = await _book_quote(client, storage, terms=terms)
        old_order_id = (await storage.get_deal(old_id))["order_id"]
        booked_price = (await storage.get_deal(old_id))["pricing"]["final_cpm"]

        resp = await client.post(
            f"/api/v1/deals/{old_id}/migrate",
            json={"old_deal_id": old_id, "reason": "better path"},
        )

        assert resp.status_code == 201, resp.text
        new_id = resp.json()["new_deal_id"]
        new_order_id = resp.json()["new_deal"]["order_id"]
        assert new_order_id != old_order_id
        new_order = await order_service.get_order(new_order_id, include_terms=True)
        assert new_order["status"] == "approved"
        assert new_order["deal_id"] == new_id
        assert new_order["terms"]["lines"][0]["rate"] == booked_price
        old_order = await storage.get_order(old_order_id)
        assert old_order["status"] == "cancelled"
        assert new_id in old_order["audit_log"]["transitions"][-1]["reason"]

    async def test_deprecation_cancels_order(self, client, storage):
        deal_id = await _book_quote(client, storage)

        resp = await client.post(f"/api/v1/deals/{deal_id}/deprecate", json={"reason": "sunset"})

        assert resp.status_code == 200, resp.text
        order = (await order_service.list_orders(deal_id=deal_id, include_terms=True))["orders"][0]
        assert order["status"] == "cancelled"
        assert "sunset" in order["audit_log"]["transitions"][-1]["reason"]

    async def test_order_confirmed_by_ad_server_keeps_status_with_note(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        for status in ("in_progress", "syncing", "booked"):
            await order_service.transition_order(order_id, status)

        await client.post(f"/api/v1/deals/{deal_id}/deprecate", json={"reason": "sunset"})

        order = await storage.get_order(order_id)
        assert order["status"] == "booked"
        assert len(order["notes"]) == 1
        assert "'booked'" in order["notes"][0]["message"]
        assert "sunset" in order["notes"][0]["message"]

    async def test_notes_survive_later_transitions(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        for status in ("in_progress", "syncing", "booked"):
            await order_service.transition_order(order_id, status)
        await client.post(f"/api/v1/deals/{deal_id}/deprecate", json={"reason": "sunset"})

        await order_service.transition_order(order_id, "completed")

        order = await storage.get_order(order_id)
        assert order["status"] == "completed"
        assert len(order["notes"]) == 1

    async def test_already_cancelled_order_is_left_alone(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        await order_service.transition_order(order_id, "cancelled")
        before = await storage.get_order(order_id)

        await client.post(
            "/api/v1/deals/bulk", json={"operations": [{"action": "cancel", "deal_id": deal_id}]}
        )

        assert await storage.get_order(order_id) == before

    async def test_deal_without_order_still_cancels(self, client, storage):
        await storage.set_deal("DEMO-LEGACY", {"deal_id": "DEMO-LEGACY", "status": "confirmed"})
        _as_operator()

        resp = await client.post(
            "/api/v1/deals/bulk",
            json={"operations": [{"action": "cancel", "deal_id": "DEMO-LEGACY"}]},
        )

        assert resp.json()["results"][0]["success"] is True
        assert await _orders(storage) == []


class TestCreateOrderForDeal:
    async def test_booked_deal_returns_its_order(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        _as_operator()
        resp = await client.post("/api/v1/orders", json={"deal_id": deal_id})

        assert resp.status_code == 200
        assert resp.json()["order_id"] == order_id
        assert resp.json()["status"] == "approved"
        assert resp.json()["terms"]["budget"] == 141_300.0
        assert len(await _orders(storage)) == 1

    async def test_deal_without_order_gets_one_with_terms(self, client, storage):
        await storage.set_deal(
            "DEMO-OLD",
            {
                "deal_id": "DEMO-OLD",
                "status": "confirmed",
                "actual_price_cpm": 10.0,
                "impressions": 1000,
            },
        )

        _as_operator()
        first = await client.post("/api/v1/orders", json={"deal_id": "DEMO-OLD"})
        second = await client.post("/api/v1/orders", json={"deal_id": "DEMO-OLD"})

        assert first.json()["status"] == "draft"
        assert first.json()["terms"]["budget"] == 10.0
        assert second.json()["order_id"] == first.json()["order_id"]
        assert (await storage.get_deal("DEMO-OLD"))["order_id"] == first.json()["order_id"]
        assert len(await _orders(storage)) == 1

    @pytest.mark.usefixtures("anonymous_buyer_writes")
    async def test_order_named_by_deal_before_linking_is_found(self, client, storage):
        await storage.set_deal("DEMO-PRE", {"deal_id": "DEMO-PRE", "status": "confirmed"})
        await storage.set_order(
            "ORD-PRE",
            {
                "order_id": "ORD-PRE",
                "status": "draft",
                "deal_id": "DEMO-PRE",
                "created_at": "2026-01-01T00:00:00Z",
            },
        )

        resp = await client.post("/api/v1/orders", json={"deal_id": "DEMO-PRE"})

        assert resp.json()["order_id"] == "ORD-PRE"

    async def test_order_without_deal_is_still_a_draft(self, client, storage):
        _as_operator()
        resp = await client.post("/api/v1/orders", json={})
        assert resp.json()["status"] == "draft"
        assert resp.json()["terms"] is None

    async def test_mcp_lists_order_of_deal(self, client, storage):
        import json

        from ad_seller.interfaces.mcp_server import create_order, list_orders

        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        await _book_quote(client, storage, quote_id="qt-other", key="idem-other")

        listed = json.loads(await list_orders(deal_id=deal_id))
        created = json.loads(await create_order(deal_id=deal_id))

        assert [o["order_id"] for o in listed["orders"]] == [order_id]
        assert created["order_id"] == order_id
        assert len(json.loads(await list_orders())["orders"]) == 2


class TestChangeRequestByDeal:
    def _body(self, **ids):
        return {
            "idempotency_key": "cr-1",
            "change_type": "creative",
            "diffs": [{"field": "creative_id", "old_value": "c1", "new_value": "c2"}],
            **ids,
        }

    async def test_deal_id_resolves_its_order(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        resp = await client.post("/api/v1/change-requests", json=self._body(deal_id=deal_id))

        assert resp.status_code == 200, resp.text
        assert resp.json()["order_id"] == order_id
        assert resp.json()["deal_id"] == deal_id

    async def test_replay_by_deal_id_returns_same_request(self, client, storage):
        deal_id = await _book_quote(client, storage)

        first = await client.post("/api/v1/change-requests", json=self._body(deal_id=deal_id))
        second = await client.post("/api/v1/change-requests", json=self._body(deal_id=deal_id))

        assert first.json()["change_request_id"] == second.json()["change_request_id"]

    async def test_matching_order_and_deal_accepted(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        resp = await client.post(
            "/api/v1/change-requests", json=self._body(order_id=order_id, deal_id=deal_id)
        )

        assert resp.status_code == 200, resp.text

    async def test_order_of_another_deal_rejected(self, client, storage):
        deal_a = await _book_quote(client, storage)
        deal_b = await _book_quote(client, storage, quote_id="qt-b", key="idem-b")
        order_a = (await storage.get_deal(deal_a))["order_id"]

        resp = await client.post(
            "/api/v1/change-requests", json=self._body(order_id=order_a, deal_id=deal_b)
        )

        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "order_deal_mismatch"
        assert await storage.list_change_requests() == []

    async def test_deal_without_order_is_404(self, client, storage):
        _as_operator()
        await storage.set_deal("DEMO-OLD", {"deal_id": "DEMO-OLD", "status": "confirmed"})

        resp = await client.post("/api/v1/change-requests", json=self._body(deal_id="DEMO-OLD"))

        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "order_not_found"

    @pytest.mark.usefixtures("anonymous_buyer_writes")
    async def test_neither_order_nor_deal_is_422(self, client, storage):
        resp = await client.post("/api/v1/change-requests", json=self._body())
        assert resp.status_code == 422


class TestFindOrderForDeal:
    async def test_lookup_checks_deal_when_storage_ignores_filter(self):
        orders = {
            "ORD-A": {"order_id": "ORD-A", "deal_id": "DEMO-A", "created_at": "2026-01-01"},
            "ORD-B": {"order_id": "ORD-B", "deal_id": "DEMO-B", "created_at": "2026-01-02"},
        }
        unfiltered = AsyncMock()
        unfiltered.get_deal.return_value = {"deal_id": "DEMO-B"}
        unfiltered.list_orders.return_value = list(orders.values())

        found = await order_service.find_order_for_deal(unfiltered, "DEMO-B")

        assert found["order_id"] == "ORD-B"


class TestWhoSeesTerms:
    """Order reads carry the deal's commercial terms only for the seller's operator."""

    async def _reads(self, client, deal_id):
        listed = (await client.get("/api/v1/orders")).json()["orders"][0]
        one = (await client.get(f"/api/v1/orders/{listed['order_id']}")).json()
        by_deal = (await client.get("/api/v1/orders", params={"deal_id": deal_id})).json()
        created = (await client.post("/api/v1/orders", json={"deal_id": deal_id})).json()
        return [listed, one, by_deal["orders"][0], created]

    @pytest.mark.usefixtures("anonymous_buyer_writes")
    @pytest.mark.parametrize("caller", ["anonymous", "buyer"])
    async def test_no_terms_without_operator_key(self, client, storage, caller):
        deal_id = await _book_quote(client, storage)
        if caller == "anonymous":
            app.dependency_overrides[_get_optional_api_key_record] = lambda: None
        else:
            _as_buyer()

        reads = await self._reads(client, deal_id)

        assert all("terms" not in r for r in reads)
        assert all(r["deal_id"] == deal_id and r["status"] == "approved" for r in reads)

    async def test_operator_sees_terms_everywhere(self, client, storage):
        deal_id = await _book_quote(client, storage)
        _as_operator()

        reads = await self._reads(client, deal_id)

        assert [r["terms"]["budget"] for r in reads] == [141_300.0] * 4

    @pytest.mark.usefixtures("anonymous_buyer_writes")
    async def test_new_order_for_deal_has_no_terms_without_operator(self, client, storage):
        await storage.set_deal(
            "DEMO-NOORDER",
            {
                "deal_id": "DEMO-NOORDER",
                "status": "confirmed",
                "actual_price_cpm": 9.0,
                "impressions": 1000,
            },
        )
        app.dependency_overrides[_get_optional_api_key_record] = lambda: None

        resp = await client.post("/api/v1/orders", json={"deal_id": "DEMO-NOORDER"})

        assert resp.status_code == 200
        assert "terms" not in resp.json()
        assert resp.json()["deal_id"] == "DEMO-NOORDER"

    async def test_operator_order_without_deal_has_null_terms(self, client, storage):
        _as_operator()

        resp = await client.post("/api/v1/orders", json={})

        assert "terms" in resp.json() and resp.json()["terms"] is None

    async def test_service_default_leaves_terms_off(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        assert "terms" not in await order_service.get_order(order_id)
        assert "terms" not in (await order_service.list_orders())["orders"][0]
        assert "terms" in await order_service.get_order(order_id, include_terms=True)

    async def test_mcp_tools_leave_terms_off(self, client, storage):
        import json

        from ad_seller.interfaces.mcp_server import create_order, list_orders

        deal_id = await _book_quote(client, storage)

        listed = json.loads(await list_orders(deal_id=deal_id))
        created = json.loads(await create_order(deal_id=deal_id))

        assert "terms" not in listed["orders"][0]
        assert "terms" not in created
        assert created["order_id"] == listed["orders"][0]["order_id"]


def _future_terms(days_out=10, length=30, impressions=1_000_000):
    start = datetime.utcnow().date() + timedelta(days=days_out)
    return {
        "impressions": impressions,
        "flight_start": start.isoformat(),
        "flight_end": (start + timedelta(days=length)).isoformat(),
        "guaranteed": False,
    }


class TestOrderInsideQuoteClaim:
    async def test_concurrent_bookings_open_one_order(self, client, storage):
        import asyncio

        await storage.set_quote("qt-race", _make_available_quote(quote_id="qt-race"))
        _authenticate()

        responses = await asyncio.gather(
            *[
                client.post(
                    "/api/v1/deals", json={"idempotency_key": f"r{i}", "quote_id": "qt-race"}
                )
                for i in range(8)
            ]
        )

        assert sorted(r.status_code for r in responses) == [200] + [409] * 7
        deals = await storage.list_deals()
        orders = await _orders(storage)
        assert len(deals) == 1 and len(orders) == 1
        assert orders[0]["deal_id"] == deals[0]["deal_id"]
        assert deals[0]["order_id"] == orders[0]["order_id"]

    @pytest.mark.parametrize("failing", ["set_deal", "set_quote"])
    async def test_failed_booking_write_removes_the_order(self, client, storage, failing):
        await storage.set_quote("qt-fail", _make_available_quote(quote_id="qt-fail"))
        _authenticate()

        with patch.object(storage, failing, AsyncMock(side_effect=RuntimeError("disk full"))):
            with pytest.raises(RuntimeError):
                await client.post(
                    "/api/v1/deals", json={"idempotency_key": "f", "quote_id": "qt-fail"}
                )

        assert await _orders(storage) == []
        assert await storage.list_deals() == []
        assert (await storage.get_quote("qt-fail"))["status"] == "available"

    async def test_rebooking_after_a_failed_write_opens_one_order(self, client, storage):
        await storage.set_quote("qt-retry", _make_available_quote(quote_id="qt-retry"))
        _authenticate()
        with patch.object(storage, "set_deal", AsyncMock(side_effect=RuntimeError("down"))):
            with pytest.raises(RuntimeError):
                await client.post(
                    "/api/v1/deals", json={"idempotency_key": "x1", "quote_id": "qt-retry"}
                )

        resp = await client.post(
            "/api/v1/deals", json={"idempotency_key": "x2", "quote_id": "qt-retry"}
        )

        assert resp.status_code == 200, resp.text
        orders = await _orders(storage)
        assert [o["deal_id"] for o in orders] == [resp.json()["deal"]["deal_id"]]

    async def test_bulk_race_loser_opens_no_order(self, client, storage):
        await storage.set_quote("qt-bulk-race", _make_available_quote(quote_id="qt-bulk-race"))
        claim = AsyncMock(return_value=False)

        with patch("ad_seller.services.deal_service._claim_quote", claim):
            resp = await client.post(
                "/api/v1/deals/bulk",
                json={"operations": [{"action": "create", "quote_id": "qt-bulk-race"}]},
            )

        assert resp.json()["results"][0]["success"] is False
        assert await _orders(storage) == []

    @pytest.mark.parametrize("failing", ["set_deal", "set_quote"])
    async def test_bulk_failed_write_removes_the_order(self, client, storage, failing):
        await storage.set_quote("qt-bulk-fail", _make_available_quote(quote_id="qt-bulk-fail"))

        with patch.object(storage, failing, AsyncMock(side_effect=RuntimeError("disk full"))):
            resp = await client.post(
                "/api/v1/deals/bulk",
                json={"operations": [{"action": "create", "quote_id": "qt-bulk-fail"}]},
            )

        assert resp.json()["results"][0]["success"] is False
        assert await _orders(storage) == []
        assert await storage.list_deals() == []
        assert (await storage.get_quote("qt-bulk-fail"))["status"] == "available"

    async def test_direct_and_bulk_booking_race_opens_one_order(self, client, storage):
        import asyncio

        await storage.set_quote("qt-mixed", _make_available_quote(quote_id="qt-mixed"))
        _authenticate()

        await asyncio.gather(
            client.post("/api/v1/deals", json={"idempotency_key": "m1", "quote_id": "qt-mixed"}),
            client.post(
                "/api/v1/deals/bulk",
                json={"operations": [{"action": "create", "quote_id": "qt-mixed"}]},
            ),
        )

        deals = await storage.list_deals()
        orders = await _orders(storage)
        assert len(deals) == 1
        assert [o["deal_id"] for o in orders] == [deals[0]["deal_id"]]


class TestExpiryClosesOrder:
    async def _expire(self, storage, deal_id):
        deal = await storage.get_deal(deal_id)
        deal["expires_at"] = (datetime.utcnow() - timedelta(minutes=1)).isoformat() + "Z"
        await storage.set_deal(deal_id, deal)

    async def test_expired_booking_cancels_its_order(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        await self._expire(storage, deal_id)

        resp = await client.get(f"/api/v1/deals/{deal_id}")

        assert resp.json()["deal"]["status"] == "expired"
        order = await storage.get_order(order_id)
        assert order["status"] == "cancelled"
        last = order["audit_log"]["transitions"][-1]
        assert (last["from_status"], last["to_status"]) == ("approved", "cancelled")
        assert "expired" in last["reason"]

    async def test_unexpired_booking_keeps_its_order(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]

        await client.get(f"/api/v1/deals/{deal_id}")

        assert (await storage.get_order(order_id))["status"] == "approved"

    async def test_repeated_reads_after_expiry_leave_the_order_alone(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        await self._expire(storage, deal_id)
        await client.get(f"/api/v1/deals/{deal_id}")
        first = await storage.get_order(order_id)

        await client.get(f"/api/v1/deals/{deal_id}")

        assert await storage.get_order(order_id) == first

    async def test_order_confirmed_by_ad_server_gets_a_note(self, client, storage):
        deal_id = await _book_quote(client, storage)
        order_id = (await storage.get_deal(deal_id))["order_id"]
        for status in ("in_progress", "syncing", "booked"):
            await order_service.transition_order(order_id, status)
        await self._expire(storage, deal_id)

        await client.get(f"/api/v1/deals/{deal_id}")

        order = await storage.get_order(order_id)
        assert order["status"] == "booked"
        assert "expired" in order["notes"][-1]["message"]

    async def test_expiring_deal_without_order(self, client, storage):
        past = (datetime.utcnow() - timedelta(minutes=1)).isoformat() + "Z"
        await storage.set_deal(
            "DEMO-OLD",
            {"deal_id": "DEMO-OLD", "deal_type": "PD", "status": "proposed", "expires_at": past},
        )

        resp = await client.get("/api/v1/deals/DEMO-OLD")

        assert resp.status_code == 200, resp.text
        assert (await storage.get_deal("DEMO-OLD"))["status"] == "expired"
        assert await _orders(storage) == []


class TestCancellationClosesOrder:
    async def _cancel(self, client, deal_id, **body):
        _as_operator()
        return await client.post(
            f"/api/v1/deals/{deal_id}/cancel", json={"reason": "campaign withdrawn", **body}
        )

    async def test_full_cancellation_cancels_the_order(self, client, storage):
        deal_id = await _book_quote(client, storage, terms=_future_terms())
        order_id = (await storage.get_deal(deal_id))["order_id"]

        resp = await self._cancel(client, deal_id, cancel_pct=1.0)

        assert resp.status_code == 200, resp.text
        order = await storage.get_order(order_id)
        assert order["status"] == "cancelled"
        assert "campaign withdrawn" in order["audit_log"]["transitions"][-1]["reason"]

    @pytest.mark.parametrize(
        "body",
        [
            {"cancel_pct": 0.5},
            {
                "cancel_pct": 1.0,
                "effective_date": (datetime.utcnow().date() + timedelta(days=15)).isoformat(),
            },
        ],
        ids=["partial", "full-later"],
    )
    async def test_deal_still_trading_keeps_its_order(self, client, storage, body):
        deal_id = await _book_quote(client, storage, terms=_future_terms())
        order_id = (await storage.get_deal(deal_id))["order_id"]

        resp = await self._cancel(client, deal_id, **body)

        assert resp.status_code == 200, resp.text
        assert (await storage.get_order(order_id))["status"] == "approved"
