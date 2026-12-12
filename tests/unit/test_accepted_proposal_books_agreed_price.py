"""An opening proposal the seller accepts outright must book at its price.

A proposal accepted on its first evaluation has no negotiation rounds, so
nothing recorded the accepted price against the quote the buyer goes on to
book. ``deal_service.book_deal`` then struck the quoted price, which could
be above the price the seller had just accepted, and reported success.

``POST /proposals`` now takes an optional ``quote_id``. When the proposal is
accepted outright, a one-round accepted negotiation is stored and indexed by
that quote, so booking it strikes the accepted price. A countered proposal
carries the quote into its negotiation, so the buyer's later accept is
indexed without naming the quote again.
"""

import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-for-unit-tests")

from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from ad_seller.services import deal_service, negotiation_service  # noqa: E402

pytestmark = pytest.mark.asyncio

QUOTE_ID = "qt-accept12345"
PRODUCT_ID = "ctv-premium-sports"
QUOTED_CPM = 28.26
OWNER_KEY = "advertiser:adv-test-1"


def _product(product_id=PRODUCT_ID):
    from ad_seller.models.core import DealType, PricingModel
    from ad_seller.models.flow_state import ProductDefinition

    return ProductDefinition(
        product_id=product_id,
        name="Premium CTV - Sports",
        inventory_type="ctv",
        supported_deal_types=[DealType.PREFERRED_DEAL],
        supported_pricing_models=[PricingModel.CPM],
        base_cpm=35.0,
        floor_cpm=20.0,
        minimum_impressions=100000,
    )


def _catalog():
    product = _product()
    return {"products": {product.product_id: product}, "inventory_types": ["ctv"]}


def _quote(product_id=PRODUCT_ID, final_cpm=QUOTED_CPM):
    return {
        "quote_id": QUOTE_ID,
        "status": "available",
        "deal_type": "PD",
        "product": {"product_id": product_id, "name": "CTV", "inventory_type": "ctv"},
        "pricing": {
            "base_cpm": 35.0,
            "tier_discount_pct": 15.0,
            "volume_discount_pct": 5.0,
            "final_cpm": final_cpm,
            "currency": "USD",
            "pricing_model": "cpm",
            "rationale": "Base price: $35.00 CPM | Advertiser tier: -15%",
        },
        "terms": {
            "impressions": 1_000_000,
            "flight_start": "2026-08-01",
            "flight_end": "2026-08-31",
            "guaranteed": False,
        },
        "buyer_tier": "advertiser",
        "expires_at": (datetime.utcnow() + timedelta(hours=23)).isoformat() + "Z",
        "created_at": datetime.utcnow().isoformat() + "Z",
    }


def _quote_history(buyer_id=OWNER_KEY):
    return {
        "quote_id": QUOTE_ID,
        "buyer_id": buyer_id,
        "product_id": PRODUCT_ID,
        "quoted_cpm": QUOTED_CPM,
        "quoted_at": datetime.utcnow().isoformat(),
        "expires_at": (datetime.utcnow() + timedelta(hours=23)).isoformat(),
    }


def _buyer_context(adv="adv-test-1"):
    """A key-derived context: the only identity quote ownership trusts."""
    from ad_seller.interfaces.api.deps import _build_buyer_context

    record = MagicMock()
    record.identity = BuyerIdentity(seat_id="seat-1", agency_id="agency-test-1", advertiser_id=adv)
    return _build_buyer_context(api_key_record=record)


def _proposal(price=24.0, quote_id=QUOTE_ID, product_id=PRODUCT_ID):
    request = MagicMock()
    request.product_id = product_id
    request.deal_type = "preferred_deal"
    request.price = price
    request.impressions = 1_000_000
    request.start_date = "2026-08-01"
    request.end_date = "2026-08-31"
    request.buyer_id = "buyer-1"
    request.quote_id = quote_id
    return request


def _flow(status="accepted", recommendation="accept", history=None):
    result = {"recommendation": recommendation, "status": status, "errors": []}
    if history is not None:
        result["_negotiation_history"] = history
    flow = MagicMock()
    flow.handle_proposal_async = AsyncMock(return_value=result)
    return flow


def _counter_history():
    return {
        "negotiation_id": "neg-c1",
        "proposal_id": "placeholder",
        "product_id": PRODUCT_ID,
        "buyer_tier": "advertiser",
        "strategy": "premium",
        "limits": {
            "max_rounds": 6,
            "per_round_concession_cap": 0.1,
            "total_concession_cap": 0.3,
            "gap_split_buyer_share": 0.6,
        },
        "base_price": 29.75,
        "floor_price": 20.0,
        "rounds": [
            {
                "round_number": 1,
                "buyer_price": 22.0,
                "seller_price": 26.0,
                "action": "counter",
                "rationale": "Counter at $26.00",
            }
        ],
        "status": "active",
    }


def _booking(quote_id=QUOTE_ID):
    request = MagicMock()
    request.quote_id = quote_id
    request.audience_plan = None
    return request


@pytest.fixture
def storage():
    store = {}
    s = AsyncMock()
    s.get = AsyncMock(side_effect=lambda k: store.get(k))
    s.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    s.delete = AsyncMock(side_effect=lambda k: store.pop(k, None))
    for name in ("quote", "deal", "proposal", "product", "negotiation"):
        s.__setattr__(f"get_{name}", AsyncMock(side_effect=lambda i, n=name: store.get(f"{n}:{i}")))
    s.set_quote = AsyncMock(side_effect=lambda i, d, ttl=86400: store.__setitem__(f"quote:{i}", d))
    for name in ("deal", "proposal", "product", "negotiation"):
        s.__setattr__(
            f"set_{name}",
            AsyncMock(side_effect=lambda i, d, n=name: store.__setitem__(f"{n}:{i}", d)),
        )
    s._store = store
    store[f"quote:{QUOTE_ID}"] = _quote()
    store[f"quote_history:{QUOTE_ID}"] = _quote_history()
    return s


