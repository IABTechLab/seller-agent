# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Unit tests for IAB Deals API v1.0 — Deal Booking endpoints.

Tests POST /api/v1/deals and GET /api/v1/deals/{deal_id}.
"""

import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Stub execution_activation_flow (cancel-scope leak on ad-server
# connection failure, unresolved -- issue #60 part 2).
_broken_flows = [
    "ad_seller.flows.execution_activation_flow",
]
for _mod_name in _broken_flows:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        _cls_name = _mod_name.rsplit(".", 1)[-1].replace("_", " ").title().replace(" ", "")
        setattr(_stub, _cls_name, type(_cls_name, (), {}))
        sys.modules[_mod_name] = _stub

from datetime import datetime, timedelta  # noqa: E402

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402

# =============================================================================
# Helpers
# =============================================================================


def _advertiser_key_record(
    advertiser_id: str = "adv-test-1",
    agency_id: str = "agency-test-1",
    seat_id: str = "seat-test-1",
):
    """A MagicMock API key record whose identity resolves to ADVERTISER tier.

    ``BuyerContext.effective_tier`` requires BOTH ``agency_id`` and
    ``advertiser_id`` to reach ADVERTISER (progressive-revelation chain),
    so all three fields are set to match a real ``ApiKeyRecord`` identity
    and the default fixture quote's ``buyer_tier": "advertiser"``.
    """
    return MagicMock(
        identity=BuyerIdentity(seat_id=seat_id, agency_id=agency_id, advertiser_id=advertiser_id)
    )


def _authenticate(record=None):
    """Override the optional-key dependency with an authenticated buyer."""
    app.dependency_overrides[_get_optional_api_key_record] = lambda: (
        record if record is not None else _advertiser_key_record()
    )


def _seed_quote_history(mock_storage, quote_id, buyer_id, product_id, quoted_cpm):
    """Write a ``QuoteHistoryStore`` record directly, matching the shape
    ``quote_service.create_quote`` writes at quote-creation time. Used to
    exercise the booking endpoint's ownership check against a specific
    recorded buyer."""
    mock_storage._store[f"quote_history:{quote_id}"] = {
        "quote_id": quote_id,
        "buyer_id": buyer_id,
        "product_id": product_id,
        "quoted_cpm": quoted_cpm,
        "quoted_at": datetime.utcnow().isoformat(),
        "expires_at": None,
    }


def _make_available_quote(**overrides):
    defaults = {
        "quote_id": "qt-test123456",
        "status": "available",
        "deal_type": "PD",
        "product": {
            "product_id": "ctv-premium-sports",
            "name": "Premium CTV - Sports",
            "inventory_type": "ctv",
        },
        "pricing": {
            "base_cpm": 35.0,
            "tier_discount_pct": 15.0,
            "volume_discount_pct": 5.0,
            "final_cpm": 28.26,
            "currency": "USD",
            "pricing_model": "cpm",
            "rationale": "Base price: $35.00 CPM | Advertiser tier: -15% | Final: $28.26",
        },
        "terms": {
            "impressions": 5000000,
            "flight_start": "2026-04-01",
            "flight_end": "2026-04-30",
            "guaranteed": False,
        },
        "buyer_tier": "advertiser",
        "expires_at": (datetime.utcnow() + timedelta(hours=23)).isoformat() + "Z",
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    defaults.update(overrides)
    return defaults


@pytest.fixture
def mock_storage():
    store = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_quote = AsyncMock(side_effect=lambda qid: store.get(f"quote:{qid}"))
    storage.set_quote = AsyncMock(
        side_effect=lambda qid, data, ttl=86400: store.__setitem__(f"quote:{qid}", data)
    )
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(
        side_effect=lambda did, data: store.__setitem__(f"deal:{did}", data)
    )
    storage._store = store
    return storage


@pytest.fixture
def client(mock_storage):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    transport = ASGITransport(app=app)
    c = httpx.AsyncClient(transport=transport, base_url="http://test")
    yield c
    app.dependency_overrides.clear()


# =============================================================================
# POST /api/v1/deals
# =============================================================================


class TestBookDeal:
    async def test_happy_path_book_deal(self, client, mock_storage):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200
        # Shared DealBookingResponse envelope wraps the Deal primitive.
        data = resp.json()["deal"]
        assert data["deal_id"].startswith("DEMO-")
        assert data["status"] == "booked"
        assert data["quote_id"] == quote["quote_id"]
        assert data["pricing"]["final_cpm"]["amount_micros"] == 28_260_000
        assert data["pricing"]["base_cpm"]["amount_micros"] == 35_000_000
        assert data["terms"]["impressions"] == 5000000
        assert data["product"]["product_id"] == "ctv-premium-sports"
        assert "ttd" in data["activation_instructions"]
        assert "dv360" in data["activation_instructions"]
        assert data["openrtb_params"]["id"] == data["deal_id"]
        assert data["openrtb_params"]["bidfloor"]["amount_micros"] == 28_260_000

    async def test_quote_status_updated_to_booked(self, client, mock_storage):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200
        deal_id = resp.json()["deal"]["deal_id"]
        stored_quote = mock_storage._store[f"quote:{quote['quote_id']}"]
        assert stored_quote["status"] == "booked"
        assert stored_quote["deal_id"] == deal_id

    async def test_deal_stored_in_deal_storage(self, client, mock_storage):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )

        deal_id = resp.json()["deal"]["deal_id"]
        stored_deal = mock_storage._store[f"deal:{deal_id}"]
        assert stored_deal["deal_id"] == deal_id
        assert stored_deal["status"] == "confirmed"

    async def test_pa_deal_sets_auction_type_3(self, client, mock_storage):
        quote = _make_available_quote(deal_type="PA")
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200
        assert resp.json()["deal"]["openrtb_params"]["at"] == 3

    # Error cases

    async def test_quote_not_found(self, client, mock_storage):
        _authenticate()
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-notfound", "quote_id": "qt-nonexistent"},
            )
        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "quote_not_found"

    async def test_expired_quote_returns_410(self, client, mock_storage):
        quote = _make_available_quote(
            expires_at=(datetime.utcnow() - timedelta(hours=1)).isoformat() + "Z",
        )
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )
        assert resp.status_code == 410
        assert resp.json()["detail"]["error"] == "quote_expired"

    async def test_already_booked_quote_returns_409(self, client, mock_storage):
        quote = _make_available_quote(status="booked")
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-book", "quote_id": quote["quote_id"]},
            )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "quote_already_booked"

    async def test_idempotent_replay_returns_same_deal(self, client, mock_storage):
        """FD-12: same idempotency_key -> same Deal, no duplicate booking."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            first = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-replay", "quote_id": quote["quote_id"]},
            )
            # The quote is now booked; a naive re-book would 409. Replaying the
            # SAME key must instead return the original deal (200), unchanged.
            second = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-replay", "quote_id": quote["quote_id"]},
            )

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["deal"]["deal_id"] == second.json()["deal"]["deal_id"]

    async def test_reused_key_different_body_returns_409(self, client, mock_storage):
        """Same idempotency_key against a different quote_id is a conflict (FD-12, issue #44)."""
        quote_a = _make_available_quote(quote_id="qt-first111111")
        quote_b = _make_available_quote(quote_id="qt-second222222")
        mock_storage._store[f"quote:{quote_a['quote_id']}"] = quote_a
        mock_storage._store[f"quote:{quote_b['quote_id']}"] = quote_b
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            first = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-conflict", "quote_id": quote_a["quote_id"]},
            )
            second = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-conflict", "quote_id": quote_b["quote_id"]},
            )

        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"]["error"] == "idempotency_conflict"

    async def test_idempotency_key_scoped_per_buyer(self, client, mock_storage):
        """FD-12 scopes the idempotency namespace per buyer — a record stored
        under one buyer's identity must not be visible to a different buyer
        who reuses the same client-chosen key (review follow-up on #50)."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        # As if buyer A already booked a (different) deal under this key.
        mock_storage._store["idempotency:deal:advertiser:adv-buyer-a:idem-shared"] = {
            "deal_id": "DEMO-OTHERBUYER",
            "payload_hash": "not-the-real-hash",
        }

        # Full seat/agency/advertiser chain -- ADVERTISER tier, matching the
        # default fixture quote's "advertiser" buyer_tier (the security fix's
        # tier-consistency check requires this, unlike before).
        buyer_b = _advertiser_key_record(
            advertiser_id="adv-buyer-b", agency_id="agency-buyer-b", seat_id="seat-buyer-b"
        )
        app.dependency_overrides[_get_optional_api_key_record] = lambda: buyer_b
        try:
            with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
                resp = await client.post(
                    "/api/v1/deals",
                    json={"idempotency_key": "idem-shared", "quote_id": quote["quote_id"]},
                )
        finally:
            app.dependency_overrides[_get_optional_api_key_record] = lambda: None

        assert resp.status_code == 200
        assert resp.json()["deal"]["deal_id"] != "DEMO-OTHERBUYER"

    async def test_legacy_string_record_replays_without_conflict(self, client, mock_storage):
        """Pre-migration idempotency records — bare string deal_id, unscoped
        key, no stored hash, exactly as main writes them today — must still
        replay cleanly via the legacy-key fallback rather than book a
        duplicate deal (review follow-up on #50: a retry straddling the
        deploy that added payload-hash conflict detection AND buyer
        scoping)."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        mock_storage._store["deal:DEMO-LEGACY0001"] = {
            "deal_id": "DEMO-LEGACY0001",
            "deal_type": "PD",
            "status": "proposed",
            "quote_id": quote["quote_id"],
            "product": {
                "product_id": "ctv-premium-sports",
                "name": "CTV",
                "inventory_type": "ctv",
            },
            "pricing": {"base_cpm": 35.0, "final_cpm": 28.26, "currency": "USD"},
            "terms": {"impressions": 5000000},
            "expires_at": (datetime.utcnow() + timedelta(days=29)).isoformat() + "Z",
            "created_at": datetime.utcnow().isoformat() + "Z",
        }
        # True pre-PR50 shape as main actually writes it: bare, unscoped
        # key with no scope segment (buyer-scoping didn't exist yet either).
        mock_storage._store["idempotency:deal:idem-legacy"] = "DEMO-LEGACY0001"
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-legacy", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200
        assert resp.json()["deal"]["deal_id"] == "DEMO-LEGACY0001"
        # No duplicate deal was minted.
        deal_keys = [k for k in mock_storage._store if k.startswith("deal:")]
        assert deal_keys == ["deal:DEMO-LEGACY0001"]


