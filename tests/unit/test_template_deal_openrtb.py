"""Template-booked deals carry ``guaranteed`` and OpenRTB deal parameters (issue #181)."""

import json
import sys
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

from ad_seller.interfaces.api import contract_mappers as cm  # noqa: E402
from ad_seller.interfaces.api import deps as api_deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.buyer_identity import BuyerIdentity  # noqa: E402
from ad_seller.services.deals_api import stored_deal_openrtb_params  # noqa: E402
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_deal = AsyncMock(side_effect=lambda did: store.get(f"deal:{did}"))
    storage.set_deal = AsyncMock(side_effect=lambda did, d: store.__setitem__(f"deal:{did}", d))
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


async def _book(client, mock_storage, deal_type, **fields):
    body = {"deal_type": deal_type, "product_id": "ctv-premium-sports", "impressions": 1_000_000}
    body.update(fields)
    with (
        patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        patch.object(api_deps, "get_product_catalog", AsyncMock(return_value=_mock_catalog())),
    ):
        created = await client.post("/api/v1/deals/from-template", json=body)
        fetched = None
        if created.status_code == 201:
            fetched = await client.get(f"/api/v1/deals/{created.json()['deal_id']}")
    return created, fetched


def _flat_deal(deal_type="PG", **fields):
    record = {
        "deal_id": "DEMO-FLAT0001",
        "deal_type": deal_type,
        "status": "confirmed",
        "product_id": "ctv-premium-sports",
        "actual_price_cpm": 20.0,
        "currency": "USD",
        "impressions": 500_000,
        "flight_start": "2099-01-01",
        "flight_end": "2099-01-31",
        "buyer_tier": "public",
    }
    record.update(fields)
    return record


# =============================================================================
# Template booking (REST)
# =============================================================================


class TestTemplateBooking:
    @pytest.mark.parametrize(
        ("deal_type", "at", "guaranteed"),
        [("PG", 3, True), ("PD", 3, False), ("PA", 1, False)],
    )
    async def test_deal_carries_openrtb_params_and_guaranteed(
        self, client, mock_storage, deal_type, at, guaranteed
    ):
        created, fetched = await _book(client, mock_storage, deal_type)
        assert created.status_code == 201, created.text
        body = created.json()
        params = body["openrtb_params"]
        assert body["guaranteed"] is guaranteed
        assert params["id"] == body["deal_id"]
        assert params["at"] == at
        assert params["bidfloor"] == body["actual_price_cpm"]
        assert params["bidfloorcur"] == body["currency"]
        assert ("ext" in params) is guaranteed
        if guaranteed:
            assert params["ext"] == {"guaranteed": True, "impressions": 1_000_000}

        stored = mock_storage._store[f"deal:{body['deal_id']}"]
        assert stored["guaranteed"] is guaranteed
        assert stored["openrtb_params"] == params

        deal = fetched.json()["deal"]
        assert deal["terms"]["guaranteed"] is guaranteed
        assert deal["openrtb_params"]["id"] == body["deal_id"]
        assert deal["openrtb_params"]["at"] == at
        assert deal["openrtb_params"]["bidfloor"] == {
            "amount_micros": round(body["actual_price_cpm"] * 1_000_000),
            "currency": body["currency"],
        }

    @pytest.mark.parametrize(
        "spelling", ["pg", "programmatic_guaranteed", "PROGRAMMATIC_GUARANTEED"]
    )
    async def test_deal_type_spellings_are_normalized(self, client, mock_storage, spelling):
        created, fetched = await _book(client, mock_storage, spelling)
        assert created.status_code == 201, created.text
        assert created.json()["guaranteed"] is True
        assert created.json()["openrtb_params"]["at"] == 3
        assert fetched.json()["deal"]["terms"]["guaranteed"] is True

    async def test_invalid_deal_type_stores_nothing(self, client, mock_storage):
        created, _ = await _book(client, mock_storage, "XX")
        assert created.status_code == 400
        assert created.json()["detail"]["error"] == "invalid_deal_type"
        assert mock_storage._store == {}

    async def test_pg_without_impressions_stores_nothing(self, client, mock_storage):
        created, _ = await _book(client, mock_storage, "PG", impressions=None)
        assert created.status_code == 400
        assert created.json()["detail"]["error"] == "pg_requires_impressions"
        assert mock_storage._store == {}


