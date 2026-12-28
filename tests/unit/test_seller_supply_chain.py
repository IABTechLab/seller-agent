"""Seller identity and the OpenRTB SupplyChain object (issue #179).

``SELLER_DOMAIN`` is the selling system's canonical domain (``asi``),
``SELLER_ORGANIZATION_ID`` the seller's id in it (``sid``). A placeholder
identity is never published.
"""

import json
import logging
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.config import get_settings  # noqa: E402
from ad_seller.config.settings import Settings  # noqa: E402
from ad_seller.interfaces.api import contract_mappers as cm  # noqa: E402
from ad_seller.interfaces.api.main import app  # noqa: E402
from ad_seller.interfaces.api.routers.admin import get_supply_chain  # noqa: E402
from ad_seller.models.supply_chain import (  # noqa: E402
    SchainNode,
    build_seller_schain,
    describe_supply_chain,
    normalize_domain,
    published_schain,
)
from ad_seller.services import deal_service  # noqa: E402
from tests.unit.test_curated_deal import _catalog as _curated_catalog  # noqa: E402
from tests.unit.test_curated_deal import _curated_request  # noqa: E402
from tests.unit.test_curated_deal import _make_product as _curated_product  # noqa: E402
from tests.unit.test_deal_booking_endpoints import (  # noqa: E402
    _authenticate,
    _make_available_quote,
)
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402


def _settings(**overrides):
    fields = dict(
        seller_organization_id="pub-1",
        seller_organization_name="Example Publisher",
        seller_domain="pub.example",
        seller_type="PUBLISHER",
        sellers_json_path=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _sellers_json(tmp_path, sellers, **extra):
    path = tmp_path / "sellers.json"
    path.write_text(json.dumps({"version": "1.0", "sellers": sellers, **extra}))
    return str(path)


def _entry(seller_id, seller_type="PUBLISHER", **fields):
    return {
        "seller_id": seller_id,
        "name": f"Seller {seller_id}",
        "domain": f"{seller_id}.example",
        "seller_type": seller_type,
        **fields,
    }


@pytest.fixture
def identity_env(monkeypatch):
    """Real ``Settings`` with a configured seller identity."""
    monkeypatch.setenv("SELLER_ORGANIZATION_ID", "pub-1")
    monkeypatch.setenv("SELLER_ORGANIZATION_NAME", "Example Publisher")
    monkeypatch.setenv("SELLER_DOMAIN", "pub.example")
    monkeypatch.setenv("SELLERS_JSON_PATH", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def no_identity_env(monkeypatch):
    """Real ``Settings`` with no seller identity configured."""
    monkeypatch.setenv("SELLER_ORGANIZATION_ID", "")
    monkeypatch.setenv("SELLER_DOMAIN", "")
    monkeypatch.setenv("SELLERS_JSON_PATH", "")
    get_settings.cache_clear()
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
    storage._store = store
    return storage


@pytest.fixture
def client():
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


# =============================================================================
# SELLER_DOMAIN
# =============================================================================


class TestSellerDomain:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("pub.example", "pub.example"),
            (" Pub.Example ", "pub.example"),
            ("a.b.c.example", "a.b.c.example"),
        ],
    )
    def test_valid_domains_are_normalized(self, value, expected):
        assert normalize_domain(value) == expected

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_blank_is_none(self, value):
        assert normalize_domain(value) is None

    @pytest.mark.parametrize(
        "value",
        [
            "https://pub.example",
            "pub.example/path",
            "pub.example:8080",
            "pub example",
            "localhost",
            "-pub.example",
            "pub-.example",
            "pub..example",
            123,
            True,
            ["pub.example"],
        ],
    )
    def test_invalid_domains_are_rejected(self, value):
        with pytest.raises(ValueError):
            normalize_domain(value)

    def test_setting_is_normalized(self, monkeypatch):
        monkeypatch.setenv("SELLER_DOMAIN", "PUB.Example")
        assert Settings(_env_file=None).seller_domain == "pub.example"

    def test_invalid_setting_stops_startup(self, monkeypatch):
        monkeypatch.setenv("SELLER_DOMAIN", "https://pub.example/")
        with pytest.raises(ValidationError):
            Settings(_env_file=None)

    @pytest.mark.parametrize(
        ("org_id", "domain", "warns"),
        [("pub-1", "pub.example", False), ("", "pub.example", True), ("pub-1", "", True)],
    )
    def test_incomplete_identity_warns(self, monkeypatch, caplog, org_id, domain, warns):
        monkeypatch.setenv("SELLER_ORGANIZATION_ID", org_id)
        monkeypatch.setenv("SELLER_DOMAIN", domain)
        with caplog.at_level(logging.WARNING, logger="ad_seller.config.settings"):
            Settings(_env_file=None)
        assert ("Seller identity is incomplete" in caplog.text) is warns


