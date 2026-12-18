"""Task 10: End-to-End Deal Flow with Dummy Data.

Tests the key flow components with mocked external dependencies:
- Pricing engine produces correct tiered pricing
- Deal request flow creates deals end-to-end
- Order state transitions (via storage)
- Approval gate integration
"""

from datetime import datetime

import pytest

import ad_seller.flows.deal_request_flow as deal_request_flow_module
from ad_seller.models.buyer_identity import AccessTier, BuyerContext, BuyerIdentity
from ad_seller.models.core import DealType, PricingModel
from ad_seller.models.flow_state import (
    ProductDefinition,
)

from .conftest import InMemoryStorage, make_settings


@pytest.fixture(autouse=True)
def default_catalog(monkeypatch):
    """Pin the seller's default catalog for every test here.

    The chat flow reads ``catalog_service.get_static_product_catalog()``,
    whose process-wide cache other test modules replace, and which follows
    ``AD_SERVER_TYPE`` (the CSV catalog has no display or plain video
    product). Pinning it keeps these tests independent of run order and of
    the local environment.
    """
    from ad_seller.services import catalog_service

    catalog = catalog_service.build_static_product_catalog()

    async def static_catalog():
        return catalog

    monkeypatch.setattr(catalog_service, "get_static_product_catalog", static_catalog)
    return catalog


# ============================================================================
# Pricing Engine
# ============================================================================


class TestPricingEngine:
    """Verify pricing engine produces correct tiered pricing."""

    def _build_engine(self):
        from ad_seller.engines.pricing_rules_engine import PricingRulesEngine
        from ad_seller.models.pricing_tiers import TieredPricingConfig

        config = TieredPricingConfig(seller_organization_id="test-seller")
        return PricingRulesEngine(config)

    def test_public_tier_no_discount(self):
        engine = self._build_engine()
        ctx = BuyerContext(identity=BuyerIdentity(), is_authenticated=False)
        decision = engine.calculate_price(
            product_id="ctv-001",
            base_price=35.0,
            buyer_context=ctx,
            deal_type=DealType.PREFERRED_DEAL,
            volume=0,
            inventory_type="ctv",
        )
        # Public tier should get base price (no discount)
        assert decision.final_price >= 35.0
        assert decision.tier_discount == 0.0

    def test_agency_tier_gets_discount(self):
        engine = self._build_engine()
        identity = BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        ctx = BuyerContext(identity=identity, is_authenticated=True)
        decision = engine.calculate_price(
            product_id="ctv-001",
            base_price=35.0,
            buyer_context=ctx,
            deal_type=DealType.PREFERRED_DEAL,
            volume=0,
            inventory_type="ctv",
        )
        assert decision.tier_discount > 0
        assert decision.final_price < 35.0

    def test_advertiser_tier_best_discount(self):
        engine = self._build_engine()
        identity = BuyerIdentity(
            agency_id="ag-001",
            agency_name="Test Agency",
            advertiser_id="adv-001",
            advertiser_name="Test Advertiser",
        )
        ctx = BuyerContext(identity=identity, is_authenticated=True)
        decision = engine.calculate_price(
            product_id="ctv-001",
            base_price=35.0,
            buyer_context=ctx,
            deal_type=DealType.PREFERRED_DEAL,
            volume=0,
            inventory_type="ctv",
        )
        assert decision.tier_discount > 0
        assert decision.final_price < 35.0


# ============================================================================
# Deal Request Flow (DealRequestFlow)
# ============================================================================


