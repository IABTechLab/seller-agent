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
        assert cm._deal_openrtb_params(record) is None

    def test_price_precision_is_kept(self):
        deal = cm.internal_deal_to_shared_deal(_flat_deal("PD", actual_price_cpm=12.345))
        assert deal.openrtb_params.bidfloor.amount_micros == 12_345_000
