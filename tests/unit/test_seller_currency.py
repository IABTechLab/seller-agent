"""The seller prices in one ISO 4217 currency, ``DEFAULT_CURRENCY`` (issue #146).

Every published price carries that code, and amounts supplied in any
other currency are rejected rather than converted or relabelled.
"""

import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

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
from ad_seller.engines.pricing_rules_engine import PricingRulesEngine  # noqa: E402
from ad_seller.interfaces.api import deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.interfaces.api.schemas import RateCardEntry  # noqa: E402
from ad_seller.models.buyer_identity import BuyerContext, BuyerIdentity  # noqa: E402
from ad_seller.models.core import DealType, PricingModel  # noqa: E402
from ad_seller.models.currency import (  # noqa: E402
    CurrencyMismatchError,
    ensure_seller_currency,
    format_price,
    format_price_range,
    normalize_currency_code,
)
from ad_seller.models.flow_state import ProductDefinition  # noqa: E402
from ad_seller.models.media_kit import Package, PackageLayer, PackageStatus  # noqa: E402
from ad_seller.models.pricing_tiers import TieredPricingConfig  # noqa: E402
from ad_seller.services import catalog_service, quote_service, rate_card_service  # noqa: E402

INVALID_CODES = ["euro", "EU", "EURO", "", "   ", "12A", "G B", 123, None, True, ["GBP"], {"c": 1}]


@pytest.fixture
def seller_currency(monkeypatch):
    """Run the test with a real ``Settings`` whose DEFAULT_CURRENCY is GBP."""
    monkeypatch.setenv("DEFAULT_CURRENCY", "GBP")
    get_settings.cache_clear()
    yield "GBP"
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
    storage.get_negotiation = AsyncMock(side_effect=lambda pid: store.get(f"negotiation:{pid}"))
    storage._store = store
    return storage


@pytest.fixture
def client():
    app.dependency_overrides[_get_optional_api_key_record] = lambda: None
    app.dependency_overrides[deps._require_operator_api_key_record] = lambda: None
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield c
    app.dependency_overrides.clear()


@pytest.fixture
def negotiation_client(client, mock_storage):
    from types import SimpleNamespace

    app.dependency_overrides[_get_optional_api_key_record] = lambda: SimpleNamespace(
        identity=BuyerIdentity(agency_id="currency-buyer")
    )
    owner = {"negotiation_owner": "agency:currency-buyer"}
    mock_storage._store["quote_history:qt-any"] = owner
    mock_storage.get_proposal = AsyncMock(
        side_effect=lambda pid: owner if pid == "prop-1" else None
    )
    return client


def _product(product_id="disp-1", base_cpm=12.0, floor_cpm=8.0, inventory_type="display"):
    return ProductDefinition(
        product_id=product_id,
        name="Display",
        inventory_type=inventory_type,
        supported_deal_types=[DealType.PREFERRED_DEAL, DealType.PROGRAMMATIC_GUARANTEED],
        supported_pricing_models=[PricingModel.CPM],
        base_cpm=base_cpm,
        floor_cpm=floor_cpm,
        minimum_impressions=10_000,
    )


def _catalog(*products):
    products = products or (_product(),)
    return {
        "products": {p.product_id: p for p in products},
        "inventory_types": sorted({p.inventory_type for p in products}),
    }


def _public():
    return BuyerContext(identity=BuyerIdentity(), is_authenticated=False)


def _item(item_id, currency=None):
    raw = {"floor_price_cpm": 10.0}
    if currency is not None:
        raw["currency"] = currency
    item = SimpleNamespace(id=item_id, name=f"Item {item_id}", sizes=[], raw=raw)
    return item


def _quote_body(**overrides):
    body = {
        "product_id": "disp-1",
        "deal_type": "PD",
        "impressions": 100_000,
        "flight_start": "2027-01-04",
        "flight_end": "2027-01-31",
        "idempotency_key": "idem-currency-1",
    }
    body.update(overrides)
    return body


# =============================================================================
# Currency codes
# =============================================================================


class TestNormalizeCurrencyCode:
    @pytest.mark.parametrize("value", ["GBP", "gbp", " gbp ", "Usd"])
    def test_valid_codes_are_upper_cased(self, value):
        assert normalize_currency_code(value) == value.strip().upper()

    @pytest.mark.parametrize("value", INVALID_CODES)
    def test_invalid_codes_are_rejected(self, value):
        with pytest.raises(ValueError):
            normalize_currency_code(value)