class TestDealRequestFlowE2E:
    """End-to-end tests of the deal request flow logic.

    We import the flow state and step methods directly, bypassing CrewAI's
    Flow.__init__ (which cannot instantiate SellerFlowState without defaults
    in the current crewai version). This tests the actual business logic.
    """

    def _make_state(self, request_text, buyer_context=None, seller_org="INTEG"):
        """Create a DealRequestState manually and return (module, state)."""
        mod = deal_request_flow_module
        state = mod.DealRequestState(
            flow_id="test-flow-001",
            flow_type="deal_request",
            seller_organization_id=seller_org,
            seller_name="Test Publisher",
            request_text=request_text,
            buyer_context=buyer_context,
        )
        return mod, state

    async def _run_steps(self, request_text, buyer_context=None, seller_org="INTEG"):
        """Run the flow steps manually in sequence on a DealRequestState."""
        mod, state = self._make_state(request_text, buyer_context, seller_org)

        settings = make_settings(seller_organization_id=seller_org)

        # We create a minimal object that has .state and ._settings
        # and call each step method as a plain coroutine (they only use self.state).
        class FakeFlow:
            pass

        flow = FakeFlow()
        flow.state = state
        flow._settings = settings

        # Execute steps in order
        await mod.DealRequestFlow.receive_request(flow)
        await mod.DealRequestFlow.validate_buyer(flow)
        await mod.DealRequestFlow.parse_deal_requirements(flow)
        await mod.DealRequestFlow.apply_tiered_pricing(flow)
        await mod.DealRequestFlow.create_deal_for_dsp(flow)
        await mod.DealRequestFlow.generate_response(flow)

        deal_dict = flow.state.deal_output.model_dump() if flow.state.deal_output else None
        return {
            "request_type": flow.state.request_type,
            "response": flow.state.response_text,
            "deal": deal_dict,
            "status": flow.state.status.value,
            "errors": flow.state.errors,
        }

    async def test_agency_buyer_creates_ctv_deal(self):
        identity = BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        ctx = BuyerContext(identity=identity, is_authenticated=True)

        result = await self._run_steps("I want to create a CTV deal", buyer_context=ctx)

        assert result["status"] in ("completed", "deal_created")
        assert result["deal"] is not None
        deal = result["deal"]
        # A real catalog CTV product, booked through the quote -> deal
        # services: the deal is stored and can be fetched by its ID.
        assert deal["product_id"].startswith("prod-")
        assert deal["price"] > 0
        from ad_seller.services import deal_service

        stored = await deal_service.get_deal(deal["deal_id"])
        assert stored["deal_id"] == deal["deal_id"]
        assert stored["product"]["product_id"] == deal["product_id"]

    async def test_public_buyer_rejected_for_deal_creation(self):
        ctx = BuyerContext(identity=BuyerIdentity(), is_authenticated=False)

        result = await self._run_steps("Create a display deal", buyer_context=ctx)

        assert result["status"] == "failed"
        assert "authenticate" in result["response"].lower()

    async def test_inquiry_returns_pricing_info(self):
        identity = BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        ctx = BuyerContext(identity=identity, is_authenticated=True)

        result = await self._run_steps("What is the price for video inventory?", buyer_context=ctx)

        assert result["request_type"] == "inquiry"
        assert result["status"] == "completed"

    async def test_pg_deal_type_detection(self):
        identity = BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        ctx = BuyerContext(identity=identity, is_authenticated=True)

        # PG needs a volume to guarantee (quote_service rejects PG without one).
        result = await self._run_steps(
            "Create a programmatic guaranteed CTV deal for 500k impressions",
            buyer_context=ctx,
        )

        assert result["deal"] is not None
        assert result["deal"]["deal_type"] == DealType.PROGRAMMATIC_GUARANTEED.value
        assert result["deal"]["guaranteed_impressions"] == 500_000

    async def test_flight_end_rolls_over_year_end(self, monkeypatch):
        class FrozenDatetime(datetime):
            @classmethod
            def utcnow(cls):
                # Far in the future: booking checks the quote's expiry
                # against the real clock, so a past date would expire it.
                return cls(2098, 12, 15)

        # Default flight dates come from the shared flight_dates helper (the same
        # defaults as POST /api/v1/quotes), not from the chat flow.
        import ad_seller.services.flight_dates as flight_dates_module

        monkeypatch.setattr(flight_dates_module, "datetime", FrozenDatetime)
        identity = BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        ctx = BuyerContext(identity=identity, is_authenticated=True)

        result = await self._run_steps("I want to create a CTV deal", buyer_context=ctx)

        assert result["deal"]["flight_start"] == "2098-12-15"
        assert result["deal"]["flight_end"] == "2099-01-14"


# ============================================================================
# Order state transitions (using in-memory storage)
# ============================================================================