# =============================================================================
# build_seller_schain
# =============================================================================


class TestBuildSellerSchain:
    def test_configured_identity_is_a_single_complete_node(self):
        assert build_seller_schain(_settings()) == {
            "ver": "1.0",
            "complete": 1,
            "nodes": [
                {
                    "asi": "pub.example",
                    "sid": "pub-1",
                    "hp": 1,
                    "name": "Example Publisher",
                    "domain": "pub.example",
                }
            ],
        }

    @pytest.mark.parametrize(
        "overrides",
        [
            {"seller_domain": None},
            {"seller_organization_id": None},
            {"seller_organization_id": ""},
            {"seller_domain": None, "seller_organization_id": None},
        ],
    )
    def test_incomplete_identity_publishes_no_schain(self, overrides):
        assert build_seller_schain(_settings(**overrides)) is None

    def test_extra_nodes_follow_the_seller(self):
        curator = SchainNode(asi="curator.example", sid="cur-1", hp=1)
        schain = build_seller_schain(_settings(), [curator])
        assert [n["asi"] for n in schain["nodes"]] == ["pub.example", "curator.example"]

    def test_settings_without_identity_attributes_are_tolerated(self):
        assert build_seller_schain(SimpleNamespace()) is None

    def test_sellers_json_supplies_only_this_sellers_entry(self, tmp_path):
        path = _sellers_json(
            tmp_path, [_entry("other-1"), _entry("pub-1"), _entry("other-2", "INTERMEDIARY")]
        )
        schain = build_seller_schain(_settings(sellers_json_path=path))
        assert schain["complete"] == 1
        assert schain["nodes"] == [
            {
                "asi": "pub.example",
                "sid": "pub-1",
                "hp": 1,
                "name": "Seller pub-1",
                "domain": "pub-1.example",
            }
        ]

    @pytest.mark.parametrize(("seller_type", "complete"), [("INTERMEDIARY", 0), ("BOTH", 0)])
    def test_non_publisher_entry_is_an_incomplete_chain(self, tmp_path, seller_type, complete):
        path = _sellers_json(tmp_path, [_entry("pub-1", seller_type)])
        assert build_seller_schain(_settings(sellers_json_path=path))["complete"] == complete

    def test_confidential_entry_omits_name_and_domain(self, tmp_path):
        path = _sellers_json(
            tmp_path,
            [{"seller_id": "pub-1", "seller_type": "PUBLISHER", "is_confidential": 1}],
        )
        node = build_seller_schain(_settings(sellers_json_path=path))["nodes"][0]
        assert node == {"asi": "pub.example", "sid": "pub-1", "hp": 1}

    def test_seller_missing_from_sellers_json_falls_back_to_settings(self, tmp_path, caplog):
        path = _sellers_json(tmp_path, [_entry("other-1")])
        with caplog.at_level(logging.WARNING):
            schain = build_seller_schain(_settings(sellers_json_path=path))
        assert schain["nodes"][0]["name"] == "Example Publisher"
        assert "not listed in sellers.json" in caplog.text

    @pytest.mark.parametrize("content", ["{not json", json.dumps({"sellers": [{"x": 1}]})])
    def test_unreadable_sellers_json_falls_back_to_settings(self, tmp_path, caplog, content):
        path = tmp_path / "sellers.json"
        path.write_text(content)
        with caplog.at_level(logging.WARNING):
            schain = build_seller_schain(_settings(sellers_json_path=str(path)))
        assert schain["nodes"][0]["sid"] == "pub-1"
        assert "Could not read sellers.json" in caplog.text

    def test_missing_sellers_json_falls_back_to_settings(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            schain = build_seller_schain(_settings(sellers_json_path=str(tmp_path / "absent.json")))
        assert schain["nodes"][0]["sid"] == "pub-1"
        assert "sellers.json not found" in caplog.text


# =============================================================================
# /api/v1/supply-chain and MCP get_supply_chain
# =============================================================================


class TestSupplyChainDescription:
    async def test_rest_reports_the_configured_identity(self):
        with patch("ad_seller.config.get_settings", return_value=_settings()):
            body = await get_supply_chain()
        assert (body.seller_id, body.seller_name, body.domain) == (
            "pub-1",
            "Example Publisher",
            "pub.example",
        )
        assert [(n.asi, n.sid) for n in body.schain] == [("pub.example", "pub-1")]

    async def test_rest_and_mcp_describe_the_same_identity(self, tmp_path):
        from ad_seller.interfaces.mcp_server import get_supply_chain as mcp_get_supply_chain

        settings = _settings(sellers_json_path=_sellers_json(tmp_path, [_entry("pub-1")]))
        with (
            patch("ad_seller.config.get_settings", return_value=settings),
            patch("ad_seller.interfaces.mcp_server._get_settings", return_value=settings),
        ):
            rest = (await get_supply_chain()).model_dump()
            mcp = json.loads(await mcp_get_supply_chain())
        assert rest == mcp == describe_supply_chain(settings)

    def test_unconfigured_identity_has_an_empty_chain(self):
        description = describe_supply_chain(_settings(seller_domain=None))
        assert description["schain"] == []
        assert "demo-publisher" not in json.dumps(description)


class TestMcpSetPublisherIdentity:
    async def _set(self, **args):
        from ad_seller.interfaces import mcp_server

        writes = MagicMock()
        with (
            patch.object(mcp_server, "_deny_unless_operator", AsyncMock(return_value=None)),
            patch.object(mcp_server, "_update_env", writes),
        ):
            result = json.loads(await mcp_server.set_publisher_identity(**args))
        return result, writes

    async def test_valid_domain_is_written_normalized(self):
        result, writes = await self._set(name="Example Publisher", domain="Pub.Example")
        assert result["status"] == "updated"
        writes.assert_any_call("SELLER_DOMAIN", "pub.example")

    async def test_invalid_domain_writes_nothing(self):
        result, writes = await self._set(name="Example Publisher", domain="https://pub.example/x")
        assert result["error"] == "invalid_domain"
        writes.assert_not_called()


# =============================================================================
# Deals, products and quotes carry the configured identity
# =============================================================================


class TestDealsCarryTheSupplyChain:
    async def test_quote_booked_deal_has_schain_on_store_and_wire(
        self, identity_env, client, mock_storage
    ):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            booked = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-schain", "quote_id": quote["quote_id"]},
            )
            deal_id = booked.json()["deal"]["deal_id"]
            fetched = await client.get(f"/api/v1/deals/{deal_id}")
        assert booked.status_code == 200, booked.text
        stored = mock_storage._store[f"deal:{deal_id}"]["schain"]
        assert stored["nodes"][0]["asi"] == "pub.example"
        assert booked.json()["deal"]["supply_chain"]["nodes"][0]["sid"] == "pub-1"
        assert fetched.json()["deal"]["supply_chain"] == booked.json()["deal"]["supply_chain"]

    async def test_quote_booked_deal_without_identity_has_no_schain(
        self, no_identity_env, client, mock_storage
    ):
        quote = _make_available_quote()
        mock_storage._store[f"quote:{quote['quote_id']}"] = quote
        _authenticate()
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            booked = await client.post(
                "/api/v1/deals",
                json={"idempotency_key": "idem-noschain", "quote_id": quote["quote_id"]},
            )
        assert booked.status_code == 200, booked.text
        assert booked.json()["deal"]["supply_chain"] is None

    async def test_curated_deal_chain_is_publisher_then_curator(self, identity_env, mock_storage):
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
        ):
            result = await deal_service.create_curated_deal(
                _curated_request(product_id="ctv-premium-sports"),
                _curated_catalog(_curated_product()),
            )
        nodes = result["schain"]["nodes"]
        assert nodes[0] == {
            "asi": "pub.example",
            "sid": "pub-1",
            "hp": 1,
            "name": "Example Publisher",
            "domain": "pub.example",
        }
        assert nodes[1]["sid"] == "agent-range"

    def test_legacy_deal_without_schain_still_maps(self):
        deal = cm.internal_deal_to_shared_deal(
            {"deal_id": "D-1", "deal_type": "PD", "product_id": "p", "status": "confirmed"}
        )
        assert deal.supply_chain is None

    def test_product_and_quote_carry_the_configured_seller_id(self, identity_env):
        from ad_seller.models.flow_state import ProductDefinition
        from ad_seller.models.quotes import QuoteResponse

        product = cm.internal_product_to_shared(
            ProductDefinition(product_id="p", name="P", inventory_type="display", base_cpm=10.0)
        )
        assert product.seller_organization_id == "pub-1"
        assert QuoteResponse.model_fields["seller_id"].get_default(call_default_factory=True) == (
            "pub-1"
        )