# =============================================================================
# Security fix: booking requires a verified buyer matching the quote
# =============================================================================


class TestBookDealRequiresVerifiedBuyer:
    """POST /api/v1/deals used to book at the quoted price for ANY caller,
    anonymous or not -- an optional key only scoped the idempotency key,
    with no check that the caller was the buyer the quote was priced for.
    These tests cover the closed gap: anonymous rejection, wrong-buyer
    rejection (by recorded identity and by tier), and the owning buyer
    still booking successfully."""

    async def test_anonymous_booking_is_401(self, client, mock_storage):
        """Default `client` fixture is anonymous -- no override needed."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-anon", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 401
        assert resp.json()["detail"]["error"] == "authentication_required"

    async def test_valid_key_but_wrong_buyer_is_403(self, client, mock_storage):
        """A valid, authenticated key that is NOT the quote's owner is
        rejected -- this is the exact hole the fix closes: a different
        buyer who merely learned the quote_id could not book at the
        original buyer's negotiated tier pricing."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _seed_quote_history(
            mock_storage,
            quote["quote_id"],
            buyer_id="advertiser:adv-owner",
            product_id=quote["product"]["product_id"],
            quoted_cpm=quote["pricing"]["final_cpm"],
        )
        intruder = _advertiser_key_record(
            advertiser_id="adv-intruder", agency_id="agency-intruder", seat_id="seat-intruder"
        )
        _authenticate(intruder)

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-intruder", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 403
        assert resp.json()["detail"]["error"] == "buyer_mismatch"

    async def test_owning_buyer_books_successfully(self, client, mock_storage):
        """The buyer recorded as the quote's owner (via QuoteHistoryStore,
        written at quote-creation time) books normally."""
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _seed_quote_history(
            mock_storage,
            quote["quote_id"],
            buyer_id="advertiser:adv-owner",
            product_id=quote["product"]["product_id"],
            quoted_cpm=quote["pricing"]["final_cpm"],
        )
        owner = _advertiser_key_record(
            advertiser_id="adv-owner", agency_id="agency-owner", seat_id="seat-owner"
        )
        _authenticate(owner)

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-owner", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200
        assert resp.json()["deal"]["deal_id"].startswith("DEMO-")

    async def test_lower_tier_buyer_is_403(self, client, mock_storage):
        """No quote-history record (e.g. a quote seeded outside the normal
        create-quote path), but the caller's verified tier is BELOW the
        quote's priced tier -- rejected on tier consistency, the fix's
        second line of defense when identity provenance is unavailable."""
        quote = _make_available_quote()  # buyer_tier="advertiser"
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        # A valid key with no revealed identity resolves to PUBLIC tier.
        public_tier_caller = MagicMock(identity=BuyerIdentity())
        _authenticate(public_tier_caller)

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-lowtier", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 403
        assert resp.json()["detail"]["error"] == "buyer_tier_mismatch"

    async def test_public_tier_quote_bookable_by_any_authenticated_buyer(
        self, client, mock_storage
    ):
        """A quote priced at PUBLIC tier (no identity asserted at quote
        time) asserted nothing buyer-specific -- any authenticated buyer
        may book it; only fully anonymous callers are rejected."""
        quote = _make_available_quote(buyer_tier="public")
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _seed_quote_history(
            mock_storage,
            quote["quote_id"],
            buyer_id="public",
            product_id=quote["product"]["product_id"],
            quoted_cpm=quote["pricing"]["final_cpm"],
        )
        _authenticate()

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-public-quote", "quote_id": quote["quote_id"]},
            )

        assert resp.status_code == 200