class TestSettingsDefaultCurrency:
    def test_defaults_to_usd(self, monkeypatch):
        monkeypatch.delenv("DEFAULT_CURRENCY", raising=False)
        assert Settings(_env_file=None).default_currency == "USD"

    def test_lower_case_setting_is_normalized(self, monkeypatch):
        monkeypatch.setenv("DEFAULT_CURRENCY", "gbp")
        assert Settings(_env_file=None).default_currency == "GBP"

    @pytest.mark.parametrize("value", ["euro", "EU", "", "   ", "123"])
    def test_invalid_setting_fails_at_startup(self, monkeypatch, value):
        monkeypatch.setenv("DEFAULT_CURRENCY", value)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


class TestEnsureSellerCurrency:
    def test_seller_currency_is_accepted(self, seller_currency):
        assert ensure_seller_currency("gbp") == "GBP"

    def test_other_currency_is_a_mismatch(self, seller_currency):
        with pytest.raises(CurrencyMismatchError) as exc:
            ensure_seller_currency("JPY")
        assert exc.value.supplied == "JPY"
        assert exc.value.expected == "GBP"


class TestFormatting:
    def test_usd_keeps_dollar_formatting(self):
        assert format_price(12.5, "USD") == "$12.50"
        assert format_price(1.0, "USD", None) == "$1.0"
        assert format_price_range(10, 14, "USD") == "$10-$14"

    def test_other_currencies_use_the_iso_code(self):
        assert format_price(12.5, "GBP") == "12.50 GBP"
        assert format_price(1500, "JPY", 0) == "1500 JPY"
        assert format_price_range(10, 14, "GBP") == "10-14 GBP"

    @pytest.mark.parametrize("code", ["JPY", "KRW", "CLP", "ISK", "VND", "XOF"])
    def test_zero_decimal_currencies_print_without_decimals(self, code):
        assert format_price(1200, code) == f"1200 {code}"
        assert format_price(1200.4, code, 4) == f"1200 {code}"
        assert format_price_range(1000.0, 1400.0, code, 2) == f"1000-1400 {code}"

    def test_other_currencies_keep_the_requested_decimals(self):
        assert format_price(1200, "EUR") == "1200.00 EUR"
        assert format_price(12.345, "KWD", 3) == "12.345 KWD"
        assert format_price(12.5, "USD", 0) == "$12"
        assert format_price_range(10, 14, "USD", 2) == "$10.00-$14.00"

    def test_unformatted_amount_is_left_exact(self):
        assert format_price(1200.5, "JPY", None) == "1200.5 JPY"


# =============================================================================
# Pricing engine and models follow the seller currency
# =============================================================================


class TestPricingFollowsSellerCurrency:
    def test_models_default_to_seller_currency(self, seller_currency):
        assert TieredPricingConfig(seller_organization_id="s").default_currency == "GBP"
        assert _product().currency == "GBP"
        assert Package(package_id="p", name="P", layer=PackageLayer.CURATED).currency == "GBP"
        assert RateCardEntry(inventory_type="display", base_cpm=10.0).currency == "GBP"

    def test_engine_decision_and_rationale_use_seller_currency(self, seller_currency):
        engine = PricingRulesEngine(TieredPricingConfig(seller_organization_id="s"))
        decision = engine.calculate_price(product_id="disp-1", base_price=12.0, buyer_context=None)
        assert decision.currency == "GBP"
        assert "Base price: 12.00 GBP CPM" in decision.rationale
        assert "$" not in decision.rationale

    def test_public_price_range_uses_seller_currency(self, seller_currency):
        engine = PricingRulesEngine(TieredPricingConfig(seller_organization_id="s"))
        display = engine.get_price_display(12.0)
        assert display["currency"] == "GBP"
        assert display["display"].endswith("GBP CPM")
        assert "$" not in display["display"]

    def test_rejection_reasons_use_seller_currency(self, seller_currency):
        engine = PricingRulesEngine(TieredPricingConfig(seller_organization_id="s"))
        acceptable, reason = engine.is_price_acceptable(offered_price=5.0, product_floor=8.0)
        assert acceptable is False
        assert reason == "Below product floor (8.0 GBP CPM)"

    def test_default_usd_output_is_unchanged(self, monkeypatch):
        monkeypatch.delenv("DEFAULT_CURRENCY", raising=False)
        get_settings.cache_clear()
        try:
            engine = PricingRulesEngine(TieredPricingConfig(seller_organization_id="s"))
            decision = engine.calculate_price(
                product_id="disp-1", base_price=12.0, buyer_context=None
            )
            assert decision.currency == "USD"
            assert "Base price: $12.00 CPM" in decision.rationale
            assert engine.get_price_display(45.0)["display"] == "$36-$54 CPM"
        finally:
            get_settings.cache_clear()

    async def test_quote_is_priced_in_seller_currency(self, seller_currency, mock_storage):
        request = SimpleNamespace(**_quote_body(), target_cpm=None)
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            quote = await quote_service.create_quote(request, _public(), _catalog())
        assert quote["pricing"]["currency"] == "GBP"
        stored = mock_storage._store[f"quote:{quote['quote_id']}"]
        assert stored["pricing"]["currency"] == "GBP"