# =============================================================================
# Placeholder name and an unknown seller type
# =============================================================================


class TestPlaceholderName:
    def test_default_name_is_left_out(self):
        settings = _settings(seller_organization_name="Default Publisher")

        node = build_seller_schain(settings)["nodes"][0]

        assert "name" not in node
        assert describe_supply_chain(settings)["seller_name"] is None

    def test_configured_name_is_kept(self):
        assert build_seller_schain(_settings())["nodes"][0]["name"] == "Example Publisher"

    def test_sellers_json_name_replaces_the_placeholder(self, tmp_path):
        path = _sellers_json(tmp_path, [_entry("pub-1")])
        settings = _settings(seller_organization_name="Default Publisher", sellers_json_path=path)

        assert build_seller_schain(settings)["nodes"][0]["name"] == "Seller pub-1"

    def test_real_settings_default_is_left_out(self, identity_env, monkeypatch):
        monkeypatch.delenv("SELLER_ORGANIZATION_NAME", raising=False)

        settings = Settings(_env_file=None)

        assert settings.seller_organization_name == "Default Publisher"
        assert "name" not in build_seller_schain(settings)["nodes"][0]


class TestSellerTypeAndComplete:
    def test_unknown_type_is_not_claimed_complete(self):
        settings = _settings(seller_type=None)

        schain = build_seller_schain(settings)
        described = describe_supply_chain(settings)

        assert schain["complete"] == 0
        assert (described["seller_type"], described["is_direct"]) == (None, False)
        assert described["schain"][0]["seller_type"] is None

    @pytest.mark.parametrize(
        ("seller_type", "complete", "direct"),
        [("PUBLISHER", 1, True), ("INTERMEDIARY", 0, False), ("BOTH", 0, False)],
    )
    def test_seller_type_setting_decides_complete(self, seller_type, complete, direct):
        settings = _settings(seller_type=seller_type)

        assert build_seller_schain(settings)["complete"] == complete
        assert describe_supply_chain(settings)["is_direct"] is direct

    @pytest.mark.parametrize(
        ("setting", "entry_type", "complete"),
        [
            ("INTERMEDIARY", "PUBLISHER", 1),
            ("PUBLISHER", "INTERMEDIARY", 0),
            (None, "PUBLISHER", 1),
        ],
    )
    def test_sellers_json_overrides_the_setting(self, tmp_path, setting, entry_type, complete):
        path = _sellers_json(tmp_path, [_entry("pub-1", entry_type)])

        schain = build_seller_schain(_settings(seller_type=setting, sellers_json_path=path))

        assert schain["complete"] == complete

    async def test_rest_reports_an_unknown_type(self):
        with patch("ad_seller.config.get_settings", return_value=_settings(seller_type=None)):
            body = await get_supply_chain()

        assert (body.seller_type, body.is_direct) == (None, False)
        assert body.schain[0].seller_type is None