# =============================================================================
# GET /api/v1/deals/{deal_id}
# =============================================================================


class TestGetDeal:
    async def test_retrieve_stored_deal(self, client, mock_storage):
        deal_data = {
            "deal_id": "DEMO-ABC123456789",
            "deal_type": "PD",
            "status": "proposed",
            "quote_id": "qt-test123456",
            "product": {"product_id": "ctv-premium-sports", "name": "CTV", "inventory_type": "ctv"},
            "pricing": {"base_cpm": 35.0, "final_cpm": 28.26, "currency": "USD"},
            "terms": {
                "impressions": 5000000,
                "flight_start": "2026-04-01",
                "flight_end": "2026-04-30",
            },
            "expires_at": (datetime.utcnow() + timedelta(days=29)).isoformat() + "Z",
            "created_at": datetime.utcnow().isoformat() + "Z",
        }
        mock_storage._store["deal:DEMO-ABC123456789"] = deal_data

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals/DEMO-ABC123456789")

        assert resp.status_code == 200
        assert resp.json()["deal"]["deal_id"] == "DEMO-ABC123456789"

    async def test_deal_not_found(self, client, mock_storage):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals/DEMO-NONEXISTENT")
        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "deal_not_found"

    async def test_lazy_expiry_for_proposed_deal(self, client, mock_storage):
        deal_data = {
            "deal_id": "DEMO-EXPIREDONE1",
            "deal_type": "PD",
            "status": "proposed",
            "quote_id": "qt-test123456",
            "product": {"product_id": "ctv-premium-sports", "name": "CTV", "inventory_type": "ctv"},
            "pricing": {"base_cpm": 35.0, "final_cpm": 28.26, "currency": "USD"},
            "terms": {
                "impressions": 5000000,
                "flight_start": "2026-04-01",
                "flight_end": "2026-04-30",
            },
            "expires_at": (datetime.utcnow() - timedelta(days=1)).isoformat() + "Z",
        }
        mock_storage._store["deal:DEMO-EXPIREDONE1"] = deal_data

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals/DEMO-EXPIREDONE1")

        assert resp.status_code == 200
        assert resp.json()["deal"]["status"] == "expired"
        assert mock_storage._store["deal:DEMO-EXPIREDONE1"]["status"] == "expired"

    async def test_active_deal_not_expired(self, client, mock_storage):
        deal_data = {
            "deal_id": "DEMO-ACTIVEDEAL1",
            "deal_type": "PD",
            "status": "active",
            "quote_id": "qt-test123456",
            "product": {"product_id": "ctv-premium-sports", "name": "CTV", "inventory_type": "ctv"},
            "pricing": {"base_cpm": 35.0, "final_cpm": 28.26, "currency": "USD"},
            "terms": {
                "impressions": 5000000,
                "flight_start": "2026-04-01",
                "flight_end": "2026-04-30",
            },
            "expires_at": (datetime.utcnow() - timedelta(days=1)).isoformat() + "Z",
        }
        mock_storage._store["deal:DEMO-ACTIVEDEAL1"] = deal_data

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals/DEMO-ACTIVEDEAL1")

        assert resp.status_code == 200
        assert resp.json()["deal"]["status"] == "active"


