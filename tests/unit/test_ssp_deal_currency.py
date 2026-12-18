"""Quote bookings and SSP distribution carry the deal's currency (issue #146 follow-up).

A quote booking's OpenRTB ``bidfloorcur`` is the quote's currency. A deal sent
to an SSP keeps its stored currency unless a new price is given, which is in
the seller currency, and the activation flow sends its deal's own currency.
"""

import importlib
import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import ASGITransport

from ad_seller.clients.deals_api_mcp_client import DealsAPIMCPClient
from ad_seller.clients.ssp_base import SSPDealCreateRequest, SSPDealStatus, SSPType
from ad_seller.clients.ssp_mcp_client import MCPSSPClient
from ad_seller.clients.ssp_rest_client import RESTSSPClient
from ad_seller.config import get_settings
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app
from ad_seller.models.buyer_identity import BuyerIdentity
from ad_seller.models.core import DealType, PricingModel
from ad_seller.models.flow_state import DealOutput
from ad_seller.services import deal_service

GBP_QUOTE_DEAL = {
    "deal_id": "D-QTE",
    "deal_type": "PD",
    "status": "proposed",
    "pricing": {"final_cpm": 13.5, "currency": "GBP"},
}
GBP_TEMPLATE_DEAL = {
    "deal_id": "D-TPL",
    "deal_type": "PG",
    "status": "confirmed",
    "actual_price_cpm": 16.5,
    "currency": "GBP",
}
LEGACY_DEAL = {
    "deal_id": "D-OLD",
    "deal_type": "PA",
    "status": "confirmed",
    "actual_price_cpm": 7.0,
}


def _seller(monkeypatch, code):
    monkeypatch.setenv("DEFAULT_CURRENCY", code)
    get_settings.cache_clear()


@pytest.fixture
def gbp_seller(monkeypatch):
    _seller(monkeypatch, "GBP")
    yield
    get_settings.cache_clear()


@pytest.fixture
def usd_seller(monkeypatch):
    _seller(monkeypatch, "USD")
    yield
    get_settings.cache_clear()


@pytest.fixture
def jpy_seller(monkeypatch):
    _seller(monkeypatch, "JPY")
    yield
    get_settings.cache_clear()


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
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(side_effect=lambda did, d: store.__setitem__(f"deal:{did}", d))
    storage.list_deals = AsyncMock(
        side_effect=lambda: [v for k, v in store.items() if k.startswith("deal:")]
    )
    storage._store = store
    return storage


def _store(mock_storage, *deals):
    for deal in deals:
        mock_storage._store[f"deal:{deal['deal_id']}"] = dict(deal)


# =============================================================================
# Quote booking: OpenRTB bidfloorcur
# =============================================================================