class TestSellerTypeSetting:
    @pytest.mark.parametrize(
        ("raw", "normalized"),
        [
            ("publisher", "PUBLISHER"),
            (" Intermediary ", "INTERMEDIARY"),
            ("BOTH", "BOTH"),
            ("", None),
        ],
    )
    def test_accepted_values(self, identity_env, monkeypatch, raw, normalized):
        monkeypatch.setenv("SELLER_TYPE", raw)

        assert Settings(_env_file=None).seller_type == normalized

    @pytest.mark.parametrize("raw", ["OWNER", "reseller", "PUB"])
    def test_invalid_value_stops_startup(self, identity_env, monkeypatch, raw):
        monkeypatch.setenv("SELLER_TYPE", raw)

        with pytest.raises(ValidationError, match="SELLER_TYPE must be one of"):
            Settings(_env_file=None)


# =============================================================================
# Deals stored before the seller identity was configurable
# =============================================================================

_PLACEHOLDER_NODE = {
    "asi": "demo-publisher.example.com",
    "sid": "default",
    "hp": 1,
    "name": "Demo Publisher",
    "domain": "demo-publisher.example.com",
}
_CURATOR_NODE = {
    "asi": "curator.example",
    "sid": "agent-range",
    "hp": 1,
    "name": "Range",
    "domain": "curator.example",
}
_CONFIGURED_SCHAIN = {
    "ver": "1.0",
    "complete": 1,
    "nodes": [
        {"asi": "pub.example", "sid": "pub-1", "hp": 1, "domain": "pub.example"},
        _CURATOR_NODE,
    ],
}


def _legacy_schain(*extra_nodes):
    return {"ver": "1.0", "complete": 1, "nodes": [_PLACEHOLDER_NODE, *extra_nodes]}


