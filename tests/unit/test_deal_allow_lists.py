"""Deals carry OpenRTB ``wseat``/``wadomain`` from the verified buyer.

Booked deals always went out with ``wseat: []`` (and no ``wadomain`` at
all on the quote booking path), so any DSP seat could bid on a buyer's
private deal. Seller-issued API keys can now carry ``seat_ids`` and
``advertiser_domains``; the booking caller's verified seat IDs (its
``seat_id`` plus ``seat_ids``) and domains become the deal's allow-lists.
Self-asserted request fields never populate them.
"""

import sys
from datetime import datetime, timedelta
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

_broken_flows = ["ad_seller.flows.execution_activation_flow"]
for _mod_name in _broken_flows:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        _cls_name = _mod_name.rsplit(".", 1)[-1].replace("_", " ").title().replace(" ", "")
        setattr(_stub, _cls_name, type(_cls_name, (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.auth.api_key_service import ApiKeyService  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.api_key import ApiKeyCreateRequest  # noqa: E402
from ad_seller.models.buyer_identity import BuyerContext, BuyerIdentity  # noqa: E402
from ad_seller.services.deals_api import verified_deal_allow_lists  # noqa: E402

IDENTITY = BuyerIdentity(
    seat_id="seat-1",
    seat_ids=["seat-2", "seat-1"],
    agency_id="agency-1",
    advertiser_id="adv-1",
    advertiser_domains=["Example-Brand.test", " "],
)


def _quote():
    return {
        "quote_id": "qt-allow00001",
        "status": "available",
        "deal_type": "PD",
        "product": {"product_id": "ctv-1", "name": "CTV", "inventory_type": "ctv"},
        "pricing": {
            "base_cpm": 35.0,
            "tier_discount_pct": 15.0,
            "volume_discount_pct": 0.0,
            "final_cpm": 29.75,
            "currency": "USD",
            "pricing_model": "cpm",
            "rationale": "Base price: $35.00 CPM",
        },
        "terms": {
            "impressions": 1_000_000,
            "flight_start": "2027-01-01",
            "flight_end": "2027-01-31",
            "guaranteed": False,
        },
        "buyer_tier": "advertiser",
        "expires_at": (datetime.utcnow() + timedelta(hours=23)).isoformat() + "Z",
        "created_at": datetime.utcnow().isoformat() + "Z",
    }


@pytest.fixture
def storage():
    store = {}
    s = AsyncMock()
    s.get = AsyncMock(side_effect=lambda k: store.get(k))
    s.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    s.get_quote = AsyncMock(side_effect=lambda q: store.get(f"quote:{q}"))
    s.set_quote = AsyncMock(side_effect=lambda q, d, ttl=86400: store.__setitem__(f"quote:{q}", d))
    s.get_deal = AsyncMock(side_effect=lambda d: store.get(f"deal:{d}"))
    s.set_deal = AsyncMock(side_effect=lambda d, data: store.__setitem__(f"deal:{d}", data))
    s.get_negotiation = AsyncMock(return_value=None)
    s.get_proposal = AsyncMock(side_effect=lambda p: store.get(f"proposal:{p}"))
    s.set_proposal = AsyncMock(side_effect=lambda p, d: store.__setitem__(f"proposal:{p}", d))
    s._store = store
    return s


def test_only_api_key_identities_populate_allow_lists():
    keyed = BuyerContext(identity=IDENTITY, is_authenticated=True, authentication_method="api_key")
    claimed = BuyerContext(identity=IDENTITY, is_authenticated=True)

    assert verified_deal_allow_lists(keyed) == (["seat-1", "seat-2"], ["example-brand.test"])
    assert verified_deal_allow_lists(claimed) == ([], [])
    assert verified_deal_allow_lists(None) == ([], [])


async def test_quote_booking_stamps_wseat_and_wadomain(storage):
    storage._store["quote:qt-allow00001"] = _quote()
    app.dependency_overrides[_get_optional_api_key_record] = lambda: MagicMock(identity=IDENTITY)
    try:
        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as c:
                resp = await c.post(
                    "/api/v1/deals",
                    json={
                        "idempotency_key": "idem-allow",
                        "quote_id": "qt-allow00001",
                        "buyer_identity": {"seat_id": "spoofed-seat"},
                    },
                )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200, resp.text
    params = resp.json()["deal"]["openrtb_params"]
    assert params["wseat"] == ["seat-1", "seat-2"]
    assert params["wadomain"] == ["example-brand.test"]


async def test_key_without_allow_lists_keeps_deal_open(storage):
    storage._store["quote:qt-allow00001"] = _quote()
    identity = BuyerIdentity(agency_id="agency-1", advertiser_id="adv-1")
    app.dependency_overrides[_get_optional_api_key_record] = lambda: MagicMock(identity=identity)
    try:
        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as c:
                resp = await c.post(
                    "/api/v1/deals",
                    json={"idempotency_key": "idem-open", "quote_id": "qt-allow00001"},
                )
    finally:
        app.dependency_overrides.clear()

    params = resp.json()["deal"]["openrtb_params"]
    assert params["wseat"] == [] and params["wadomain"] == []


async def test_api_keys_carry_seat_ids_and_domains(storage):
    service = ApiKeyService(storage)
    created = await service.create_key(
        ApiKeyCreateRequest(
            seat_id="seat-1", seat_ids=["seat-2"], advertiser_domains=["example-brand.test"]
        )
    )

    record = await service.validate_key(created.api_key)

    assert record.identity.seat_ids == ["seat-2"]
    assert record.identity.advertiser_domains == ["example-brand.test"]


async def _book_restricted(storage) -> str:
    storage._store["quote:qt-allow00001"] = _quote()
    app.dependency_overrides[_get_optional_api_key_record] = lambda: MagicMock(identity=IDENTITY)
    try:
        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as c:
                resp = await c.post(
                    "/api/v1/deals",
                    json={"idempotency_key": "idem-restricted", "quote_id": "qt-allow00001"},
                )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    return resp.json()["deal"]["deal_id"]


async def _push(storage, deal_id, **overrides):
    from ad_seller.interfaces.api.schemas import DealPushRequest
    from ad_seller.services import deal_service
    from ad_seller.services.deals_api import DealPushResult, DealsAPIService

    pushed = []

    async def capture(self, deal, buyer_url, *, api_key=None):
        pushed.append(deal)
        return DealPushResult(deal_id=deal.deal_id, buyer_url=buyer_url, success=True)

    request = DealPushRequest(deal_id=deal_id, buyer_urls=["http://buyer.test/deals"], **overrides)
    with (
        patch("ad_seller.storage.factory.get_storage", return_value=storage),
        patch.object(DealsAPIService, "push_deal", capture),
    ):
        await deal_service.push_deal_to_buyers(request)
    return pushed[0]


async def test_push_keeps_a_booked_deals_allow_lists(storage):
    deal_id = await _book_restricted(storage)

    deal = await _push(storage, deal_id)

    assert deal.buyer_seat_ids == ["seat-1", "seat-2"]
    assert deal.openrtb_params["wseat"] == ["seat-1", "seat-2"]
    assert deal.openrtb_params["wadomain"] == ["example-brand.test"]


async def test_push_seat_override_still_wins_and_keeps_domains(storage):
    deal_id = await _book_restricted(storage)

    deal = await _push(storage, deal_id, buyer_seat_ids=["seat-9"])

    assert deal.openrtb_params["wseat"] == ["seat-9"]
    assert deal.openrtb_params["wadomain"] == ["example-brand.test"]


async def test_ssp_distribution_keeps_a_booked_deals_seats(storage):
    from ad_seller.interfaces.api.schemas import SSPDealDistributeRequest
    from ad_seller.services import deal_service

    deal_id = await _book_restricted(storage)
    sent = []

    class _Client:
        channel = "deal_sync"
        provider = MagicMock(value="mock")
        provider_name = "mock"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def create_deal(self, create_request):
            sent.append(create_request)
            return MagicMock(
                deal_id=deal_id,
                external_deal_id=deal_id,
                status=MagicMock(value="pending"),
                model_dump=lambda **kw: {},
            )

    ssp_registry = MagicMock(list_ssps=MagicMock(return_value=[]))
    sync_registry = MagicMock(
        list_providers=MagicMock(return_value=["mock"]),
        get_default=MagicMock(return_value=_Client()),
    )
    with (
        patch("ad_seller.storage.factory.get_storage", return_value=storage),
        patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=ssp_registry),
        patch(
            "ad_seller.clients.deal_sync_factory.build_deal_sync_registry",
            return_value=sync_registry,
        ),
    ):
        await deal_service.distribute_deal_via_ssp(SSPDealDistributeRequest(deal_id=deal_id))

    assert sent[0].buyer_seat_ids == ["seat-1", "seat-2"]


async def test_migration_carries_the_allow_lists_to_the_replacement(storage):
    from ad_seller.interfaces.api.schemas import DealMigrationRequest
    from ad_seller.services import deal_service
    from ad_seller.services.deals_api import stored_deal_openrtb_params

    deal_id = await _book_restricted(storage)
    with patch("ad_seller.storage.factory.get_storage", return_value=storage):
        migrated = await deal_service.migrate_deal(
            deal_id,
            DealMigrationRequest(old_deal_id=deal_id, reason="supply path"),
            {"products": {}},
        )
    new_id = migrated["new_deal_id"]

    replacement = storage._store[f"deal:{new_id}"]
    assert replacement["migration_pricing"]["basis"] == "carried_over"
    assert replacement["buyer_seat_ids"] == ["seat-1", "seat-2"]
    assert replacement["advertiser_domains"] == ["example-brand.test"]
    assert replacement["openrtb_params"]["wseat"] == ["seat-1", "seat-2"]
    assert replacement["openrtb_params"]["wadomain"] == ["example-brand.test"]

    flat = {k: v for k, v in replacement.items() if k != "openrtb_params"}
    read_back = stored_deal_openrtb_params(flat)
    assert read_back["wseat"] == ["seat-1", "seat-2"]
    assert read_back["wadomain"] == ["example-brand.test"]

    deal = await _push(storage, new_id)
    assert deal.openrtb_params["wseat"] == ["seat-1", "seat-2"]
    assert deal.openrtb_params["wadomain"] == ["example-brand.test"]