# =============================================================================
# Catalog rows in another currency are left out
# =============================================================================


@pytest.fixture
async def package_storage(tmp_path):
    from ad_seller.storage.sqlite_backend import SQLiteBackend

    backend = SQLiteBackend(f"sqlite:///{tmp_path}/packages.db")
    await backend.connect()
    yield backend
    await backend.disconnect()


async def _store_package(storage, package_id, currency=None, **fields):
    data = Package(
        package_id=package_id,
        name=f"Sports {package_id}",
        layer=PackageLayer.CURATED,
        status=PackageStatus.ACTIVE,
        base_price=20.0,
        tags=["sports"],
        **fields,
    ).model_dump(mode="json")
    if currency is None:
        del data["currency"]
    else:
        data["currency"] = currency
    await storage.set_package(package_id, data)


def _media_kit(storage):
    from ad_seller.engines.media_kit_service import MediaKitService

    config = TieredPricingConfig(seller_organization_id="s")
    return MediaKitService(storage, PricingRulesEngine(config))


def _agency():
    return BuyerContext(
        identity=BuyerIdentity(agency_id="ag-1", seat_id="s-1"), is_authenticated=True
    )


@pytest.fixture(autouse=True)
def _fresh_package_reports():
    from ad_seller.engines import media_kit_service

    media_kit_service._reported_foreign_packages.clear()
    yield
    media_kit_service._reported_foreign_packages.clear()