class TestMcpTemplateBooking:
    async def test_mcp_result_includes_openrtb_params(self, mock_storage):
        from ad_seller.interfaces import mcp_server

        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(mcp_server, "_static_catalog", AsyncMock(return_value=_mock_catalog())),
            patch.object(mcp_server, "_deny_unless_operator", AsyncMock(return_value=None)),
        ):
            result = json.loads(
                await mcp_server.create_deal_from_template(
                    deal_type="PG", product_id="ctv-premium-sports", impressions=1_000_000
                )
            )
        assert result["guaranteed"] is True
        assert result["openrtb_params"]["at"] == 3
        assert result["openrtb_params"]["id"] == result["deal_id"]


# =============================================================================
# Read-back of records stored without the fields
# =============================================================================


class TestLegacyReadBack:
    @pytest.mark.parametrize(
        ("deal_type", "at", "guaranteed"),
        [("PG", 3, True), ("PD", 3, False), ("PA", 1, False)],
    )
    def test_flat_record_gets_derived_values(self, deal_type, at, guaranteed):
        record = _flat_deal(deal_type)
        before = dict(record)
        deal = cm.internal_deal_to_shared_deal(record)
        assert deal.terms.guaranteed is guaranteed
        assert deal.openrtb_params.id == "DEMO-FLAT0001"
        assert deal.openrtb_params.at == at
        assert deal.openrtb_params.bidfloor.amount_micros == 20_000_000
        assert record == before

    def test_stored_guaranteed_flag_wins(self):
        deal = cm.internal_deal_to_shared_deal(_flat_deal("PG", guaranteed=False))
        assert deal.terms.guaranteed is False

    def test_stored_params_are_kept(self):
        stored = {"id": "DEMO-FLAT0001", "bidfloor": 7.5, "bidfloorcur": "USD", "at": 3}
        deal = cm.internal_deal_to_shared_deal(_flat_deal("PD", openrtb_params=stored))
        assert deal.openrtb_params.bidfloor.amount_micros == 7_500_000

    def test_quote_booked_record_is_unchanged(self):
        record = _flat_deal(
            "PD",
            terms={"impressions": 1, "flight_start": None, "flight_end": None, "guaranteed": False},
            openrtb_params={"id": "DEMO-FLAT0001", "bidfloor": 9.0, "bidfloorcur": "USD", "at": 3},
        )
        deal = cm.internal_deal_to_shared_deal(record)
        assert deal.terms.guaranteed is False
        assert deal.openrtb_params.bidfloor.amount_micros == 9_000_000

    @pytest.mark.parametrize(
        "record",
        [
            _flat_deal("PMP"),
            _flat_deal("PG", actual_price_cpm=None),
        ],
    )
    def test_no_params_derived_without_known_type_or_price(self, record):
        assert stored_deal_openrtb_params(record) is None

    def test_price_precision_is_kept(self):
        deal = cm.internal_deal_to_shared_deal(_flat_deal("PD", actual_price_cpm=12.345))
        assert deal.openrtb_params.bidfloor.amount_micros == 12_345_000


# =============================================================================
# Migrated deals and the generic export
# =============================================================================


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


def _migration_catalog():
    catalog = _mock_catalog()
    product = catalog["products"]["ctv-premium-sports"]
    catalog["products"]["ctv-premium-sports"] = product.model_copy(update={"floor_cpm": 15.0})
    return catalog


async def _migrate(mock_storage, old, **overrides):
    from ad_seller.services import deal_service

    mock_storage._store[f"deal:{old['deal_id']}"] = old
    with (
        patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
        patch("ad_seller.events.helpers.emit_event", AsyncMock()),
    ):
        result = await deal_service.migrate_deal(
            old["deal_id"], _migrate_request(**overrides), _migration_catalog()
        )
    return result["new_deal"], mock_storage._store[f"deal:{result['new_deal_id']}"]


async def _export(mock_storage, *deals):
    from ad_seller.services import deal_service

    mock_storage.list_deals = AsyncMock(return_value=list(deals))
    with patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)):
        exported = await deal_service.export_deals(format="generic")
    return {d["deal_id"]: d for d in exported["deals"]}


