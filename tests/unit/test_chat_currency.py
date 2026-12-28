"""Chat and CLI prices are shown in the seller's currency, not always in dollars."""

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ad_seller.config import get_settings
from ad_seller.flows.deal_request_flow import DealRequestFlow
from ad_seller.interfaces.chat.main import ChatInterface
from ad_seller.interfaces.cli import main as cli
from ad_seller.models.buyer_identity import BuyerContext, BuyerIdentity
from ad_seller.models.core import DealType
from ad_seller.models.flow_state import DealOutput, ExecutionStatus, PricingDecision
from ad_seller.models.negotiation import NegotiationAction
from ad_seller.services import catalog_service, quote_service

_PUBLIC = BuyerContext(identity=BuyerIdentity(), is_authenticated=False)
_AGENCY = BuyerContext(
    identity=BuyerIdentity(agency_id="ag-1", agency_name="Agency"), is_authenticated=True
)


@pytest.fixture
def currency(monkeypatch, request):
    """Run the test with a real ``Settings`` in the given DEFAULT_CURRENCY."""
    monkeypatch.setenv("DEFAULT_CURRENCY", request.param)
    get_settings.cache_clear()
    yield request.param
    get_settings.cache_clear()


in_gbp = pytest.mark.parametrize("currency", ["GBP"], indirect=True)
in_usd = pytest.mark.parametrize("currency", ["USD"], indirect=True)


def _flow(request_type):
    return SimpleNamespace(
        state=SimpleNamespace(
            request_type=request_type,
            status=ExecutionStatus.COMPLETED,
            errors=[],
            response_text="",
            deal_output=None,
            pricing_decisions={},
            parsed_request={"product_id": "p1", "product_name": "CTV"},
        )
    )


async def _deal_reply(currency):
    flow = _flow("deal_request")
    flow.state.status = ExecutionStatus.DEAL_CREATED
    flow.state.deal_output = DealOutput(
        deal_id="DEMO-1",
        proposal_id="",
        pricing_model="cpm",
        buyer_organization_id="ag-1",
        seller_organization_id="seller",
        activation_type="dsp",
        deal_type=DealType.PREFERRED_DEAL,
        product_id="p1",
        price=13.5,
        currency=currency,
        flight_start="2099-01-01",
        flight_end="2099-01-31",
    )
    await DealRequestFlow.generate_response(flow)
    return flow.state.response_text


async def _inquiry_reply():
    flow = _flow("inquiry")
    flow.state.pricing_decisions["p1"] = PricingDecision(
        product_id="p1",
        deal_type=DealType.PREFERRED_DEAL,
        buyer_tier="agency",
        base_price=15.0,
        final_price=13.5,
        rationale="",
    )
    await DealRequestFlow.generate_response(flow)
    return flow.state.response_text


def _negotiation_reply(action):
    return ChatInterface._format_negotiation_response(
        SimpleNamespace(
            action=action,
            buyer_price=20.0,
            seller_price=24.5,
            buyer_rationale="",
            round_number=1,
        ),
        SimpleNamespace(limits=SimpleNamespace(max_rounds=5)),
    )


class TestDealReplies:
    @in_gbp
    async def test_gbp(self, currency):
        assert "**Price**: 13.50 GBP CPM\n" in await _deal_reply("GBP")
        assert "**Your Rate**: 13.50 GBP CPM\n" in await _inquiry_reply()

    @in_usd
    async def test_usd(self, currency):
        assert "**Price**: $13.50 CPM\n" in await _deal_reply("USD")
        assert "**Your Rate**: $13.50 CPM\n" in await _inquiry_reply()

    @in_gbp
    async def test_deal_is_shown_in_its_own_currency(self, currency):
        assert "**Price**: $13.50 CPM\n" in await _deal_reply("USD")


class TestNegotiationReplies:
    @in_gbp
    @pytest.mark.parametrize(
        "action, prices",
        [
            (NegotiationAction.ACCEPT, ["20.00 GBP CPM"]),
            (NegotiationAction.COUNTER, ["20.00 GBP CPM", "24.50 GBP CPM"]),
            (NegotiationAction.FINAL_OFFER, ["24.50 GBP CPM"]),
        ],
    )
    def test_gbp(self, currency, action, prices):
        text = _negotiation_reply(action)
        assert "$" not in text
        for price in prices:
            assert price in text

    @in_usd
    def test_usd(self, currency):
        text = _negotiation_reply(NegotiationAction.COUNTER)
        assert "your offer of $20.00 CPM. How about **$24.50 CPM**?" in text

    @pytest.mark.parametrize("currency", ["GBP", "USD"], indirect=True)
    def test_example_offer_is_one_the_chat_can_read(self, currency):
        text = ChatInterface()._handle_counter_offer("can you do better?", _PUBLIC)["text"]
        assert ("$" in text) == (currency == "USD")
        assert ChatInterface._extract_price(text) == 25.0

    @in_gbp
    @pytest.mark.parametrize(
        "message, price",
        [("how about 22.50 GBP CPM?", 22.5), ("22 gbp", 22.0), ("25 CPM", 25.0), ("$25", 25.0)],
    )
    def test_offer_in_the_seller_currency_is_read(self, currency, message, price):
        assert ChatInterface._extract_price(message) == price


class TestRateTable:
    @in_gbp
    def test_gbp(self, currency):
        chat = ChatInterface()
        public = chat._handle_pricing_inquiry("rates?", _PUBLIC)["text"]
        agency = chat._handle_pricing_inquiry("rates?", _AGENCY)["text"]
        assert "10-15 GBP CPM" in public and "$" not in public
        assert "10.80 GBP CPM" in agency and "$" not in agency

    @in_usd
    def test_usd(self, currency):
        chat = ChatInterface()
        assert "$10-$15 CPM" in chat._handle_pricing_inquiry("rates?", _PUBLIC)["text"]
        assert "$10.80 CPM" in chat._handle_pricing_inquiry("rates?", _AGENCY)["text"]


class TestCli:
    @pytest.mark.parametrize(
        "currency, base, final",
        [("GBP", "15.00 GBP CPM", "13.50 GBP CPM"), ("USD", "$15.00 CPM", "$13.50 CPM")],
        indirect=["currency"],
    )
    def test_price_command(self, monkeypatch, currency, base, final):
        async def catalog():
            return {"products": {"p1": SimpleNamespace(product_id="p1", name="CTV")}}

        async def pricing(**_kwargs):
            return {
                "base_price": 15.0,
                "final_price": 13.5,
                "tier_discount": 0.1,
                "volume_discount": 0.0,
                "rationale": "",
            }

        monkeypatch.setattr(catalog_service, "get_static_product_catalog", catalog)
        monkeypatch.setattr(quote_service, "get_pricing", pricing)
        result = CliRunner().invoke(cli.app, ["price", "p1", "--tier", "agency"])
        assert result.exit_code == 0, result.output
        assert f"Base Price: {base}" in result.output
        assert f"Final Price: {final}" in result.output

    @in_gbp
    def test_catalog_cell(self, currency):
        assert cli._fmt_cpm(12) == "12.00 GBP"
        assert cli._fmt_cpm(None) == "on request"