def _quote(currency, deal_type="PD", final_cpm=28.26):
    return {
        "quote_id": "qt-cur123456",
        "status": "available",
        "deal_type": deal_type,
        "product": {
            "product_id": "ctv-premium-sports",
            "name": "Premium CTV - Sports",
            "inventory_type": "ctv",
        },
        "pricing": {
            "base_cpm": 35.0,
            "tier_discount_pct": 15.0,
            "volume_discount_pct": 5.0,
            "final_cpm": final_cpm,
            "currency": currency,
            "pricing_model": "cpm",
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


@pytest.fixture
def buyer_client():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: MagicMock(
        identity=BuyerIdentity(
            seat_id="seat-test-1", agency_id="agency-test-1", advertiser_id="adv-test-1"
        )
    )
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


class TestQuoteBookingFloorCurrency:
    async def _book(self, buyer_client, mock_storage, quote):
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await buyer_client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-cur", "quote_id": quote["quote_id"]},
            )
        assert resp.status_code == 200, resp.text
        deal_id = resp.json()["deal"]["deal_id"]
        return resp.json()["deal"], mock_storage._store[f"deal:{deal_id}"]

    @pytest.mark.parametrize("deal_type", ["PD", "PA", "PG"])
    async def test_gbp_quote_books_a_gbp_floor(
        self, gbp_seller, buyer_client, mock_storage, deal_type
    ):
        wire, stored = await self._book(buyer_client, mock_storage, _quote("GBP", deal_type))
        assert stored["openrtb_params"]["bidfloorcur"] == "GBP"
        assert stored["pricing"]["currency"] == "GBP"
        assert wire["openrtb_params"]["bidfloor"]["currency"] == "GBP"

    async def test_usd_quote_still_books_a_usd_floor(self, usd_seller, buyer_client, mock_storage):
        wire, stored = await self._book(buyer_client, mock_storage, _quote("USD"))
        assert stored["openrtb_params"]["bidfloorcur"] == "USD"
        assert wire["openrtb_params"]["bidfloor"] == {
            "amount_micros": 28_260_000,
            "currency": "USD",
        }

    async def test_quote_without_stored_currency_floor_matches_pricing(
        self, gbp_seller, buyer_client, mock_storage
    ):
        quote = _quote("GBP")
        del quote["pricing"]["currency"]
        _, stored = await self._book(buyer_client, mock_storage, quote)
        assert stored["openrtb_params"]["bidfloorcur"] == stored["pricing"]["currency"] == "GBP"

    async def test_zero_decimal_currency_floor(self, jpy_seller, buyer_client, mock_storage):
        wire, stored = await self._book(buyer_client, mock_storage, _quote("JPY", final_cpm=1500))
        assert (stored["openrtb_params"]["bidfloorcur"], stored["openrtb_params"]["bidfloor"]) == (
            "JPY",
            1500,
        )


# =============================================================================
# SSP create request default
# =============================================================================


class TestSSPCreateRequestCurrency:
    def test_defaults_to_seller_currency(self, gbp_seller):
        assert SSPDealCreateRequest(cpm=1.0).currency == "GBP"

    def test_usd_seller_default_is_unchanged(self, usd_seller):
        assert SSPDealCreateRequest(cpm=1.0).currency == "USD"

    def test_explicit_currency_is_kept(self, gbp_seller):
        assert SSPDealCreateRequest(cpm=1.0, currency="EUR").currency == "EUR"


# =============================================================================
# deal_service.distribute_deal_via_ssp (REST and MCP)
# =============================================================================


def _distribute_request(deal_id, cpm=None):
    return SimpleNamespace(
        deal_id=deal_id,
        deal_type="PMP",
        name="n",
        advertiser=None,
        cpm=cpm,
        buyer_seat_ids=None,
        account_id=None,
        start_date=None,
        end_date=None,
        targeting=None,
        ssp_name=None,
        inventory_type=None,
    )


def _capturing_sync_client():
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.create_deal = AsyncMock(
        return_value=SimpleNamespace(
            deal_id="ssp-1",
            external_deal_id="D",
            status=SSPDealStatus.CREATED,
            model_dump=lambda **_: {"deal_id": "ssp-1"},
        )
    )
    client.provider = SimpleNamespace(value="iab_deals_api")
    client.provider_name = "IAB Deals API"
    return client


async def _distribute(mock_storage, request):
    client = _capturing_sync_client()
    ssp_registry = MagicMock()
    ssp_registry.list_ssps.return_value = []
    sync_registry = MagicMock()
    sync_registry.get_default.return_value = client
    with (
        patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=ssp_registry),
        patch(
            "ad_seller.clients.deal_sync_factory.build_deal_sync_registry",
            return_value=sync_registry,
        ),
        patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
    ):
        await deal_service.distribute_deal_via_ssp(request)
    assert client.create_deal.await_count == 1
    return client.create_deal.call_args.args[0]


class TestDistributeCurrency:
    @pytest.mark.parametrize(
        ("stored", "cpm", "expected"),
        [
            (GBP_QUOTE_DEAL, None, "GBP"),
            (GBP_TEMPLATE_DEAL, None, "GBP"),
            (LEGACY_DEAL, None, "USD"),
            (LEGACY_DEAL, 13.5, "GBP"),
            (GBP_QUOTE_DEAL, 13.5, "GBP"),
        ],
    )
    async def test_stored_currency_unless_cpm_given(
        self, gbp_seller, mock_storage, stored, cpm, expected
    ):
        _store(mock_storage, stored)
        sent = await _distribute(mock_storage, _distribute_request(stored["deal_id"], cpm))
        assert (sent.cpm, sent.currency) == (cpm, expected)

    @pytest.mark.parametrize("cpm", [None, 13.5])
    async def test_no_stored_deal_uses_seller_currency(self, gbp_seller, mock_storage, cpm):
        sent = await _distribute(mock_storage, _distribute_request("D-NONE", cpm))
        assert sent.currency == "GBP"

    async def test_usd_seller_is_unchanged(self, usd_seller, mock_storage):
        sent = await _distribute(mock_storage, _distribute_request("D-NONE", 13.5))
        assert sent.currency == "USD"

    async def test_mcp_tool_sends_the_stored_currency(self, usd_seller, mock_storage):
        from ad_seller.interfaces import mcp_server

        _store(mock_storage, GBP_QUOTE_DEAL)
        with patch.object(mcp_server, "_deny_unless_operator", AsyncMock(return_value=None)):
            client = _capturing_sync_client()
            sync_registry = MagicMock()
            sync_registry.get_default.return_value = client
            ssp_registry = MagicMock()
            ssp_registry.list_ssps.return_value = []
            with (
                patch(
                    "ad_seller.clients.ssp_factory.build_ssp_registry", return_value=ssp_registry
                ),
                patch(
                    "ad_seller.clients.deal_sync_factory.build_deal_sync_registry",
                    return_value=sync_registry,
                ),
                patch(
                    "ad_seller.storage.factory.get_storage",
                    AsyncMock(return_value=mock_storage),
                ),
            ):
                await mcp_server.distribute_deal_via_ssp(deal_id="D-QTE")
        assert client.create_deal.call_args.args[0].currency == "GBP"

    async def test_mcp_tool_still_denies_non_operators(self, gbp_seller, mock_storage):
        from ad_seller.interfaces import mcp_server

        denial = json.dumps({"error": "operator_key_required"})
        with (
            patch.object(mcp_server, "_deny_unless_operator", AsyncMock(return_value=denial)),
            patch.object(deal_service, "distribute_deal_via_ssp", AsyncMock()) as distribute,
        ):
            result = await mcp_server.distribute_deal_via_ssp(deal_id="D-QTE", cpm=13.5)
        assert json.loads(result)["error"] == "operator_key_required"
        distribute.assert_not_awaited()