def _stored_deal(deal_id, schain):
    deal = {
        "deal_id": deal_id,
        "deal_type": "PD",
        "status": "confirmed",
        "product_id": "ctv-premium-sports",
        "actual_price_cpm": 20.0,
        "impressions": 100_000,
        "flight_start": "2099-01-01",
        "flight_end": "2099-01-31",
    }
    if schain is not ...:
        deal["schain"] = schain
    return deal


class TestPublishedSchain:
    @pytest.mark.parametrize(
        "schain",
        [
            _legacy_schain(),
            _legacy_schain(_CURATOR_NODE),
            {"nodes": [{**_CURATOR_NODE, "domain": "demo-publisher.example.com"}]},
            {"nodes": [_CURATOR_NODE, _PLACEHOLDER_NODE]},
        ],
        ids=["single-node", "curated", "placeholder-domain-only", "placeholder-later-node"],
    )
    def test_chain_with_a_placeholder_node_is_withheld_whole(self, schain):
        assert published_schain(schain) is None

    @pytest.mark.parametrize(
        "schain",
        [None, {}, {"nodes": []}, {"nodes": None}, [], "schain", {"nodes": "x"}, {"nodes": [1]}],
        ids=[
            "none",
            "empty",
            "no-nodes",
            "null-nodes",
            "list",
            "string",
            "nodes-string",
            "node-int",
        ],
    )
    def test_missing_or_malformed_chain_is_none(self, schain):
        assert published_schain(schain) is None

    def test_configured_chain_is_unchanged(self):
        assert published_schain(_CONFIGURED_SCHAIN) == _CONFIGURED_SCHAIN

    def test_sid_default_alone_is_not_a_placeholder(self):
        schain = {"nodes": [{**_CURATOR_NODE, "sid": "default"}]}
        assert published_schain(schain) == schain


class TestPreUpgradeDealsPublishNoPlaceholder:
    @pytest.mark.parametrize(
        "schain", [_legacy_schain(), _legacy_schain(_CURATOR_NODE)], ids=["template", "curated"]
    )
    def test_wire_deal_has_no_supply_chain(self, schain):
        deal = cm.internal_deal_to_shared_deal(_stored_deal("D-OLD", schain))
        assert deal.supply_chain is None

    def test_wire_deal_keeps_a_configured_chain(self):
        deal = cm.internal_deal_to_shared_deal(_stored_deal("D-NEW", _CONFIGURED_SCHAIN))
        assert deal.supply_chain.model_dump(exclude_none=True)["nodes"][0]["asi"] == "pub.example"

    async def test_get_deal_has_no_placeholder(self, client, mock_storage):
        mock_storage._store["deal:D-OLD"] = _stored_deal("D-OLD", _legacy_schain())
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.get("/api/v1/deals/D-OLD")
        assert resp.status_code == 200, resp.text
        assert resp.json()["deal"]["supply_chain"] is None
        assert "demo-publisher" not in resp.text

    async def test_generic_export_withholds_only_placeholder_chains(self, mock_storage):
        deals = [
            _stored_deal("D-OLD", _legacy_schain()),
            _stored_deal("D-NEW", _CONFIGURED_SCHAIN),
            _stored_deal("D-NONE", ...),
        ]
        mock_storage.list_deals = AsyncMock(return_value=deals)
        with patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)):
            exported = await deal_service.export_deals(format="generic")
        by_id = {d["deal_id"]: d for d in exported["deals"]}
        assert by_id["D-OLD"]["schain"] is None
        assert by_id["D-NEW"]["schain"] == _CONFIGURED_SCHAIN
        assert "schain" not in by_id["D-NONE"]
        assert deals[0]["schain"] == _legacy_schain()

    @pytest.mark.parametrize(
        ("schain", "expected"),
        [(_legacy_schain(_CURATOR_NODE), None), (_CONFIGURED_SCHAIN, _CONFIGURED_SCHAIN)],
        ids=["placeholder", "configured"],
    )
    async def test_migration_carries_only_a_publishable_chain(self, mock_storage, schain, expected):
        mock_storage._store["deal:D-OLD"] = _stored_deal("D-OLD", schain)
        request = SimpleNamespace(
            deal_type=None,
            product_id=None,
            max_cpm=None,
            impressions=None,
            flight_start=None,
            flight_end=None,
            buyer_seat_ids=None,
            reason="replace",
        )
        with (
            patch("ad_seller.storage.factory.get_storage", AsyncMock(return_value=mock_storage)),
            patch("ad_seller.events.helpers.emit_event", AsyncMock()),
        ):
            result = await deal_service.migrate_deal("D-OLD", request, _mock_catalog())
        assert result["new_deal"]["schain"] == expected
        assert mock_storage._store[f"deal:{result['new_deal_id']}"]["schain"] == expected