# =============================================================================
# Booked status: a quote booking is live as soon as it clears
# =============================================================================


class TestQuoteBookingIsBooked:
    """A cleared quote booking is ``booked`` on the wire (``confirmed`` in
    storage), the same as a template or bulk booking, instead of being left
    at ``proposed`` with nothing ever moving it on."""

    async def _book(self, client, mock_storage):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-booked", "quote_id": quote["quote_id"]},
            )
        assert resp.status_code == 200
        return resp.json()["deal"]

    async def test_read_back_reports_booked(self, client, mock_storage):
        deal = await self._book(client, mock_storage)

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get(f"/api/v1/deals/{deal['deal_id']}")

        assert resp.status_code == 200
        assert resp.json()["deal"]["status"] == "booked"

    async def test_booked_deal_does_not_lapse_at_expires_at(self, client, mock_storage):
        deal = await self._book(client, mock_storage)
        stored = mock_storage._store[f"deal:{deal['deal_id']}"]
        stored["expires_at"] = (datetime.utcnow() - timedelta(days=1)).isoformat() + "Z"

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get(f"/api/v1/deals/{deal['deal_id']}")

        assert resp.json()["deal"]["status"] == "booked"
        assert mock_storage._store[f"deal:{deal['deal_id']}"]["status"] == "confirmed"

    async def test_booked_deal_exports_as_active_to_dsps(self, client, mock_storage):
        from ad_seller.services import deal_service

        deal = await self._book(client, mock_storage)
        mock_storage.list_deals = AsyncMock(
            return_value=[mock_storage._store[f"deal:{deal['deal_id']}"]]
        )

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            ttd = await deal_service.export_deals("ttd")
            dv360 = await deal_service.export_deals("dv360")
            xandr = await deal_service.export_deals("xandr")

        assert ttd["deals"][0]["Status"] == "Active"
        assert dv360["deals"][0]["status"] == "ACCEPTED"
        assert xandr["deals"][0]["active"] is True

    async def test_booked_filter_lists_quote_bookings(self, client, mock_storage):
        from ad_seller.interfaces.api import deps

        deal = await self._book(client, mock_storage)
        mock_storage.list_deals = AsyncMock(
            return_value=[mock_storage._store[f"deal:{deal['deal_id']}"]]
        )
        app.dependency_overrides[deps._require_operator_api_key_record] = lambda: (
            _advertiser_key_record()
        )

        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals", params={"status": "booked"})

        assert resp.status_code == 200, resp.text
        assert [d["deal"]["deal_id"] for d in resp.json()["deals"]] == [deal["deal_id"]]


