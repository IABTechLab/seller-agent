"""Deals, exports and the Deals API push carry the right currency (issue #146 follow-up).

New deals are priced in the seller currency. A stored deal keeps the
currency it was booked in; records from before deals carried a currency
are USD.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.config import get_settings  # noqa: E402
from ad_seller.engines.negotiation_engine import NegotiationEngine  # noqa: E402
from ad_seller.interfaces.api import deps as api_deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from ad_seller.models.curator import CuratorFee  # noqa: E402
from ad_seller.services import deal_service  # noqa: E402
from ad_seller.services.deals_api import DealsAPIService  # noqa: E402
from tests.unit.test_curated_deal import _catalog as _curated_catalog  # noqa: E402
from tests.unit.test_curated_deal import _curated_request  # noqa: E402
from tests.unit.test_curated_deal import _make_product as _curated_product  # noqa: E402
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402

GBP_TEMPLATE = {
    "deal_id": "D-TPL",
    "deal_type": "PG",
    "status": "confirmed",
    "actual_price_cpm": 16.5,
    "currency": "GBP",
    "impressions": 1_000_000,
}
GBP_QUOTE = {
    "deal_id": "D-QTE",
    "deal_type": "PD",
    "status": "proposed",
    "pricing": {"final_cpm": 9.25, "currency": "GBP"},
}
LEGACY = {"deal_id": "D-OLD", "deal_type": "PA", "status": "confirmed", "actual_price_cpm": 7.0}


@pytest.fixture
def gbp_seller(monkeypatch):
    monkeypatch.setenv("DEFAULT_CURRENCY", "GBP")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def usd_seller(monkeypatch):
    monkeypatch.setenv("DEFAULT_CURRENCY", "USD")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(side_effect=lambda did, d: store.__setitem__(f"deal:{did}", d))
    storage.list_deals = AsyncMock(
        side_effect=lambda: [v for k, v in store.items() if k.startswith("deal:")]
    )
    storage._store = store
    return storage


@pytest.fixture
def client():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: SimpleNamespace(
        identity=BuyerIdentity()
    )
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


def _store(mock_storage, *deals):
    for deal in deals:
        mock_storage._store[f"deal:{deal['deal_id']}"] = dict(deal)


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


# =============================================================================
# Stored currency
# =============================================================================


class TestStoredDealCurrency:
    @pytest.mark.parametrize(
        ("deal", "expected"),
        [
            (GBP_TEMPLATE, "GBP"),
            (GBP_QUOTE, "GBP"),
            (LEGACY, "USD"),
            ({"currency": None, "pricing": {"currency": "JPY"}}, "JPY"),
            ({"pricing": "not-a-dict"}, "USD"),
        ],
    )
    def test_currency_read_from_whichever_field_holds_it(self, deal, expected):
        assert deal_service._stored_deal_currency(deal) == expected


# =============================================================================
# New deals
# =============================================================================


class TestNewDeals:
    async def test_template_deal_is_in_seller_currency(self, gbp_seller, client, mock_storage):
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())),
        ):
            resp = await client.post(
                "/api/v1/deals/from-template",
                json={
                    "deal_type": "PD",
                    "product_id": "ctv-premium-sports",
                    "impressions": 1_000_000,
                },
            )
        assert resp.status_code == 201, resp.text
        assert resp.json()["currency"] == "GBP"
        assert mock_storage._store[f"deal:{resp.json()['deal_id']}"]["currency"] == "GBP"

    async def test_template_below_floor_message_uses_seller_currency(
        self, gbp_seller, client, mock_storage
    ):
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())),
        ):
            resp = await client.post(
                "/api/v1/deals/from-template",
                json={"deal_type": "PD", "product_id": "ctv-premium-sports", "max_cpm": 0.5},
            )
        assert resp.status_code == 422
        message = resp.json()["detail"]["message"]
        assert "0.50 GBP" in message and "$" not in message

    async def test_curated_deal_is_in_seller_currency(self, gbp_seller, mock_storage):
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
        ):
            result = await deal_service.create_curated_deal(
                _curated_request(product_id="ctv-premium-sports"),
                _curated_catalog(_curated_product()),
            )
        assert result["pricing"]["currency"] == "GBP"
        assert mock_storage._store[f"deal:{result['deal_id']}"]["currency"] == "GBP"

    def test_curator_fee_defaults_to_seller_currency(self, gbp_seller):
        assert CuratorFee().currency == "GBP"


# =============================================================================
# Migration
# =============================================================================


class TestMigratedDeals:
    async def _migrate(self, mock_storage, old, **overrides):
        _store(mock_storage, {**old, "product_id": "ctv-premium-sports"})
        catalog = _curated_catalog(_curated_product(floor_cpm=5.0))
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
            patch.object(deal_service, "_seller_cpm", AsyncMock(return_value=11.0)),
        ):
            result = await deal_service.migrate_deal(
                old["deal_id"], _migrate_request(**overrides), catalog
            )
        return result["new_deal"]

    @pytest.mark.parametrize(
        ("old", "expected"),
        [(GBP_TEMPLATE, "GBP"), (GBP_QUOTE, "GBP"), (LEGACY, "USD")],
    )
    async def test_inherited_price_keeps_the_old_currency(
        self, gbp_seller, mock_storage, old, expected
    ):
        new_deal = await self._migrate(mock_storage, old)
        assert new_deal["migration_pricing"]["basis"] == "carried_over"
        assert new_deal["currency"] == expected

    async def test_repriced_replacement_is_in_the_seller_currency(self, gbp_seller, mock_storage):
        new_deal = await self._migrate(mock_storage, LEGACY, impressions=2_000_000)
        assert new_deal["migration_pricing"]["basis"] == "repriced"
        assert (new_deal["actual_price_cpm"], new_deal["currency"]) == (11.0, "GBP")


# =============================================================================
# DSP exports
# =============================================================================


class TestExports:
    async def _export(self, mock_storage, fmt):
        _store(mock_storage, GBP_TEMPLATE, GBP_QUOTE, LEGACY)
        with patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)):
            return await deal_service.export_deals(format=fmt)

    @pytest.mark.parametrize(
        ("fmt", "id_key", "currency_of"),
        [
            ("ttd", "DealId", lambda d: d["Currency"]),
            ("dv360", "dealId", lambda d: d["fixedCpm"]["currencyCode"]),
            ("amazon", "dealId", lambda d: d["priceCurrency"]),
            ("xandr", "id", lambda d: d["currency"]),
        ],
    )
    async def test_each_deal_is_labelled_with_its_own_currency(
        self, gbp_seller, mock_storage, fmt, id_key, currency_of
    ):
        exported = await self._export(mock_storage, fmt)
        currencies = {d[id_key]: currency_of(d) for d in exported["deals"]}
        assert currencies == {"D-TPL": "GBP", "D-QTE": "GBP", "D-OLD": "USD"}

    async def test_dv360_money_keeps_currency_and_fraction(self, gbp_seller, mock_storage):
        exported = await self._export(mock_storage, "dv360")
        money = {d["dealId"]: d["fixedCpm"] for d in exported["deals"]}
        assert money["D-QTE"] == {"currencyCode": "GBP", "units": "9", "nanos": 250_000_000}


# =============================================================================
# IAB Deals API push
# =============================================================================


class TestDealsApiPush:
    def test_build_deal_object_uses_given_currency(self, gbp_seller):
        deal = DealsAPIService().build_deal_object("D-1", "PD", 10.0, currency="JPY")
        assert (deal.currency, deal.openrtb_params["bidfloorcur"]) == ("JPY", "JPY")

    def test_build_deal_object_defaults_to_seller_currency(self, gbp_seller):
        deal = DealsAPIService().build_deal_object("D-1", "PD", 10.0)
        assert (deal.currency, deal.openrtb_params["bidfloorcur"]) == ("GBP", "GBP")

    @pytest.mark.parametrize(
        ("stored", "price", "expected"),
        [(LEGACY, None, "USD"), (GBP_QUOTE, None, "GBP"), (LEGACY, 12.0, "GBP")],
    )
    async def test_push_uses_stored_currency_unless_price_given(
        self, gbp_seller, mock_storage, stored, price, expected
    ):
        _store(mock_storage, stored)
        request = SimpleNamespace(
            deal_id=stored["deal_id"],
            buyer_urls=["http://buyer.example/deals"],
            buyer_api_keys=None,
            deal_type=None,
            price=price,
            name=None,
            impressions=None,
            flight_start=None,
            flight_end=None,
            buyer_seat_ids=None,
        )
        captured = {}

        async def _capture(_service, deal_obj, configs):
            captured["deal"] = deal_obj
            return []

        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch.object(DealsAPIService, "push_deal_to_multiple_buyers", _capture),
        ):
            await deal_service.push_deal_to_buyers(request)
        deal = captured["deal"]
        assert (deal.currency, deal.openrtb_params["bidfloorcur"]) == (expected, expected)

    @pytest.mark.parametrize("price", [None, 12.0])
    async def test_push_without_stored_deal_uses_seller_currency(
        self, gbp_seller, mock_storage, price
    ):
        request = SimpleNamespace(
            deal_id="DEMO-UNSTORED",
            buyer_urls=["http://buyer.example/deals"],
            buyer_api_keys=None,
            deal_type=None,
            price=price,
            name=None,
            impressions=None,
            flight_start=None,
            flight_end=None,
            buyer_seat_ids=None,
        )
        captured = {}

        async def _capture(_service, deal_obj, configs):
            captured["deal"] = deal_obj
            return []

        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch.object(DealsAPIService, "push_deal_to_multiple_buyers", _capture),
        ):
            await deal_service.push_deal_to_buyers(request)
        deal = captured["deal"]
        assert (deal.currency, deal.openrtb_params["bidfloorcur"]) == ("GBP", "GBP")


# =============================================================================
# Price text
# =============================================================================


class TestPriceText:
    def _round(self, buyer_price):
        from ad_seller.engines.pricing_rules_engine import PricingRulesEngine
        from ad_seller.engines.yield_optimizer import YieldOptimizer
        from ad_seller.models.pricing_tiers import TieredPricingConfig

        pricing = PricingRulesEngine(config=TieredPricingConfig(seller_organization_id="s"))
        engine = NegotiationEngine(pricing, MagicMock(spec=YieldOptimizer))
        history = engine.start_negotiation(
            proposal_id="p-1",
            product_id="prod-1",
            buyer_context=None,
            base_price=20.0,
            floor_price=15.0,
        )
        return engine.evaluate_buyer_offer(history, buyer_price=buyer_price)

    def test_negotiation_text_uses_seller_currency(self, gbp_seller):
        negotiation_round = self._round(10.0)
        text = negotiation_round.buyer_rationale + " " + negotiation_round.rationale
        assert "GBP" in text and "$" not in text

    def test_usd_text_is_unchanged(self, usd_seller):
        negotiation_round = self._round(10.0)
        text = negotiation_round.buyer_rationale + " " + negotiation_round.rationale
        assert "$" in text and "USD" not in text


class TestCrewToolFloorText:
    def _rejection(self):
        import json

        from ad_seller.interfaces.agentcore.crew_tools import CreateDealTool

        chat = SimpleNamespace(
            _products={
                "prod_001": SimpleNamespace(
                    name="Display", base_cpm=40.0, floor_cpm=30.0, inventory_type="display"
                )
            }
        )
        runtime = SimpleNamespace(_chat=chat, _get_chat=None)
        with patch.dict(sys.modules, {"ad_seller.interfaces.agentcore.http_main": runtime}):
            result = CreateDealTool._create_deal_direct("prod_001", "PD", 5.0, 0)

        body = json.loads(result)
        assert body["error"] == "price_below_floor"
        return body["message"]

    def test_floor_rejection_uses_seller_currency(self, gbp_seller):
        message = self._rejection()
        assert message.startswith("Offered 5.00 GBP CPM")
        assert "$" not in message

    def test_usd_floor_rejection_is_unchanged(self, usd_seller):
        assert self._rejection().startswith("Offered $5.00 CPM")

    def _booking_log(self, caplog):
        from ad_seller.interfaces.agentcore.crew_tools import CreateDealTool

        chat = SimpleNamespace(
            _products={
                "prod_001": SimpleNamespace(
                    name="Display", base_cpm=40.0, floor_cpm=30.0, inventory_type="display"
                )
            }
        )
        runtime = SimpleNamespace(_chat=chat, _get_chat=None)
        with (
            patch.dict(sys.modules, {"ad_seller.interfaces.agentcore.http_main": runtime}),
            caplog.at_level("INFO", logger="ad_seller.interfaces.agentcore.crew_tools"),
        ):
            CreateDealTool._create_deal_direct("prod_001", "PD", 32.5, 0)
        return next(r.getMessage() for r in caplog.records if "created directly" in r.getMessage())

    def test_booking_log_uses_seller_currency(self, gbp_seller, caplog):
        message = self._booking_log(caplog)
        assert message.endswith("at 32.50 GBP CPM")
        assert "$" not in message

    def test_usd_booking_log_is_unchanged(self, usd_seller, caplog):
        assert self._booking_log(caplog).endswith("at $32.50 CPM")
