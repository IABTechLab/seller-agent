"""Issue #210: the placeholder publisher name and push origin never reach a buyer."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import ASGITransport

from ad_seller.clients.deal_sync_factory import build_deal_sync_registry
from ad_seller.config.settings import Settings
from ad_seller.interfaces.api.main import app


def _settings(**overrides):
    values = {
        "seller_domain": None,
        "seller_organization_id": None,
        "deal_sync_connectors": "deals_api_mcp",
        "deals_api_mcp_url": "http://localhost:3100/mcp",
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "SELLER_ORGANIZATION_NAME",
        "SELLERS_JSON_PATH",
        "DEALS_API_MCP_SELLER_ORIGIN",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "overrides, origin",
    [
        ({"seller_domain": "pub.example"}, "pub.example"),
        (
            {"seller_domain": "pub.example", "deals_api_mcp_seller_origin": "deals.example"},
            "deals.example",
        ),
    ],
    ids=["from-seller-domain", "explicit"],
)
def test_push_origin(overrides, origin):
    client = build_deal_sync_registry(_settings(**overrides)).get_client("deals_api_mcp")

    assert client._seller_origin == origin


def test_connector_is_not_registered_without_an_origin(caplog):
    registry = build_deal_sync_registry(_settings())

    assert registry.list_providers() == []
    assert "SELLER_DOMAIN" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides, provider",
    [
        ({"seller_organization_name": "Acme Media"}, "Acme Media"),
        ({"seller_domain": "pub.example"}, "pub.example"),
        ({}, "Ad Seller Agent"),
    ],
    ids=["configured-name", "domain", "nothing-configured"],
)
async def test_agent_card_provider_name(overrides, provider):
    catalog = AsyncMock(return_value={"inventory_types": []})
    with (
        patch(
            "ad_seller.interfaces.api.deps._get_api_settings", return_value=_settings(**overrides)
        ),
        patch("ad_seller.interfaces.api.deps.get_product_catalog", catalog),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/.well-known/agent.json")

    assert response.json()["provider"]["name"] == provider