class TestMigratedDeals:
    @pytest.mark.parametrize(
        ("deal_type", "at", "guaranteed"),
        [("PG", 3, True), ("PD", 3, False), ("PA", 1, False)],
    )
    async def test_replacement_stores_params_and_guaranteed(
        self, mock_storage, deal_type, at, guaranteed
    ):
        new_deal, stored = await _migrate(mock_storage, _flat_deal(deal_type))
        params = stored["openrtb_params"]
        assert stored["guaranteed"] is guaranteed
        assert (params["id"], params["at"], params["bidfloor"], params["bidfloorcur"]) == (
            new_deal["deal_id"],
            at,
            20.0,
            "USD",
        )
        assert ("ext" in params) is guaranteed
        assert new_deal["openrtb_params"] == params

    async def test_replacement_export_matches_get(self, client, mock_storage):
        new_deal, stored = await _migrate(mock_storage, _flat_deal("PG"))
        exported = await _export(mock_storage, stored)
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            fetched = (await client.get(f"/api/v1/deals/{new_deal['deal_id']}")).json()["deal"]
        params = exported[new_deal["deal_id"]]["openrtb_params"]
        assert exported[new_deal["deal_id"]]["guaranteed"] is fetched["terms"]["guaranteed"] is True
        assert params["at"] == fetched["openrtb_params"]["at"] == 3
        assert (
            round(params["bidfloor"] * 1_000_000)
            == (fetched["openrtb_params"]["bidfloor"]["amount_micros"])
        )

    async def test_changed_terms_are_in_the_new_params(self, mock_storage):
        _, stored = await _migrate(
            mock_storage, _flat_deal("PG"), deal_type="PA", impressions=900_000
        )
        assert stored["migration_pricing"]["basis"] == "repriced"
        assert stored["guaranteed"] is False
        assert (stored["openrtb_params"]["at"], stored["openrtb_params"]["bidfloor"]) == (
            1,
            stored["actual_price_cpm"],
        )
        assert "ext" not in stored["openrtb_params"]

    async def test_pg_ext_carries_the_new_impressions(self, mock_storage):
        _, stored = await _migrate(mock_storage, _flat_deal("PG"), impressions=750_000)
        assert stored["openrtb_params"]["ext"] == {"guaranteed": True, "impressions": 750_000}

    async def test_old_params_are_not_carried_over(self, mock_storage):
        old = _flat_deal("PD", openrtb_params={"id": "DEMO-FLAT0001", "at": 1, "bidfloor": 99.0})
        new_deal, stored = await _migrate(mock_storage, old)
        assert stored["openrtb_params"]["id"] == new_deal["deal_id"]
        assert stored["openrtb_params"]["bidfloor"] == 20.0

    async def test_seats_become_the_wseat_allow_list(self, mock_storage):
        _, stored = await _migrate(mock_storage, _flat_deal("PD"), buyer_seat_ids=["seat-1"])
        assert stored["openrtb_params"]["wseat"] == ["seat-1"]

    async def test_unknown_type_is_carried_over_without_params(self, mock_storage):
        _, stored = await _migrate(mock_storage, _flat_deal("PMP"))
        assert stored["migration_pricing"]["basis"] == "carried_over"
        assert "openrtb_params" not in stored
        assert "guaranteed" not in stored

    async def test_unknown_type_cannot_be_repriced(self, mock_storage):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as refused:
            await _migrate(mock_storage, _flat_deal("PMP"), impressions=900_000)
        assert refused.value.detail["error"] == "invalid_deal_type"
        assert [k for k in mock_storage._store if k.startswith("deal:")] == ["deal:DEMO-FLAT0001"]

    async def test_deal_without_a_price_is_repriced_with_params(self, mock_storage):
        old = _flat_deal("PD", actual_price_cpm=None, pricing=None)
        _, stored = await _migrate(mock_storage, old)
        assert stored["migration_pricing"]["basis"] == "repriced"
        assert stored["openrtb_params"]["bidfloor"] == stored["actual_price_cpm"]


class TestGenericExport:
    async def test_older_flat_record_exports_derived_params(self, mock_storage):
        exported = await _export(mock_storage, _flat_deal("PG", buyer_seat_ids=["seat-1"]))
        params = exported["DEMO-FLAT0001"]["openrtb_params"]
        assert (params["at"], params["bidfloor"], params["wseat"]) == (3, 20.0, ["seat-1"])

    async def test_stored_params_get_the_derived_auction_type(self, mock_storage):
        record = _flat_deal("PA", openrtb_params={"id": "DEMO-FLAT0001", "at": 3, "bidfloor": 5.0})
        exported = await _export(mock_storage, record)
        assert exported["DEMO-FLAT0001"]["openrtb_params"]["at"] == 1
        assert record["openrtb_params"]["at"] == 3

    async def test_record_without_type_or_price_is_unchanged(self, mock_storage):
        record = _flat_deal("PMP")
        exported = await _export(mock_storage, record)
        assert "openrtb_params" not in exported["DEMO-FLAT0001"]


class TestLegacyReadBackSeats:
    def test_flat_record_seats_are_read_back_as_wseat(self):
        deal = cm.internal_deal_to_shared_deal(_flat_deal("PD", buyer_seat_ids=["seat-1"]))
        assert deal.openrtb_params.wseat == ["seat-1"]