# =============================================================================
# End-to-End: Quote → Book → Retrieve
# =============================================================================


class TestQuoteToDealFlow:
    async def test_full_quote_to_deal_flow(self, client, mock_storage):
        from ad_seller.models.core import DealType, PricingModel
        from ad_seller.models.flow_state import ProductDefinition

        # Same authenticated buyer creates the quote and books it -- the
        # real QuoteHistoryStore record written by POST /api/v1/quotes now
        # backs the booking endpoint's ownership check end-to-end.
        _authenticate()

        products = {
            "ctv-premium-sports": ProductDefinition(
                product_id="ctv-premium-sports",
                name="Premium CTV - Sports",
                inventory_type="ctv",
                supported_deal_types=[DealType.PREFERRED_DEAL],
                supported_pricing_models=[PricingModel.CPM],
                base_cpm=35.0,
                floor_cpm=28.0,
                minimum_impressions=100000,
            ),
        }
        mock_flow = MagicMock()
        mock_flow.state = MagicMock()
        mock_flow.state.products = products
        mock_flow.kickoff = AsyncMock()
        mock_flow.kickoff_async = AsyncMock()

        # POST /api/v1/quotes now reads from `_get_static_product_catalog`
        # rather than running ProductSetupFlow per request. The deal-booking
        # endpoint still uses ProductSetupFlow, so we patch both.
        catalog = {
            "products": products,
            "inventory_types": sorted({p.inventory_type for p in products.values()}),
        }
        with (
            patch("ad_seller.flows.ProductSetupFlow", return_value=mock_flow),
            patch(
                "ad_seller.interfaces.api.main._get_static_product_catalog",
                return_value=catalog,
            ),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            # Step 1: Create quote (shared QuoteRequest requires idempotency_key)
            quote_resp = await client.post(
                "/api/v1/quotes",
                json={
                    "idempotency_key": "idem-flow-quote-1",
                    "product_id": "ctv-premium-sports",
                    "deal_type": "PD",
                    "impressions": 5000000,
                    "flight_start": (datetime.utcnow().date() + timedelta(days=7)).isoformat(),
                    "flight_end": (datetime.utcnow().date() + timedelta(days=36)).isoformat(),
                },
            )
            assert quote_resp.status_code == 200
            quote_id = quote_resp.json()["quote"]["quote_id"]

            # Step 2: Book deal from quote
            deal_resp = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-flow-book-1", "quote_id": quote_id},
            )
            assert deal_resp.status_code == 200
            deal_id = deal_resp.json()["deal"]["deal_id"]
            assert deal_id.startswith("DEMO-")

            # Step 3: Retrieve the deal
            get_deal_resp = await client.get(f"/api/v1/deals/{deal_id}")
            assert get_deal_resp.status_code == 200
            assert get_deal_resp.json()["deal"]["deal_id"] == deal_id

            # Step 4: Verify original quote is now "booked"
            get_quote_resp = await client.get(f"/api/v1/quotes/{quote_id}")
            assert get_quote_resp.status_code == 200
            assert get_quote_resp.json()["quote"]["status"] == "booked"
            assert get_quote_resp.json()["quote"]["deal_id"] == deal_id

            # Step 5: Double-booking returns 409. A *different* idempotency key
            # forces a real re-book attempt (the quote is already booked) rather
            # than an idempotent replay of Step 2.
            double_book = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-flow-book-2", "quote_id": quote_id},
            )
            assert double_book.status_code == 409