class TestPackageCurrency:
    async def test_left_out_package_is_logged_once_as_a_warning(
        self, seller_currency, package_storage, caplog
    ):
        await _store_package(package_storage, "usd", "USD")
        service = _media_kit(package_storage)

        await service.list_packages_public()
        await service.list_packages_public()
        await service.get_package_public("usd")

        records = [r for r in caplog.records if "usd left out" in r.getMessage()]
        assert [r.levelname for r in records] == ["WARNING"]

    @pytest.mark.parametrize("supplied", ["GBP", "gbp", " gbp "])
    async def test_update_keeps_the_seller_currency(
        self, seller_currency, package_storage, supplied
    ):
        await _store_package(package_storage, "gbp", "GBP")
        service = _media_kit(package_storage)

        updated = await service.update_package("gbp", {"currency": supplied})

        assert updated.currency == "GBP"
        assert [p.package_id for p in await service.list_packages_public()] == ["gbp"]

    @pytest.mark.parametrize(
        ("supplied", "message"),
        [
            ("USD", "does not match the seller currency GBP"),
            ("pounds", "ISO 4217"),
            ("", "ISO 4217"),
            (826, "ISO 4217"),
            (None, "ISO 4217"),
        ],
    )
    async def test_update_to_another_currency_is_refused(
        self, seller_currency, package_storage, supplied, message
    ):
        from fastapi import HTTPException

        await _store_package(package_storage, "gbp", "GBP")
        service = _media_kit(package_storage)

        with pytest.raises(HTTPException) as refused:
            await service.update_package("gbp", {"currency": supplied})

        assert refused.value.status_code == 422
        assert message in str(refused.value.detail)
        assert (await package_storage.get_package("gbp"))["currency"] == "GBP"
        assert [p.package_id for p in await service.list_packages_public()] == ["gbp"]

    async def test_update_route_refuses_another_currency(
        self, seller_currency, package_storage, client
    ):
        await _store_package(package_storage, "gbp", "GBP")
        with patch(
            "ad_seller.storage.factory.get_storage", AsyncMock(return_value=package_storage)
        ):
            resp = await client.put("/packages/gbp", json={"currency": "usd"})
            listed = await client.get("/media-kit/packages")

        assert resp.status_code == 422, resp.text
        assert [p["package_id"] for p in listed.json()["packages"]] == ["gbp"]

    async def test_packages_in_another_currency_are_left_out(
        self, seller_currency, package_storage, caplog
    ):
        await _store_package(package_storage, "gbp", "GBP")
        await _store_package(package_storage, "usd", "USD")
        await _store_package(package_storage, "legacy")
        service = _media_kit(package_storage)

        public = await service.list_packages_public()
        authed = await service.list_packages_authenticated(_agency())
        found = await service.search_packages("sports")

        assert [p.package_id for p in public] == ["gbp"]
        assert [(p.package_id, p.currency) for p in authed] == [("gbp", "GBP")]
        assert [p.package_id for p in found] == ["gbp"]
        assert "usd left out: priced in USD" in caplog.text
        assert "legacy left out: priced in USD" in caplog.text

    @pytest.mark.parametrize("package_id", ["usd", "legacy"])
    async def test_single_package_in_another_currency_is_not_found(
        self, seller_currency, package_storage, package_id
    ):
        await _store_package(package_storage, "usd", "USD")
        await _store_package(package_storage, "legacy")
        service = _media_kit(package_storage)

        assert await service.get_package_public(package_id) is None
        assert await service.get_package_authenticated(package_id, _agency()) is None

    async def test_stored_records_are_not_rewritten(self, seller_currency, package_storage):
        await _store_package(package_storage, "legacy")
        service = _media_kit(package_storage)

        await service.list_packages_public()
        updated = await service.update_package("legacy", {"name": "Renamed"})

        assert updated.currency == "USD"
        assert (await package_storage.get_package("legacy"))["currency"] == "USD"

    async def test_usd_seller_still_lists_legacy_packages(self, monkeypatch, package_storage):
        monkeypatch.delenv("DEFAULT_CURRENCY", raising=False)
        get_settings.cache_clear()
        try:
            await _store_package(package_storage, "legacy")
            service = _media_kit(package_storage)

            public = await service.list_packages_public()
            detail = await service.get_package_authenticated("legacy", _agency())
        finally:
            get_settings.cache_clear()

        assert [p.package_id for p in public] == ["legacy"]
        assert public[0].price_range.startswith("$")
        assert detail.currency == "USD"

    async def test_routes_leave_them_out(self, seller_currency, package_storage, client):
        await _store_package(package_storage, "gbp", "GBP")
        await _store_package(package_storage, "usd", "USD")
        with patch(
            "ad_seller.storage.factory.get_storage", AsyncMock(return_value=package_storage)
        ):
            listed = await client.get("/media-kit/packages")
            usd = await client.get("/media-kit/packages/usd")
            gbp = await client.get("/media-kit/packages/gbp")
            searched = await client.post("/media-kit/search", json={"query": "sports"})

        assert [p["package_id"] for p in listed.json()["packages"]] == ["gbp"]
        assert (usd.status_code, gbp.status_code) == (404, 200)
        assert gbp.json()["price_range"].endswith("GBP CPM")
        assert [p["package_id"] for p in searched.json()["results"]] == ["gbp"]


