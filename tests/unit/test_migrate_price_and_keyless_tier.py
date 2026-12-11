"""Callers without a key price at the public tier; migration never takes a caller's price.

Naming a registered agent's URL proves nothing about who is calling, so
without a seller-issued key the registry ceiling no longer lifts the tier
(issue #161). Keyed callers keep the registry ceiling as a cap.

Migrating a deal keeps the agreed price when product, deal type and
impressions are unchanged and that price clears the product floor;
otherwise the replacement is re-priced like a template booking at the
caller's verified tier. ``max_cpm`` is only the buyer's cap.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import ASGITransport

from ad_seller.events.bus import InMemoryEventBus
from ad_seller.interfaces.api import deps
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app
from ad_seller.models.agent_registry import RegisteredAgent, TrustStatus
from ad_seller.models.api_key import (
    API_KEY_STORAGE_PREFIX,
    ApiKeyRecord,
    ApiKeyRole,
    generate_api_key,
    hash_api_key,
)
from ad_seller.models.buyer_identity import AccessTier, BuyerContext, BuyerIdentity
from ad_seller.services import deal_service
from ad_seller.storage.sqlite_backend import SQLiteBackend
from tests.unit import test_trust_tier_verification as trust
from tests.unit.test_trust_tier_verification import (
    BUYER_URL,
    FakeRegistryClient,
    _agent_card,
    _make_product,
    _mock_catalog,
    _patch_card,
    _patch_registry,
    _seed_api_key,
    _service,
    _trust_records,
)

client = trust.client
mock_storage = trust.mock_storage

_PRODUCT = "ctv-premium-sports"


def _seed_agent(mock_storage, trust_status):
    agent = RegisteredAgent(
        agent_id="agent-under-test",
        agent_card=_agent_card(),
        trust_status=trust_status,
        registered_at=datetime(2026, 3, 1),
    )
    mock_storage._store["agent:agent-under-test"] = agent.model_dump(mode="json")
    original_get = mock_storage.get.side_effect
    mock_storage.get.side_effect = lambda k: (
        "agent-under-test" if k.startswith("agent_url_index:") else original_get(k)
    )


def _quote_body(key, **extra):
    return {
        "idempotency_key": key,
        "product_id": _PRODUCT,
        "deal_type": "PD",
        "impressions": 1000000,
        "agent_url": BUYER_URL,
        "buyer_identity": {"agency_id": "agency-1", "advertiser_id": "adv-1"},
        **extra,
    }


async def _quote(client, mock_storage, trust_status, headers=None):
    _seed_agent(mock_storage, trust_status)
    service = _service(mock_storage, FakeRegistryClient(registered=True))
    with (
        patch(
            "ad_seller.interfaces.api.main._get_static_product_catalog",
            return_value=_mock_catalog(),
        ),
        patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        _patch_registry(service),
        _patch_card(_agent_card()),
    ):
        async with client as c:
            return await c.post("/api/v1/quotes", json=_quote_body("k-1"), headers=headers or {})


class TestKeylessCallerNamingTrustedAgent:
    @pytest.mark.parametrize(
        "status", [TrustStatus.PREFERRED, TrustStatus.APPROVED, TrustStatus.REGISTERED]
    )
    async def test_quote_is_public(self, client, mock_storage, status):
        resp = await _quote(client, mock_storage, status)

        assert resp.status_code == 200, resp.text
        quote = resp.json()["quote"]
        assert quote["buyer_tier"] == "public"
        assert quote["pricing"]["tier_discount_pct"] == 0.0
        assert quote["pricing"]["final_cpm"]["amount_micros"] == 35_000_000

    async def test_verification_recorded_with_public_ceiling(self, client, mock_storage):
        await _quote(client, mock_storage, TrustStatus.APPROVED)

        records = _trust_records(mock_storage)
        assert len(records) == 1
        assert records[0]["claimed_tier"] == "advertiser"
        assert records[0]["effective_ceiling"] == "public"
        assert records[0]["verified_trust"]["verification_status"] == "approved"

    async def test_blocked_agent_still_rejected(self, client, mock_storage):
        resp = await _quote(client, mock_storage, TrustStatus.BLOCKED)

        assert resp.status_code == 403

    async def test_pricing_endpoint_is_public(self, client, mock_storage):
        _seed_agent(mock_storage, TrustStatus.APPROVED)
        service = _service(mock_storage, FakeRegistryClient(registered=True))
        with (
            patch(
                "ad_seller.interfaces.api.main._get_static_product_catalog",
                return_value=_mock_catalog(),
            ),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            _patch_registry(service),
            _patch_card(_agent_card()),
        ):
            async with client as c:
                resp = await c.post(
                    "/pricing",
                    json={
                        "product_id": _PRODUCT,
                        "buyer_tier": "advertiser",
                        "advertiser_id": "adv-1",
                        "agent_url": BUYER_URL,
                    },
                )

        assert resp.status_code == 200, resp.text
        assert resp.json()["tier_discount"] == 0.0
        assert resp.json()["final_price"] == 35.0


class TestKeyedCallerNamingAgent:
    async def test_approved_agent_does_not_raise_key_tier(self, client, mock_storage):
        app.dependency_overrides.pop(_get_optional_api_key_record, None)
        raw_key = _seed_api_key(mock_storage._store, BuyerIdentity(agency_id="agency-001"))

        resp = await _quote(client, mock_storage, TrustStatus.APPROVED, {"X-Api-Key": raw_key})

        assert resp.status_code == 200, resp.text
        assert resp.json()["quote"]["buyer_tier"] == "agency"
        assert _trust_records(mock_storage)[0]["effective_ceiling"] == "advertiser"

    async def test_registered_agent_caps_key_tier(self, client, mock_storage):
        app.dependency_overrides.pop(_get_optional_api_key_record, None)
        raw_key = _seed_api_key(
            mock_storage._store, BuyerIdentity(agency_id="agency-001", advertiser_id="adv-001")
        )

        resp = await _quote(client, mock_storage, TrustStatus.REGISTERED, {"X-Api-Key": raw_key})

        assert resp.status_code == 200, resp.text
        assert resp.json()["quote"]["buyer_tier"] == "seat"
        assert resp.json()["quote"]["pricing"]["tier_discount_pct"] == 5.0


def _catalog_with_display():
    catalog = _mock_catalog()
    catalog["products"]["display-news"] = _make_product(
        product_id="display-news",
        name="News display",
        inventory_type="display",
        base_cpm=12.0,
        floor_cpm=10.0,
    )
    return catalog


def _deal(deal_id="DEAL-OLD", **overrides):
    return {
        "deal_id": deal_id,
        "deal_type": "PD",
        "status": "confirmed",
        "product_id": _PRODUCT,
        "actual_price_cpm": 30.0,
        "currency": "USD",
        "impressions": 1_000_000,
        "flight_start": "2099-01-01",
        "flight_end": "2099-01-31",
        **overrides,
    }


@pytest.fixture
async def storage(tmp_path):
    backend = SQLiteBackend(f"sqlite:///{tmp_path}/migrate.db")
    await backend.connect()
    yield backend
    await backend.disconnect()


@pytest.fixture
async def api(storage):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    app.dependency_overrides[deps._require_operator_api_key_record] = lambda: MagicMock(
        role=ApiKeyRole.OPERATOR, identity=BuyerIdentity()
    )
    with (
        patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=storage)),
        patch(
            "ad_seller.interfaces.api.main._get_static_product_catalog",
            AsyncMock(return_value=_catalog_with_display()),
        ),
        patch("ad_seller.events.bus.get_event_bus", AsyncMock(return_value=InMemoryEventBus())),
    ):
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    app.dependency_overrides.clear()


async def _public_cpm(product_id, deal_type, impressions):
    product = _catalog_with_display()["products"][product_id]
    context = BuyerContext(identity=BuyerIdentity(), is_authenticated=False)
    return await deal_service._seller_cpm(product, product_id, deal_type, impressions, context)


async def _migrate(api, deal_id="DEAL-OLD", **body):
    return await api.post(
        f"/api/v1/deals/{deal_id}/migrate",
        json={"old_deal_id": deal_id, "reason": "better path", **body},
    )


class TestMigrationPrice:
    async def test_max_cpm_below_price_is_rejected_and_nothing_stored(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, max_cpm=0.01)

        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "below_floor_price"
        assert (detail["seller_minimum_cpm"], detail["buyer_max_cpm"]) == (30.0, 0.01)
        assert [d["deal_id"] for d in await storage.list_deals()] == ["DEAL-OLD"]
        assert (await storage.get_deal("DEAL-OLD"))["status"] == "confirmed"

    async def test_same_terms_carry_the_agreed_price(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, flight_end="2099-02-28")

        assert resp.status_code == 201, resp.text
        new = resp.json()["new_deal"]
        assert new["actual_price_cpm"] == 30.0
        assert new["migration_pricing"] == {"basis": "carried_over", "previous_cpm": 30.0}
        assert new["flight_end"] == "2099-02-28"

    async def test_higher_max_cpm_never_raises_the_price(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, max_cpm=50.0)

        assert resp.json()["new_deal"]["actual_price_cpm"] == 30.0

    async def test_carried_price_below_floor_is_repriced(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal(actual_price_cpm=0.01))

        resp = await _migrate(api)

        new = resp.json()["new_deal"]
        assert new["actual_price_cpm"] == await _public_cpm(_PRODUCT, "PD", 1_000_000)
        assert new["actual_price_cpm"] >= 28.0
        assert new["migration_pricing"] == {"basis": "repriced", "previous_cpm": 0.01}

    async def test_carried_price_below_product_floor_is_repriced(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal(actual_price_cpm=20.0))

        new = (await _migrate(api)).json()["new_deal"]

        assert new["migration_pricing"] == {"basis": "repriced", "previous_cpm": 20.0}
        assert new["actual_price_cpm"] >= 28.0

    async def test_impressions_change_reprices(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal(actual_price_cpm=31.0))

        resp = await _migrate(api, impressions=5_000_000)

        new = resp.json()["new_deal"]
        assert new["impressions"] == 5_000_000
        assert new["actual_price_cpm"] == await _public_cpm(_PRODUCT, "PD", 5_000_000)
        assert new["migration_pricing"]["basis"] == "repriced"

    async def test_product_change_prices_the_new_product(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, product_id="display-news")

        new = resp.json()["new_deal"]
        assert new["product_id"] == "display-news"
        assert new["actual_price_cpm"] == await _public_cpm("display-news", "PD", 1_000_000)

    async def test_deal_type_change_reprices(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, deal_type="programmatic_guaranteed")

        new = resp.json()["new_deal"]
        assert new["deal_type"] == "PG"
        assert new["actual_price_cpm"] == await _public_cpm(_PRODUCT, "PG", 1_000_000)

    async def test_same_deal_type_in_another_spelling_carries(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, deal_type="preferred_deal")

        assert resp.json()["new_deal"]["migration_pricing"]["basis"] == "carried_over"

    async def test_repricing_takes_cap_into_account(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, impressions=2_000_000, max_cpm=20.0)

        assert resp.status_code == 422
        assert resp.json()["detail"]["seller_minimum_cpm"] == await _public_cpm(
            _PRODUCT, "PD", 2_000_000
        )

    async def test_service_reprices_at_the_given_buyer_tier(self, storage):
        await storage.set_deal("DEAL-OLD", _deal())
        context = BuyerContext(
            identity=BuyerIdentity(agency_id="ag-1", advertiser_id="adv-1"), is_authenticated=True
        )
        catalog = _catalog_with_display()
        request = MagicMock(
            deal_type=None,
            product_id=None,
            max_cpm=None,
            impressions=2_000_000,
            flight_start=None,
            flight_end=None,
            buyer_seat_ids=None,
            reason="r",
        )

        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=storage)),
            patch("ad_seller.events.bus.get_event_bus", AsyncMock(return_value=InMemoryEventBus())),
        ):
            result = await deal_service.migrate_deal("DEAL-OLD", request, catalog, context)

        product = catalog["products"][_PRODUCT]
        expected = await deal_service._seller_cpm(product, _PRODUCT, "PD", 2_000_000, context)
        assert context.effective_tier == AccessTier.ADVERTISER
        assert result["new_deal"]["actual_price_cpm"] == expected
        assert expected < await _public_cpm(_PRODUCT, "PD", 2_000_000)

    async def test_operator_reprices_at_list_whatever_the_body_claims(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, impressions=2_000_000, buyer_identity={"advertiser_id": "adv-1"})

        assert resp.json()["new_deal"]["actual_price_cpm"] == await _public_cpm(
            _PRODUCT, "PD", 2_000_000
        )

    async def test_quote_booked_deal_carries_its_nested_price(self, api, storage):
        await storage.set_deal(
            "DEAL-OLD",
            {
                "deal_id": "DEAL-OLD",
                "deal_type": "PG",
                "status": "confirmed",
                "product": {"product_id": _PRODUCT},
                "pricing": {"final_cpm": 32.5, "currency": "USD"},
                "terms": {"impressions": 1_000_000},
            },
        )

        new = (await _migrate(api)).json()["new_deal"]

        assert (new["product_id"], new["deal_type"], new["actual_price_cpm"]) == (
            _PRODUCT,
            "PG",
            32.5,
        )

    async def test_curated_deal_carries_total_cpm(self, api, storage):
        await storage.set_deal(
            "CUR-1",
            {
                "deal_id": "CUR-1",
                "deal_type": "PMP",
                "status": "confirmed",
                "product_id": _PRODUCT,
                "total_cpm": 33.0,
                "impressions": 100_000,
            },
        )

        new = (await _migrate(api, "CUR-1")).json()["new_deal"]

        assert (new["deal_type"], new["actual_price_cpm"]) == ("PMP", 33.0)

    async def test_curated_deal_with_new_terms_needs_a_deal_type(self, api, storage):
        await storage.set_deal(
            "CUR-1",
            {
                "deal_id": "CUR-1",
                "deal_type": "PMP",
                "status": "confirmed",
                "product_id": _PRODUCT,
                "total_cpm": 33.0,
            },
        )

        resp = await _migrate(api, "CUR-1", impressions=500_000)

        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "invalid_deal_type"

    async def test_invalid_deal_type_rejected_on_curated_deal(self, api, storage):
        await storage.set_deal(
            "CUR-1",
            {
                "deal_id": "CUR-1",
                "deal_type": "PMP",
                "status": "confirmed",
                "product_id": _PRODUCT,
                "total_cpm": 33.0,
            },
        )

        resp = await _migrate(api, "CUR-1", deal_type="XYZ")

        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "invalid_deal_type"

    async def test_invalid_deal_type_rejected(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, deal_type="XYZ")

        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "invalid_deal_type"

    async def test_pg_without_impressions_rejected(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal(impressions=None))

        resp = await _migrate(api, deal_type="PG")

        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "pg_requires_impressions"

    async def test_unknown_product_rejected(self, api, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await _migrate(api, product_id="nope")

        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "product_not_found"
        assert (await storage.get_deal("DEAL-OLD"))["status"] == "confirmed"


class TestMcpMigrate:
    async def test_max_cpm_is_a_cap(self, storage):
        from ad_seller.interfaces.mcp_server import migrate_deal

        await storage.set_deal("DEAL-OLD", _deal())
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=storage)),
            patch(
                "ad_seller.interfaces.mcp_server._static_catalog",
                AsyncMock(return_value=_catalog_with_display()),
            ),
            patch("ad_seller.events.bus.get_event_bus", AsyncMock(return_value=InMemoryEventBus())),
        ):
            rejected = json.loads(await migrate_deal("DEAL-OLD", reason="x", max_cpm=0.01))
            carried = json.loads(await migrate_deal("DEAL-OLD", reason="x", max_cpm=99.0))

        assert rejected["detail"]["error"] == "below_floor_price"
        assert carried["new_deal"]["actual_price_cpm"] == 30.0


async def _seed_key(storage, role, **identity):
    raw = generate_api_key()
    record = ApiKeyRecord(
        key_id=f"key-{role.value}",
        key_hash=hash_api_key(raw),
        key_prefix_hint=raw[:12] + "...",
        identity=BuyerIdentity(**identity),
        role=role,
        label="migrate auth test",
    )
    await storage.set(f"{API_KEY_STORAGE_PREFIX}{record.key_hash}", record.model_dump(mode="json"))
    return {"Authorization": f"Bearer {raw}"}


class TestWhoMayMigrate:
    """Migration deprecates the buyer's deal and can re-price it: operator only."""

    @pytest.fixture
    def real_auth(self, api):
        app.dependency_overrides.pop(deps._require_operator_api_key_record, None)
        app.dependency_overrides.pop(_get_optional_api_key_record, None)
        return api

    async def _migrate_as(self, client, headers, **body):
        return await client.post(
            "/api/v1/deals/DEAL-OLD/migrate",
            headers=headers,
            json={"old_deal_id": "DEAL-OLD", "impressions": 2_000_000, "reason": "r", **body},
        )

    async def test_no_key_is_401_and_nothing_changes(self, real_auth, storage):
        await storage.set_deal("DEAL-OLD", _deal())

        resp = await self._migrate_as(real_auth, {})

        assert resp.status_code == 401
        assert (await storage.get_deal("DEAL-OLD"))["status"] == "confirmed"
        assert [d["deal_id"] for d in await storage.list_deals()] == ["DEAL-OLD"]

    async def test_buyer_key_is_403_and_nothing_changes(self, real_auth, storage):
        await storage.set_deal("DEAL-OLD", _deal())
        buyer = await _seed_key(storage, ApiKeyRole.BUYER, agency_id="ag-1")

        resp = await self._migrate_as(real_auth, buyer)

        assert resp.status_code == 403
        assert (await storage.get_deal("DEAL-OLD"))["status"] == "confirmed"
        assert [d["deal_id"] for d in await storage.list_deals()] == ["DEAL-OLD"]

    async def test_operator_key_migrates(self, real_auth, storage):
        await storage.set_deal("DEAL-OLD", _deal())
        operator = await _seed_key(storage, ApiKeyRole.OPERATOR)

        resp = await self._migrate_as(real_auth, operator)

        assert resp.status_code == 201, resp.text
        assert (await storage.get_deal("DEAL-OLD"))["status"] == "deprecated"
        assert resp.json()["new_deal"]["actual_price_cpm"] == await _public_cpm(
            _PRODUCT, "PD", 2_000_000
        )