# =============================================================================
# Connectors forward the request currency
# =============================================================================


class TestConnectorsForwardCurrency:
    async def test_deals_api_mcp_client_sends_it(self, gbp_seller):
        client = DealsAPIMCPClient(mcp_url="http://localhost:3100/mcp", seller_origin="s.example")
        client._mcp_client = MagicMock()
        client._mcp_client.call_tool = AsyncMock(return_value={"id": "x", "dealId": "D"})
        await client.create_deal(SSPDealCreateRequest(cpm=13.5, external_deal_id="D"))
        _, args = client._mcp_client.call_tool.call_args.args
        assert (args["dealFloor"], args["currency"]) == (13.5, "GBP")

    async def test_rest_client_body_carries_it(self, gbp_seller):
        client = RESTSSPClient(ssp_type=SSPType.CUSTOM, base_url="http://ssp.example")
        response = MagicMock()
        response.json.return_value = {"deal_id": "ssp-1"}
        client._http = MagicMock()
        client._http.post = AsyncMock(return_value=response)
        await client.create_deal(SSPDealCreateRequest(cpm=13.5))
        assert client._http.post.call_args.kwargs["json"]["currency"] == "GBP"

    @pytest.mark.parametrize(
        ("currency", "text"),
        [("GBP", "with a 13.5 GBP CPM"), ("USD", "with a $13.5 CPM")],
    )
    async def test_mcp_ssp_prompt_names_it(self, usd_seller, currency, text):
        client = MCPSSPClient(mcp_url="http://ssp.example/mcp")
        client._mcp_client = MagicMock()
        client._mcp_client.call_tool = AsyncMock(return_value={})
        client._parse_deal_response = MagicMock()
        await client.create_deal(SSPDealCreateRequest(cpm=13.5, currency=currency))
        _, args = client._mcp_client.call_tool.call_args.args
        assert text in args["query"]
        assert "$" not in args["query"] or currency == "USD"


# =============================================================================
# Execution activation flow
# =============================================================================


@pytest.fixture
def activation_flow_module():
    name = "ad_seller.flows.execution_activation_flow"
    saved = sys.modules.pop(name, None)
    try:
        yield importlib.import_module(name)
    finally:
        if saved is not None:
            sys.modules[name] = saved


class TestActivationFlowCurrency:
    @pytest.mark.parametrize(("deal_currency", "seller"), [("GBP", "usd"), ("USD", "gbp")])
    async def test_sends_the_deals_own_currency(
        self, monkeypatch, activation_flow_module, deal_currency, seller
    ):
        _seller(monkeypatch, seller.upper())
        deal = DealOutput(
            deal_id="D-FLOW",
            deal_type=DealType.PREFERRED_DEAL,
            proposal_id="p-1",
            product_id="prod-1",
            price=13.5,
            pricing_model=PricingModel.CPM,
            currency=deal_currency,
            buyer_organization_id="agency-1",
            seller_organization_id="seller-1",
            flight_start="2026-04-01",
            flight_end="2026-04-30",
            activation_type="agentic",
        )
        client = _capturing_sync_client()
        sync_registry = MagicMock()
        sync_registry.list_providers.return_value = ["iab_deals_api"]
        sync_registry.get_default.return_value = client
        flow = SimpleNamespace(
            state=SimpleNamespace(
                status=None,
                deal_id="D-FLOW",
                deals={"D-FLOW": deal},
                execution_orders={},
                warnings=[],
                flow_id="f-1",
                flow_type="execution_activation",
            )
        )
        settings = SimpleNamespace(ssp_connectors="", deal_sync_connectors="iab_deals_api")
        with (
            patch("ad_seller.config.get_settings", return_value=settings),
            patch(
                "ad_seller.clients.deal_sync_factory.build_deal_sync_registry",
                return_value=sync_registry,
            ),
            patch.object(activation_flow_module, "emit_event", AsyncMock()),
        ):
            method = activation_flow_module.ExecutionActivationFlow.distribute_to_ssps
            await getattr(method, "__wrapped__", method)(flow)
        get_settings.cache_clear()
        assert flow.state.warnings == []
        sent = client.create_deal.call_args.args[0]
        assert (sent.cpm, sent.currency) == (13.5, deal_currency)