async def _submit(storage, request, flow, context=None):
    with (
        patch("ad_seller.flows.ProposalHandlingFlow", return_value=flow),
        patch("ad_seller.storage.factory.get_storage", return_value=storage),
    ):
        return await negotiation_service.submit_proposal(
            request, context or _buyer_context(), _catalog()
        )


async def _book(storage):
    with patch("ad_seller.storage.factory.get_storage", return_value=storage):
        return await deal_service.book_deal(_booking())


class TestOutrightAcceptBooksTheAcceptedPrice:
    async def test_booking_strikes_the_accepted_price(self, storage):
        result = await _submit(storage, _proposal(price=24.0), _flow())
        assert result["status"] == "accepted"

        proposal_id = result["proposal_id"]
        assert storage._store[f"negotiation_by_quote:{QUOTE_ID}"] == proposal_id
        negotiation = storage._store[f"negotiation:{proposal_id}"]
        assert negotiation["status"] == "accepted"
        assert negotiation["quote_id"] == QUOTE_ID
        assert negotiation["rounds"][-1]["seller_price"] == 24.0

        deal = await _book(storage)
        assert deal["pricing"]["final_cpm"] == 24.0
        assert deal["openrtb_params"]["bidfloor"] == 24.0

    async def test_without_a_quote_id_nothing_is_indexed(self, storage):
        """Older buyers omit quote_id and keep the previous behaviour."""
        result = await _submit(storage, _proposal(quote_id=None), _flow())
        assert result["status"] == "accepted"
        assert f"negotiation_by_quote:{QUOTE_ID}" not in storage._store
        assert f"negotiation:{result['proposal_id']}" not in storage._store

        deal = await _book(storage)
        assert deal["pricing"]["final_cpm"] == QUOTED_CPM

    async def test_an_offer_at_or_above_the_quote_does_not_raise_it(self, storage):
        """The buyer's number never raises what the quote strikes."""
        await _submit(storage, _proposal(price=30.0), _flow())
        assert f"negotiation_by_quote:{QUOTE_ID}" not in storage._store

        deal = await _book(storage)
        assert deal["pricing"]["final_cpm"] == QUOTED_CPM

    @pytest.mark.parametrize(
        "status,recommendation",
        [("rejected", "reject"), ("pending_approval", "accept"), ("failed", "reject")],
    )
    async def test_only_an_accepted_proposal_is_indexed(self, storage, status, recommendation):
        await _submit(storage, _proposal(), _flow(status=status, recommendation=recommendation))
        assert f"negotiation_by_quote:{QUOTE_ID}" not in storage._store

    async def test_the_proposal_record_keeps_its_quote(self, storage):
        result = await _submit(storage, _proposal(), _flow())
        assert storage._store[f"proposal:{result['proposal_id']}"]["quote_id"] == QUOTE_ID


class TestCounteredProposalCarriesTheQuote:
    async def test_a_later_accept_is_indexed_by_the_quote(self, storage):
        result = await _submit(
            storage,
            _proposal(price=22.0),
            _flow(status="counter_pending", recommendation="counter", history=_counter_history()),
        )
        proposal_id = result["proposal_id"]
        assert storage._store[f"negotiation:{proposal_id}"]["quote_id"] == QUOTE_ID
        assert f"negotiation_by_quote:{QUOTE_ID}" not in storage._store

        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            # The accept names no quote; the negotiation already carries it.
            await negotiation_service.apply_terminal_action(proposal_id, "accept")

        assert storage._store[f"negotiation_by_quote:{QUOTE_ID}"] == proposal_id
        deal = await _book(storage)
        assert deal["pricing"]["final_cpm"] == 26.0


class TestTheQuoteIsCheckedFirst:
    async def test_another_buyers_quote_is_refused_before_evaluation(self, storage):
        storage._store[f"quote_history:{QUOTE_ID}"] = _quote_history("advertiser:adv-victim")
        flow = _flow()

        with pytest.raises(HTTPException) as exc:
            await _submit(storage, _proposal(), flow)

        assert exc.value.status_code == 404
        assert exc.value.detail["error"] == "quote_not_found"
        flow.handle_proposal_async.assert_not_called()
        assert not any(k.startswith("proposal:") for k in storage._store)
        deal = await _book(storage)
        assert deal["pricing"]["final_cpm"] == QUOTED_CPM

    async def test_an_unknown_quote_is_refused(self, storage):
        with pytest.raises(HTTPException) as exc:
            await _submit(storage, _proposal(quote_id="qt-nope"), _flow())
        assert exc.value.status_code == 404

    async def test_a_quote_for_another_product_is_refused(self, storage):
        storage._store[f"quote:{QUOTE_ID}"] = _quote(product_id="display-homepage")
        flow = _flow()

        with pytest.raises(HTTPException) as exc:
            await _submit(storage, _proposal(), flow)

        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "quote_mismatch"
        flow.handle_proposal_async.assert_not_called()
        assert f"negotiation_by_quote:{QUOTE_ID}" not in storage._store