class TestCatalogCurrency:
    def test_items_without_or_with_matching_currency_are_kept(self, seller_currency):
        items = [_item("a"), _item("b", "GBP"), _item("c", "gbp")]
        assert [i.id for i in catalog_service.items_in_seller_currency(items)] == ["a", "b", "c"]

    def test_items_in_other_or_invalid_currency_are_left_out(self, seller_currency, caplog):
        items = [_item("keep", "GBP"), _item("foreign", "JPY"), _item("bad", "usdollars")]
        kept = catalog_service.items_in_seller_currency(items)
        assert [i.id for i in kept] == ["keep"]
        assert "foreign" in caplog.text
        assert "bad" in caplog.text

    def test_csv_catalog_build_publishes_only_seller_currency_rows(
        self, seller_currency, tmp_path, monkeypatch
    ):
        (tmp_path / "inventory.csv").write_text(
            "id,name,parent_id,status,sizes,ad_formats,inventory_type,floor_price_cpm,currency\n"
            "row-gbp,Home Display,,ACTIVE,300x250,banner,display,12.00,GBP\n"
            "row-none,Article Display,,ACTIVE,300x250,banner,display,9.00,\n"
            "row-jpy,Foreign Display,,ACTIVE,300x250,banner,display,1500,JPY\n"
        )
        monkeypatch.setenv("CSV_DATA_DIR", str(tmp_path))
        get_settings.cache_clear()

        catalog = catalog_service.build_csv_product_catalog()

        assert set(catalog["products"]) == {"row-gbp", "row-none"}
        assert {p.currency for p in catalog["products"].values()} == {"GBP"}


# =============================================================================
# Rate card
# =============================================================================


class TestRateCardCurrency:
    @pytest.mark.parametrize("value", INVALID_CODES)
    def test_entry_rejects_invalid_currency(self, value):
        with pytest.raises(ValidationError):
            RateCardEntry(inventory_type="display", base_cpm=10.0, currency=value)

    def test_validate_entries_rejects_other_currency(self, seller_currency):
        entries = [
            RateCardEntry(inventory_type="display", base_cpm=10.0, currency="GBP"),
            RateCardEntry(inventory_type="video", base_cpm=20.0, currency="JPY"),
        ]
        with pytest.raises(CurrencyMismatchError):
            rate_card_service.validate_entries(entries)

    async def test_stored_entry_in_old_currency_is_ignored(self, seller_currency, mock_storage):
        mock_storage._store["rate_card:current"] = {
            "entries": [{"inventory_type": "display", "base_cpm": 99.0, "currency": "USD"}]
        }
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            base = await rate_card_service.resolve_base_cpm(_product(base_cpm=12.0))
        assert base == 12.0

    async def test_stored_entry_in_seller_currency_after_a_stale_one_applies(
        self, seller_currency, mock_storage
    ):
        mock_storage._store["rate_card:current"] = {
            "entries": [
                {"inventory_type": "display", "base_cpm": 99.0, "currency": "USD"},
                {"inventory_type": "display", "base_cpm": 15.0, "currency": "gbp"},
            ]
        }
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            base = await rate_card_service.resolve_base_cpm(_product(base_cpm=12.0))
        assert base == 15.0

    async def test_put_in_seller_currency_is_stored(self, seller_currency, client, mock_storage):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.put(
                "/api/v1/rate-card",
                json=[
                    {"inventory_type": "display", "base_cpm": 15.0, "currency": "gbp"},
                    {"inventory_type": "video", "base_cpm": 25.0},
                ],
            )
        assert resp.status_code == 200
        stored = mock_storage._store["rate_card:current"]["entries"]
        assert [e["currency"] for e in stored] == ["GBP", "GBP"]

    async def test_put_in_other_currency_is_rejected(self, seller_currency, client, mock_storage):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.put(
                "/api/v1/rate-card",
                json=[{"inventory_type": "display", "base_cpm": 15.0, "currency": "JPY"}],
            )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "currency_mismatch"
        assert "rate_card:current" not in mock_storage._store

    @pytest.mark.parametrize("currency", ["eu", "", None, 123, ["GBP"]])
    async def test_put_with_invalid_currency_is_rejected(
        self, seller_currency, client, mock_storage, currency
    ):
        with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
            resp = await client.put(
                "/api/v1/rate-card",
                json=[{"inventory_type": "display", "base_cpm": 15.0, "currency": currency}],
            )
        assert resp.status_code == 422
        assert "rate_card:current" not in mock_storage._store