def _ad_server():
    server = MagicMock()
    server.__aenter__ = AsyncMock(return_value=server)
    server.__aexit__ = AsyncMock(return_value=None)
    server.ad_server_type = SimpleNamespace(value="google_ad_manager")
    server.create_deal = AsyncMock(return_value=SimpleNamespace(id="AS-1"))
    server.create_order = AsyncMock(return_value=SimpleNamespace(id="ORD-1"))
    server.create_line_item = AsyncMock(return_value=SimpleNamespace(id="LI-1"))
    return server


def _ad_server_flow(**state):
    defaults = {
        "status": None,
        "deal_id": "D-FLOW",
        "proposal_id": "p-1",
        "deals": {},
        "counter_proposals": {},
        "execution_orders": {},
        "execution_order_id": "EO-1",
        "warnings": [],
        "errors": [],
    }
    return SimpleNamespace(state=SimpleNamespace(**{**defaults, **state}))


async def _run_flow_step(module, step, flow, server):
    with patch.object(module, "get_ad_server_client", return_value=server):
        method = getattr(module.ExecutionActivationFlow, step)
        await getattr(method, "__wrapped__", method)(flow)


class TestAdServerSyncCurrency:
    @pytest.mark.parametrize(
        ("deal_type", "deal_currency", "seller"),
        [
            (DealType.PREFERRED_DEAL, "GBP", "USD"),
            (DealType.PROGRAMMATIC_GUARANTEED, "USD", "GBP"),
        ],
    )
    async def test_deal_is_created_in_its_own_currency(
        self, monkeypatch, activation_flow_module, deal_type, deal_currency, seller
    ):
        _seller(monkeypatch, seller)
        deal = DealOutput(
            deal_id="D-FLOW",
            deal_type=deal_type,
            proposal_id="p-1",
            product_id="prod-1",
            price=13.5,
            pricing_model=PricingModel.CPM,
            currency=deal_currency,
            buyer_organization_id="agency-1",
            seller_organization_id="seller-1",
            flight_start="2026-04-01",
            flight_end="2026-04-30",
            activation_type="agentic",
        )
        flow = _ad_server_flow(execution_type="deal_id", deals={"D-FLOW": deal})
        server = _ad_server()

        await _run_flow_step(activation_flow_module, "sync_deal_id_to_ad_server", flow, server)
        get_settings.cache_clear()

        assert flow.state.errors == []
        assert server.create_deal.call_args.kwargs["currency"] == deal_currency
        assert flow.state.sync_status == "synced"

    @pytest.mark.parametrize(
        ("proposal", "expected"),
        [({"price": 13.5}, "GBP"), ({"price": 13.5, "currency": "EUR"}, "EUR")],
    )
    async def test_io_line_item_uses_proposal_or_seller_currency(
        self, monkeypatch, activation_flow_module, proposal, expected
    ):
        _seller(monkeypatch, "GBP")
        flow = _ad_server_flow(execution_type="io_order", counter_proposals={"p-1": proposal})
        server = _ad_server()

        await _run_flow_step(activation_flow_module, "sync_io_order_to_ad_server", flow, server)
        get_settings.cache_clear()

        assert flow.state.errors == []
        assert server.create_line_item.call_args.kwargs["currency"] == expected
        assert server.create_line_item.call_args.kwargs["cost_micros"] == 13_500_000


# =============================================================================
# Generic export and crew-tool log
# =============================================================================


class TestGenericExport:
    async def test_each_row_carries_its_own_currency(self, gbp_seller, mock_storage):
        _store(mock_storage, GBP_TEMPLATE_DEAL, GBP_QUOTE_DEAL, LEGACY_DEAL)
        with patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)):
            exported = await deal_service.export_deals("generic")
        assert {d["deal_id"]: d["currency"] for d in exported["deals"]} == {
            "D-TPL": "GBP",
            "D-QTE": "GBP",
            "D-OLD": "USD",
        }
        assert "currency" not in mock_storage._store["deal:D-OLD"]
        assert exported["count"] == 3