class TestOrderStateTransitions:
    """Test order lifecycle via storage."""

    async def test_order_draft_to_approved(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        order = {
            "order_id": "ord-001",
            "deal_id": "DEAL-001",
            "status": "draft",
            "created_at": "2026-03-26T10:00:00Z",
        }
        await storage.set_order("ord-001", order)

        # Transition to approved
        loaded = await storage.get_order("ord-001")
        assert loaded is not None
        loaded["status"] = "approved"
        await storage.set_order("ord-001", loaded)

        updated = await storage.get_order("ord-001")
        assert updated["status"] == "approved"

    async def test_order_approved_to_delivering(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        order = {"order_id": "ord-002", "status": "approved"}
        await storage.set_order("ord-002", order)

        loaded = await storage.get_order("ord-002")
        loaded["status"] = "delivering"
        await storage.set_order("ord-002", loaded)

        updated = await storage.get_order("ord-002")
        assert updated["status"] == "delivering"

    async def test_list_orders(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        await storage.set_order("ord-a", {"order_id": "ord-a", "status": "draft"})
        await storage.set_order("ord-b", {"order_id": "ord-b", "status": "approved"})

        orders = await storage.list_orders()
        assert len(orders) == 2

        draft_orders = await storage.list_orders(filters={"status": "draft"})
        assert len(draft_orders) == 1
        assert draft_orders[0]["order_id"] == "ord-a"


# ============================================================================
# Approval gate integration
# ============================================================================


class TestApprovalGateIntegration:
    """Test approval gate flow using in-memory storage."""

    async def test_request_and_approve(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        # Simulate creating an approval request
        approval = {
            "approval_id": "appr-001",
            "flow_id": "flow-001",
            "deal_id": "DEAL-001",
            "status": "pending",
            "requested_at": "2026-03-26T10:00:00Z",
            "details": {"price": 35.0, "deal_type": "PG"},
        }
        await storage.set("approval:appr-001", approval)

        # List pending approvals
        pending = await storage.get("approval:appr-001")
        assert pending is not None
        assert pending["status"] == "pending"

        # Approve
        pending["status"] = "approved"
        pending["decided_at"] = "2026-03-26T10:05:00Z"
        pending["decided_by"] = "publisher-admin"
        await storage.set("approval:appr-001", pending)

        approved = await storage.get("approval:appr-001")
        assert approved["status"] == "approved"

    async def test_request_and_reject(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        approval = {
            "approval_id": "appr-002",
            "status": "pending",
            "details": {"price": 5.0, "deal_type": "PA"},
        }
        await storage.set("approval:appr-002", approval)

        loaded = await storage.get("approval:appr-002")
        loaded["status"] = "rejected"
        loaded["rejection_reason"] = "Price too low"
        await storage.set("approval:appr-002", loaded)

        rejected = await storage.get("approval:appr-002")
        assert rejected["status"] == "rejected"
        assert rejected["rejection_reason"] == "Price too low"

    async def test_list_multiple_pending(self, in_memory_storage: InMemoryStorage):
        storage = in_memory_storage
        await storage.connect()

        for i in range(3):
            await storage.set(
                f"approval:appr-{i:03d}",
                {"approval_id": f"appr-{i:03d}", "status": "pending"},
            )

        keys = await storage.keys("approval:*")
        assert len(keys) == 3

        # Approve one
        item = await storage.get("approval:appr-001")
        item["status"] = "approved"
        await storage.set("approval:appr-001", item)

        # Verify we can filter pending ones
        all_approvals = []
        for k in await storage.keys("approval:*"):
            a = await storage.get(k)
            if a and a["status"] == "pending":
                all_approvals.append(a)
        assert len(all_approvals) == 2


# ============================================================================
# Fixture data validation
# ============================================================================


class TestFixtureData:
    """Verify fixture JSON files load correctly and have expected structure."""

    def test_freewheel_inventory_loads(self, freewheel_products):
        assert len(freewheel_products) == 5
        ctv_products = [p for p in freewheel_products if p["inventory_type"] == "ctv"]
        assert len(ctv_products) == 2
        display_products = [p for p in freewheel_products if p["inventory_type"] == "display"]
        assert len(display_products) == 1

    def test_pubmatic_response_structure(self, pubmatic_deal_response):
        assert pubmatic_deal_response["ssp_name"] == "pubmatic"
        assert pubmatic_deal_response["status"] == "active"
        assert pubmatic_deal_response["cpm"] == 15.0

    def test_ix_response_structure(self, ix_deal_response):
        assert ix_deal_response["externalDealID"] == "IX-DEAL-20260326-001"
        assert ix_deal_response["status"] == "active"
        assert ix_deal_response["floor"] == 22.5
        assert ix_deal_response["classID"] == 1

    def test_products_can_become_product_definitions(self, freewheel_products):
        """Verify fixture data can be loaded into ProductDefinition models."""
        for p in freewheel_products:
            pd = ProductDefinition(
                product_id=p["product_id"],
                name=p["name"],
                inventory_type=p["inventory_type"],
                base_cpm=p["base_cpm"],
                floor_cpm=p["floor_cpm"],
                supported_deal_types=[DealType(dt) for dt in p["supported_deal_types"]],
                supported_pricing_models=[PricingModel(pm) for pm in p["supported_pricing_models"]],
                minimum_impressions=p.get("minimum_impressions", 10000),
            )
            assert pd.product_id == p["product_id"]
            assert pd.base_cpm > 0


class TestSellerChatBooksRealDeals:
    """Seller chat creates real, stored deals.

    On main the flow replied "Deal Created Successfully" with a locally
    minted ID that was never saved (GET returned deal_not_found), priced
    from a hardcoded table ($12 x 0.9 for an agency display deal), and
    ignored the requested volume and dates.
    """

    async def _run(self, text, ctx=None):
        if ctx is None:
            ctx = BuyerContext(
                identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency"),
                is_authenticated=True,
            )
        return await TestDealRequestFlowE2E()._run_steps(text, buyer_context=ctx)

    async def test_deal_is_stored_with_requested_terms(self):
        from ad_seller.services import deal_service

        result = await self._run(
            "create a display deal for 500000 impressions from 2027-02-01 to 2027-02-28"
        )

        deal = result["deal"]
        stored = await deal_service.get_deal(deal["deal_id"])
        assert stored["terms"]["impressions"] == 500_000
        assert stored["terms"]["flight_start"] == "2027-02-01"
        assert stored["terms"]["flight_end"] == "2027-02-28"
        assert (deal["flight_start"], deal["flight_end"]) == ("2027-02-01", "2027-02-28")
        assert "500,000 impressions" in result["response"]

    async def test_price_comes_from_the_pricing_engine(self):
        from ad_seller.services import catalog_service, quote_service

        ctx = BuyerContext(
            identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency"),
            is_authenticated=True,
        )
        result = await self._run("create a display deal for 500k impressions", ctx)

        catalog = await catalog_service.get_static_product_catalog()
        product = catalog["products"][result["deal"]["product_id"]]
        expected = await quote_service.get_pricing(product.product_id, product, ctx, volume=500_000)
        assert result["deal"]["price"] == expected["final_price"]
        assert result["deal"]["price"] != 10.80  # the old hardcoded $12 x 0.9

    async def test_named_product_is_used(self):
        from ad_seller.services import catalog_service

        catalog = await catalog_service.get_static_product_catalog()
        product = next(iter(catalog["products"].values()))

        result = await self._run(f"book a deal on {product.name} for 200k impressions")

        assert result["deal"]["product_id"] == product.product_id

    async def test_pg_without_volume_explains_why(self):
        result = await self._run("create a programmatic guaranteed CTV deal")

        assert result["status"] == "failed"
        assert result["deal"] is None
        assert "impressions" in result["response"].lower()

    async def test_public_buyer_still_cannot_book(self):
        ctx = BuyerContext(identity=BuyerIdentity(), is_authenticated=False)
        result = await self._run("create a display deal for 500k impressions", ctx)
        assert result["status"] == "failed"
        assert result["deal"] is None


class TestParseRequestText:
    @pytest.mark.parametrize(
        ("text", "impressions"),
        [
            ("500000 impressions", 500_000),
            ("500,000 imps", 500_000),
            ("500k impressions", 500_000),
            ("2m", 2_000_000),
            ("1.5 million impressions", 1_500_000),
            ("a display deal", None),
            # Money is not volume.
            ("a display deal, budget $50k", None),
            ("a $ 50k display deal", None),
            ("50k budget for display", None),
            ("$50k budget, 2m impressions", 2_000_000),
        ],
    )
    def test_volume(self, text, impressions):
        assert deal_request_flow_module._parse_request_text(text)["impressions"] == impressions

    @pytest.mark.parametrize(
        ("text", "deal_type"),
        [
            ("a guaranteed deal", "PG"),
            ("a PG deal", "PG"),
            ("a private auction", "PA"),
            ("a PA deal", "PA"),
            # "pa" inside a word (campaign, package) is not a private auction
            ("a campaign package deal", "PD"),
            # "non-guaranteed" is a preferred deal, not PG.
            ("a preferred deal (non-guaranteed)", "PD"),
            ("a non guaranteed deal", "PD"),
        ],
    )
    def test_deal_type(self, text, deal_type):
        assert deal_request_flow_module._parse_request_text(text)["deal_type"] == deal_type

    def test_linear_is_not_ctv(self):
        parsed = deal_request_flow_module._parse_request_text("a linear tv deal")
        assert parsed["product_type"] == "linear_tv"

    def test_tv_is_ctv_as_before(self):
        parsed = deal_request_flow_module._parse_request_text("a TV campaign")
        assert parsed["product_type"] == "ctv"


async def test_booking_held_for_seller_approval_is_reported(monkeypatch):
    """With the seller's approval gate on, book_deal returns pending_approval and no deal_id."""
    from ad_seller.services import deal_service

    async def held(request, buyer_id=None):
        return {
            "status": "pending_approval",
            "quote_id": request.quote_id,
            "approval_id": "appr-1",
            "message": "This booking requires seller approval.",
        }

    monkeypatch.setattr(deal_service, "book_deal", held)
    ctx = BuyerContext(
        identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency"),
        is_authenticated=True,
    )
    result = await TestDealRequestFlowE2E()._run_steps(
        "create a display deal for 500k impressions", buyer_context=ctx
    )

    assert result["status"] == "pending_approval"
    assert result["deal"] is None
    assert "needs seller approval" in result["response"]
    assert "appr-1" in result["response"]


async def test_deal_type_is_labelled_readably():
    ctx = BuyerContext(
        identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency"),
        is_authenticated=True,
    )
    result = await TestDealRequestFlowE2E()._run_steps(
        "create a display deal for 500k impressions", buyer_context=ctx
    )
    assert "Preferred Deal (PD)" in result["response"]


class TestSessionBuyerIsVerified:
    """A session books real deals, so its buyer is verified like POST /api/v1/deals."""

    async def _session_context(self, monkeypatch, api_key_record, **body):
        from ad_seller.interfaces.api import deps
        from ad_seller.interfaces.api.routers import sessions
        from ad_seller.interfaces.api.schemas import CreateSessionRequest
        from ad_seller.services import session_service

        captured = {}

        async def fake_create_session(buyer_context, owner_key_id=None):
            captured["context"] = buyer_context
            return {"session_id": "s-1"}

        async def no_registry(agent_url):
            return None, None

        monkeypatch.setattr(session_service, "create_session", fake_create_session)
        monkeypatch.setattr(deps, "_resolve_and_enforce_agent", no_registry)
        await sessions.create_session(CreateSessionRequest(**body), api_key_record=api_key_record)
        return captured["context"]

    async def test_claimed_identity_without_a_key_is_public_and_cannot_book(self, monkeypatch):
        ctx = await self._session_context(monkeypatch, None, agency_id="ag-claimed")
        assert ctx.effective_tier == AccessTier.PUBLIC
        # Not filed under the claimed buyer: the session is indexed by pricing key.
        assert ctx.identity.agency_id is None
        assert "ag-claimed" not in ctx.get_pricing_key()

        result = await TestDealRequestFlowE2E()._run_steps(
            "create a display deal for 500k impressions", buyer_context=ctx
        )
        assert result["status"] == "failed"
        assert result["deal"] is None

    async def test_seller_issued_key_keeps_its_tier(self, monkeypatch):
        from types import SimpleNamespace

        record = SimpleNamespace(
            identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency")
        )
        ctx = await self._session_context(monkeypatch, record)
        assert ctx.effective_tier == AccessTier.AGENCY


# ============================================================================
# Chat requests that can't be read safely are asked about, never guessed
# ============================================================================

_AGENCY = BuyerContext(
    identity=BuyerIdentity(agency_id="ag-001", agency_name="Test Agency"),
    is_authenticated=True,
)


class TestChatRequestParsing:
    @pytest.mark.parametrize(
        "text, impressions",
        [
            ("500k impressions", 500_000),
            ("500 k impressions", 500_000),
            ("1,500,000 impressions", 1_500_000),
            ("1500000 impressions", 1_500_000),
            ("1.5 million impressions", 1_500_000),
            ("2m", 2_000_000),
            ("$50k budget, 2m", 2_000_000),
            # Space thousands groups.
            ("12 500 impressions", 12_500),
            ("2 500 000 impressions", 2_500_000),
            ("from 2027-03-31 100 000 impressions", 100_000),  # not 31,100,000
        ],
    )
    def test_volume(self, text, impressions):
        parsed = deal_request_flow_module._parse_request_text(f"display {text}")
        assert parsed["impressions"] == impressions

    @pytest.mark.parametrize(
        "text",
        [
            "1,5 million impressions",  # decimal comma: 1.5M or 15M?
            "1.000.000 impressions",  # dotted thousands
            "1e6 impressions",
            "-500 impressions",
            "1.5 impressions",
            "12 500k impressions",  # 12,500,000 or 12 x 500k?
        ],
    )
    def test_ambiguous_volume_is_asked_about(self, text):
        with pytest.raises(deal_request_flow_module.RequestParseError, match="volume"):
            deal_request_flow_module._parse_request_text(f"display {text}")

    @pytest.mark.parametrize(
        "text",
        [
            "display from 01/02/2027",
            "display for 2025-01",
            "display march 5 to march 30",
            "display 500k impressions in March 2027",
            "display 500k impressions in june",
            "display 500k impressions for Q1 2027",
        ],
    )
    def test_non_iso_dates_are_asked_about(self, text):
        with pytest.raises(deal_request_flow_module.RequestParseError, match="YYYY-MM-DD"):
            deal_request_flow_module._parse_request_text(text)

    @pytest.mark.parametrize(
        "text",
        [
            "you may 10k impressions display",
            "market 5 display",
            "display for marketing 500k impressions",
        ],
    )
    def test_ordinary_words_are_not_dates(self, text):
        deal_request_flow_module._parse_request_text(text)

    @pytest.mark.parametrize(
        "text, product_type",
        [
            ("a dooh deal", "dooh"),
            ("digital out-of-home", "dooh"),
            ("a display deal", "display"),
            ("an audio deal", None),
            ("a deal for 100k impressions", None),
        ],
    )
    def test_product_type(self, text, product_type):
        parsed = deal_request_flow_module._parse_request_text(text)
        assert parsed["product_type"] == product_type

    @pytest.mark.parametrize(
        "text",
        [
            "book quote qt-abcdef12",
            "Book quote `qt-abcdef12`.",
            "please confirm the quote qt-abcdef12",
        ],
    )
    def test_book_quote_message_books_that_quote(self, text):
        assert deal_request_flow_module._parse_request_text(text)["quote_id"] == "qt-abcdef12"

    def test_quote_id_mentioned_in_a_request_is_not_a_book_quote(self):
        parsed = deal_request_flow_module._parse_request_text(
            "book display 500k impressions, see qt-abcdef12 for reference"
        )
        assert "quote_id" not in parsed
        assert parsed["impressions"] == 500_000

    def test_pa_in_ordinary_text_is_not_a_private_auction(self):
        parsed = deal_request_flow_module._parse_request_text(
            "our Pittsburgh, PA campaign wants display"
        )
        assert parsed["deal_type"] == "PD"


class TestChatRequestOutcomes:
    async def test_unknown_channel_books_nothing(self):
        result = await TestDealRequestFlowE2E()._run_steps(
            "book an audio deal for 100k impressions", buyer_context=_AGENCY
        )
        assert result["status"] == "failed"
        assert result["deal"] is None
        assert "couldn't tell which inventory" in result["response"]
        assert "display" in result["response"]

    async def test_dooh_reaches_the_dooh_product_not_display(self):
        # The default DOOH product has no CPM, so it is unpriceable on every
        # path (REST /pricing included): chat says so instead of booking display.
        result = await TestDealRequestFlowE2E()._run_steps(
            "book a dooh deal for 100k impressions", buyer_context=_AGENCY
        )
        assert result["deal"] is None
        assert "Digital Out-of-Home" in result["response"]
        assert "Display" not in result["response"]

    @pytest.mark.parametrize(
        "text",
        [
            "book a linear tv deal for 500k impressions from 2027-02-01 to 2027-02-28",
            "book NBC Primetime :30 for 500k impressions",
            "what's the price for broadcast inventory",
        ],
    )
    async def test_linear_tv_is_refused_not_booked_as_cpm(self, text, monkeypatch):
        from ad_seller.services import quote_service

        async def no_quote(*a, **k):
            raise AssertionError("chat must not quote linear TV")

        monkeypatch.setattr(quote_service, "create_quote", no_quote)
        result = await TestDealRequestFlowE2E()._run_steps(text, buyer_context=_AGENCY)
        assert result["status"] == "failed"
        assert result["deal"] is None
        assert "daypart" in result["response"] and "API" in result["response"]

    async def test_linear_tv_is_not_offered(self):
        result = await TestDealRequestFlowE2E()._run_steps(
            "book an audio deal for 100k impressions", buyer_context=_AGENCY
        )
        assert "We sell:" in result["response"]
        assert "linear" not in result["response"]

    async def test_mentioned_quote_id_doesnt_book_that_quote(self):
        quote = await TestBookingAQuoteFromChat()._quote_for(_AGENCY)
        result = await TestDealRequestFlowE2E()._run_steps(
            f"book a display deal for 200k impressions, see {quote['quote_id']} for reference",
            buyer_context=_AGENCY,
        )
        assert result["deal"] is not None
        from ad_seller.services import deal_service

        stored = await deal_service.get_deal(result["deal"]["deal_id"])
        assert stored["quote_id"] != quote["quote_id"]
        assert stored["terms"]["impressions"] == 200_000

    @pytest.mark.parametrize("volume", ["1,5 million", "1.000.000", "1e6", "-500"])
    async def test_ambiguous_volume_is_a_reply_not_an_error(self, volume):
        result = await TestDealRequestFlowE2E()._run_steps(
            f"book a display deal for {volume} impressions", buyer_context=_AGENCY
        )
        assert result["status"] == "failed"
        assert result["deal"] is None
        assert "couldn't read the volume" in result["response"]


class TestBookingAQuoteFromChat:
    """After a held booking is approved, the buyer books that quote from chat."""

    async def _quote_for(self, ctx):
        from types import SimpleNamespace

        from ad_seller.services import catalog_service, quote_service

        catalog = await catalog_service.get_static_product_catalog()
        product_id = next(
            pid for pid, p in catalog["products"].items() if p.inventory_type == "display"
        )
        return await quote_service.create_quote(
            SimpleNamespace(
                product_id=product_id,
                deal_type="PD",
                impressions=500_000,
                flight_start=None,
                flight_end=None,
                target_cpm=None,
                buyer_identity=None,
            ),
            ctx,
            catalog,
        )

    async def test_held_reply_says_how_to_book(self, monkeypatch):
        from ad_seller.services import deal_service

        async def held(request, buyer_id=None):
            return {"status": "pending_approval", "quote_id": request.quote_id}

        monkeypatch.setattr(deal_service, "book_deal", held)
        result = await TestDealRequestFlowE2E()._run_steps(
            "create a display deal for 500k impressions", buyer_context=_AGENCY
        )
        assert "reply `book quote qt-" in result["response"]

    async def test_own_quote_is_booked(self):
        quote = await self._quote_for(_AGENCY)
        result = await TestDealRequestFlowE2E()._run_steps(
            f"book quote {quote['quote_id']}", buyer_context=_AGENCY
        )
        assert result["deal"] is not None
        assert result["deal"]["price"] == quote["pricing"]["final_cpm"]

        from ad_seller.services import deal_service

        stored = await deal_service.get_deal(result["deal"]["deal_id"])
        assert stored["quote_id"] == quote["quote_id"]
        assert stored["terms"]["impressions"] == 500_000

    async def test_another_buyers_quote_is_refused(self):
        quote = await self._quote_for(_AGENCY)
        other = BuyerContext(
            identity=BuyerIdentity(agency_id="ag-other", agency_name="Other Agency"),
            is_authenticated=True,
        )
        result = await TestDealRequestFlowE2E()._run_steps(
            f"book quote {quote['quote_id']}", buyer_context=other
        )
        assert result["deal"] is None
        assert "wasn't issued to you" in result["response"]

    async def test_a_booked_quote_is_not_booked_twice(self):
        quote = await self._quote_for(_AGENCY)
        text = f"book quote {quote['quote_id']}"
        first = await TestDealRequestFlowE2E()._run_steps(text, buyer_context=_AGENCY)
        second = await TestDealRequestFlowE2E()._run_steps(text, buyer_context=_AGENCY)
        assert first["deal"] is not None
        assert second["deal"] is None
        assert "couldn't be created" in second["response"]


class TestChatDealHasAnOwner:
    """A deal booked with an API key belongs to that buyer, as it does over REST."""

    @staticmethod
    def _key(key_id="key-1", **identity):
        from unittest.mock import MagicMock

        from ad_seller.models.api_key import ApiKeyRole

        return MagicMock(identity=BuyerIdentity(**identity), role=ApiKeyRole.BUYER, key_id=key_id)

    @staticmethod
    async def _call(method, path, record, body=None):
        import httpx

        from ad_seller.interfaces.api.main import _get_optional_api_key_record, app

        app.dependency_overrides[_get_optional_api_key_record] = lambda: record
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                return await c.request(method, path, json=body)
        finally:
            app.dependency_overrides.clear()

    async def _book(self, record, text="book a display deal for 500k impressions"):
        from ad_seller.services import deal_service, session_service

        session = (await self._call("POST", "/sessions", record, {})).json()["session_id"]
        reply = await self._call("POST", f"/sessions/{session}/messages", record, {"message": text})
        assert reply.status_code == 200, reply.text
        stored = await session_service.get_session_record(session)
        return await deal_service.get_deal(stored["negotiation"]["active_deal_ids"][0])

    async def test_owner_is_the_keys_full_identity(self):
        deal = await self._book(self._key(agency_id="ag-1", advertiser_id="adv-1"))
        assert deal["buyer_id"] == "agency:ag-1|advertiser:adv-1"

    async def test_only_the_booking_buyer_can_cancel(self):
        owner = self._key(agency_id="ag-1", advertiser_id="adv-1")
        other = self._key("key-2", agency_id="ag-2", advertiser_id="adv-1")
        deal = await self._book(owner)
        path = f"/api/v1/deals/{deal['deal_id']}/cancel"
        body = {"cancel_pct": 1.0, "reason": "Campaign pulled"}

        assert (await self._call("POST", path, other, body)).status_code == 403
        cancelled = await self._call("POST", path, owner, body)
        assert cancelled.status_code == 200, cancelled.text

    @pytest.mark.parametrize("method", ["a2a", None])
    async def test_identity_without_a_key_records_no_owner(self, method):
        from ad_seller.services import deal_service

        ctx = BuyerContext(
            identity=BuyerIdentity(agency_id="ag-1", agency_name="Test Agency"),
            is_authenticated=True,
            authentication_method=method,
        )
        result = await TestDealRequestFlowE2E()._run_steps(
            "create a display deal for 500k impressions", buyer_context=ctx
        )
        stored = await deal_service.get_deal(result["deal"]["deal_id"])
        assert stored.get("buyer_id") is None