class TestMcpRateCardCurrency:
    async def test_get_pricing_reports_seller_currency(self, seller_currency, mock_storage):
        from ad_seller.interfaces import mcp_server

        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(
                catalog_service,
                "get_static_product_catalog",
                AsyncMock(return_value=_catalog()),
            ),
        ):
            result = json.loads(await mcp_server.get_pricing(product_id="disp-1"))
        assert result["currency"] == "GBP"
        assert result["final_cpm"] == 12.0

    async def _update(self, mock_storage, entries):
        from ad_seller.interfaces import mcp_server

        with (
            patch.object(mcp_server, "_deny_unless_operator", AsyncMock(return_value=None)),
            patch.object(mcp_server, "_get_storage", AsyncMock(return_value=mock_storage)),
        ):
            return json.loads(await mcp_server.update_rate_card(entries))

    async def test_matching_currency_is_stored(self, seller_currency, mock_storage):
        result = await self._update(
            mock_storage, json.dumps([{"inventory_type": "display", "base_cpm": 15.0}])
        )
        assert result["status"] == "updated"
        assert mock_storage._store["rate_card:current"]["entries"][0]["currency"] == "GBP"

    async def test_other_currency_is_rejected(self, seller_currency, mock_storage):
        result = await self._update(
            mock_storage,
            json.dumps([{"inventory_type": "display", "base_cpm": 15.0, "currency": "JPY"}]),
        )
        assert result["error"] == "currency_mismatch"
        assert "rate_card:current" not in mock_storage._store

    @pytest.mark.parametrize(
        "entries",
        [
            "not json",
            json.dumps({"inventory_type": "display"}),
            json.dumps([{"inventory_type": "display", "base_cpm": 0}]),
            json.dumps([{"inventory_type": "display", "base_cpm": 10, "currency": "eu"}]),
            json.dumps(["display"]),
        ],
    )
    async def test_invalid_entries_are_rejected(self, seller_currency, mock_storage, entries):
        result = await self._update(mock_storage, entries)
        assert result["error"] == "invalid_rate_card"
        assert "rate_card:current" not in mock_storage._store


# =============================================================================
# Buyer amounts in another currency are rejected (FD-6 shape)
# =============================================================================


class TestBuyerAmountCurrency:
    async def _post_quote(self, client, mock_storage, body):
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch.object(deps, "get_product_catalog", AsyncMock(return_value=_catalog())),
        ):
            return await client.post("/api/v1/quotes", json=body)

    async def test_target_in_seller_currency_is_accepted(
        self, seller_currency, client, mock_storage
    ):
        body = _quote_body(target_cpm={"amount_micros": 12_000_000, "currency": "GBP"})
        resp = await self._post_quote(client, mock_storage, body)
        assert resp.status_code == 200
        assert resp.json()["quote"]["pricing"]["final_cpm"]["currency"] == "GBP"

    async def test_quote_without_target_is_priced_in_seller_currency(
        self, seller_currency, client, mock_storage
    ):
        resp = await self._post_quote(client, mock_storage, _quote_body())
        assert resp.status_code == 200
        pricing = resp.json()["quote"]["pricing"]
        assert pricing["base_cpm"]["currency"] == "GBP"
        assert pricing["final_cpm"]["currency"] == "GBP"

    async def test_target_in_other_currency_is_rejected(
        self, seller_currency, client, mock_storage
    ):
        body = _quote_body(target_cpm={"amount_micros": 9_000_000, "currency": "JPY"})
        resp = await self._post_quote(client, mock_storage, body)
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["error"] == "unsupported_capability"
        assert detail["unsupported"][0]["capability"] == "currency:JPY"
        assert detail["unsupported"][0]["path"] == "target_cpm"
        assert not [k for k in mock_storage._store if k.startswith("quote:")]

    async def test_foreign_target_above_floor_cannot_set_the_price(
        self, seller_currency, client, mock_storage
    ):
        body = _quote_body(target_cpm={"amount_micros": 9_000_000_000, "currency": "JPY"})
        resp = await self._post_quote(client, mock_storage, body)
        assert resp.status_code == 400

    @pytest.mark.parametrize(
        "target",
        [
            {"amount_micros": 9_000_000, "currency": "jpy"},
            {"amount_micros": 9_000_000, "currency": 5},
            {"amount_micros": "9000000", "currency": "GBP"},
            {"amount_micros": 9.5, "currency": "GBP"},
            [9_000_000, "GBP"],
        ],
    )
    async def test_malformed_target_is_a_validation_error(
        self, seller_currency, client, mock_storage, target
    ):
        resp = await self._post_quote(client, mock_storage, _quote_body(target_cpm=target))
        assert resp.status_code == 422

    async def test_negotiation_price_in_other_currency_is_rejected(
        self, seller_currency, negotiation_client, mock_storage
    ):
        body = {
            "action": "counter",
            "quote_id": "qt-any",
            "buyer_price": {"amount_micros": 9_000_000, "currency": "JPY"},
            "idempotency_key": "idem-neg-1",
        }
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch(
                "ad_seller.services.negotiation_service.resolve_negotiation_key",
                AsyncMock(return_value="qt-any"),
            ),
        ):
            resp = await negotiation_client.post("/api/v1/negotiations/messages", json=body)
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["error"] == "unsupported_capability"
        assert detail["unsupported"][0] == {
            "capability": "currency:JPY",
            "path": "buyer_price",
            "reason": "Seller prices in GBP.",
        }


_COUNTER_RESULT = {
    "negotiation_id": "neg-1",
    "round_number": 2,
    "action": "counter",
    "buyer_price": 10.5,
    "seller_price": 11.9,
    "status": "active",
    "rounds_remaining": 3,
}
_STATUS = {
    "negotiation_id": "neg-1",
    "status": "active",
    "rounds": [{"round_number": 2, "buyer_price": 10.5, "seller_price": 11.9}],
}


def _round_currencies(response):
    return {response.round.buyer_price.currency, response.round.seller_price.currency}


class TestNegotiationRoundCurrency:
    """Negotiation rounds are priced in the seller currency, like every buyer price it accepts."""

    def test_counter_round_in_seller_currency(self, seller_currency):
        from ad_seller.interfaces.api.contract_mappers import negotiation_round_to_response

        response = negotiation_round_to_response(_COUNTER_RESULT)

        assert _round_currencies(response) == {"GBP"}
        assert response.round.seller_price.amount_micros == 11_900_000

    @pytest.mark.parametrize("action", ["accept", "reject"])
    def test_terminal_round_in_seller_currency(self, seller_currency, action):
        from iab_agentic_primitives.primitives import NegotiationAction

        from ad_seller.interfaces.api.contract_mappers import terminal_round_response

        response = terminal_round_response(_STATUS, NegotiationAction(action), None)

        assert _round_currencies(response) == {"GBP"}

    def test_empty_history_still_labelled(self, seller_currency):
        from iab_agentic_primitives.primitives import NegotiationAction

        from ad_seller.interfaces.api.contract_mappers import terminal_round_response

        response = terminal_round_response(
            {"negotiation_id": "neg-1", "rounds": []}, NegotiationAction.REJECT
        )

        assert _round_currencies(response) == {"GBP"}

    def test_round_without_prices_still_labelled(self, seller_currency):
        from iab_agentic_primitives.primitives import NegotiationAction

        from ad_seller.interfaces.api.contract_mappers import terminal_round_response

        status = {
            "negotiation_id": "neg-1",
            "rounds": [{"round_number": 1, "buyer_price": None, "seller_price": None}],
        }
        response = terminal_round_response(status, NegotiationAction.REJECT)

        assert _round_currencies(response) == {"GBP"}
        assert response.round.seller_price.amount_micros == 0

    def test_usd_seller_unchanged(self):
        from ad_seller.interfaces.api.contract_mappers import negotiation_round_to_response

        get_settings.cache_clear()
        assert _round_currencies(negotiation_round_to_response(_COUNTER_RESULT)) == {"USD"}

    async def _message(self, client, mock_storage, action):
        body = {"idempotency_key": f"idem-{action}", "action": action, "proposal_id": "prop-1"}
        if action != "reject":
            body["buyer_price"] = {"amount_micros": 10_500_000, "currency": "GBP"}
        with (
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
            patch(
                "ad_seller.services.negotiation_service.counter_proposal",
                AsyncMock(return_value=_COUNTER_RESULT),
            ),
            patch(
                "ad_seller.services.negotiation_service.apply_terminal_action",
                AsyncMock(return_value=_STATUS),
            ),
        ):
            return await client.post("/api/v1/negotiations/messages", json=body)

    @pytest.mark.parametrize("action", ["counter", "accept", "reject"])
    async def test_message_response_in_seller_currency(
        self, seller_currency, negotiation_client, mock_storage, action
    ):
        resp = await self._message(negotiation_client, mock_storage, action)

        assert resp.status_code == 200, resp.text
        round_ = resp.json()["round"]
        assert round_["seller_price"]["currency"] == "GBP"
        assert round_["buyer_price"]["currency"] == "GBP"
