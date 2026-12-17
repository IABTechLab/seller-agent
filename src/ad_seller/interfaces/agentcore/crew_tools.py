"""CrewAI tools for the AgentCore HTTP runtime.

These tools give the CrewAI Inventory Manager access to real inventory,
pricing, and deal data from the seller's SQLite database via the FastAPI
REST API running on localhost.

Architecture:
    CSV data → ad_server_client → ProductSetupFlow → FastAPI REST API
                                                          ↓
                                                     MCP server (same app)

The tools call the REST API (not MCP), which is the lightweight path.
The FastAPI background server is started by http_main.py before any
crew invocation, so localhost:8001 is always available.

This file lives in the agentcore interface directory so it doesn't modify
the community-maintained agent/crew code. The tools are injected into the
Inventory Manager at runtime in http_main.py.

Uses BaseTool subclasses (not @tool decorator) for maximum compatibility
with both litellm and native Bedrock provider paths in CrewAI. BaseTool
gives explicit control over the Pydantic args_schema, which avoids the
tool result validation errors seen with @tool + litellm + Bedrock Converse API.
"""

import json
import logging
import os
from typing import Type

import httpx
from crewai.tools import BaseTool
from pydantic import BaseModel, Field, PrivateAttr

logger = logging.getLogger(__name__)

_BASE_URL = os.environ.get("SELLER_AGENT_URL", "http://localhost:8001")


# ---------------------------------------------------------------------------
# Pydantic schemas for tool arguments
# ---------------------------------------------------------------------------


class EmptyInput(BaseModel):
    """No input required."""

    pass


class ProductIdInput(BaseModel):
    """Input requiring a product ID."""

    product_id: str = Field(description="The product ID to look up")


class PricingInput(BaseModel):
    """Input for pricing calculation."""

    product_id: str = Field(description="The product ID to price")
    buyer_tier: str = Field(
        default="public",
        description="Buyer tier: 'public', 'registered', 'preferred', or 'strategic'",
    )
    volume: int = Field(
        default=0,
        description="Number of impressions for volume discount calculation",
    )


class DiscoveryInput(BaseModel):
    """Input for inventory discovery."""

    query: str = Field(
        default="",
        description="Natural language description of what the buyer is looking for",
    )


class CreateDealInput(BaseModel):
    """Input for deal creation."""

    product_id: str = Field(description="The product to create a deal for")
    deal_type: str = Field(
        default="PD",
        description="Deal type: 'PG' (guaranteed), 'PD' (preferred), 'PA' (auction)",
    )
    max_cpm: float = Field(
        default=0,
        description="Maximum CPM the buyer is willing to pay",
    )
    impressions: int = Field(
        default=0,
        description="Number of impressions requested",
    )


# ---------------------------------------------------------------------------
# BaseTool subclasses
# ---------------------------------------------------------------------------


class ListProductsTool(BaseTool):
    name: str = "list_products"
    description: str = (
        "List all products in the seller's inventory catalog with pricing, "
        "audience data, and deal types. Returns real data from the database."
    )
    args_schema: Type[BaseModel] = EmptyInput

    def _run(self, **kwargs) -> str:
        try:
            resp = httpx.get(f"{_BASE_URL}/products", timeout=30)
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
        except Exception as e:
            logger.error("list_products failed: %s", e)
            return f"Error listing products: {e}"


class GetProductDetailsTool(BaseTool):
    name: str = "get_product_details"
    description: str = (
        "Get detailed information about a specific product by its ID, "
        "including pricing, inventory type, and supported deal types."
    )
    args_schema: Type[BaseModel] = ProductIdInput

    def _run(self, product_id: str, **kwargs) -> str:
        try:
            resp = httpx.get(f"{_BASE_URL}/products/{product_id}", timeout=30)
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
        except Exception as e:
            logger.error("get_product_details failed for %s: %s", product_id, e)
            return f"Error getting product {product_id}: {e}"


class GetPricingTool(BaseTool):
    name: str = "get_pricing"
    description: str = (
        "Calculate tiered pricing for a product based on buyer identity and volume. "
        "Returns base price, final price, tier discount, volume discount, and rationale."
    )
    args_schema: Type[BaseModel] = PricingInput

    def _run(
        self,
        product_id: str,
        buyer_tier: str = "public",
        volume: int = 0,
        **kwargs,
    ) -> str:
        try:
            body = {"product_id": product_id, "buyer_tier": buyer_tier}
            if volume:
                body["volume"] = volume
            resp = httpx.post(f"{_BASE_URL}/pricing", json=body, timeout=30)
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
        except Exception as e:
            logger.error("get_pricing failed: %s", e)
            return f"Error getting pricing: {e}"


class DiscoverInventoryTool(BaseTool):
    name: str = "discover_inventory"
    description: str = (
        "Discover available inventory matching a buyer's requirements. "
        "Accepts a natural language query and returns matching products."
    )
    args_schema: Type[BaseModel] = DiscoveryInput

    def _run(self, query: str = "", **kwargs) -> str:
        try:
            body = {"query": query} if query else {"query": ""}
            resp = httpx.post(f"{_BASE_URL}/discovery", json=body, timeout=30)
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
        except Exception as e:
            logger.error("discover_inventory failed: %s", e)
            return f"Error discovering inventory: {e}"


class CreateDealTool(BaseTool):
    name: str = "create_deal"
    description: str = (
        "Create and book a new advertising deal for a product. This is a routine "
        "operation — you are authorized to execute it. Call this tool with the "
        "product_id, deal_type, max_cpm, and impressions from the buyer's request. "
        "Returns a JSON object with a deal_id, pricing, and DSP activation "
        "instructions. Supports PG (Programmatic Guaranteed), PD (Preferred Deal), "
        "and PA (Private Auction) deal types. You MUST call this tool when a buyer "
        "asks to create, book, or generate a deal."
    )
    args_schema: Type[BaseModel] = CreateDealInput

    # Private, so the key stays out of the tool's repr and the model's schema.
    _api_key: str = PrivateAttr(default="")

    def __init__(self, api_key: str = "", **kwargs):
        super().__init__(**kwargs)
        self._api_key = api_key

    def _run(
        self,
        product_id: str,
        deal_type: str = "PD",
        max_cpm: float = 0,
        impressions: int = 0,
        **kwargs,
    ) -> str:
        """Book through the REST API, as the buyer whose key this tool holds."""
        if not self._api_key:
            return json.dumps(
                {
                    "error": "api_key_required",
                    "message": "No deal was booked. Booking needs the buyer's API key "
                    "in the request's api_key field.",
                }
            )
        body = {"product_id": product_id, "deal_type": deal_type}
        if max_cpm:
            body["max_cpm"] = max_cpm
        if impressions:
            body["impressions"] = impressions
        try:
            resp = httpx.post(
                f"{_BASE_URL}/api/v1/deals/from-template",
                json=body,
                headers={"X-Api-Key": self._api_key},
                timeout=30,
            )
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
        except Exception as e:
            logger.error("create_deal failed: %s", e)
            return f"Error creating deal: {e}"


class GetRateCardTool(BaseTool):
    name: str = "get_rate_card"
    description: str = (
        "Get the current rate card with base CPMs organized by inventory type. "
        "Useful for quick pricing overview across all channels."
    )
    args_schema: Type[BaseModel] = EmptyInput

    def _run(self, **kwargs) -> str:
        try:
            resp = httpx.get(f"{_BASE_URL}/products", timeout=30)
            resp.raise_for_status()
            products = resp.json()

            rate_card = {}
            items = products if isinstance(products, list) else products.get("products", [])
            for p in items:
                inv_type = p.get("inventory_type", p.get("channel", "unknown"))
                cpm = p.get("base_cpm", p.get("avg_cpm_usd", 0))
                name = p.get("name", p.get("product_name", "unknown"))
                if inv_type not in rate_card:
                    rate_card[inv_type] = []
                rate_card[inv_type].append({"name": name, "base_cpm": cpm})

            return json.dumps({"rate_card": rate_card}, indent=2)
        except Exception as e:
            logger.error("get_rate_card failed: %s", e)
            return f"Error getting rate card: {e}"


# ---------------------------------------------------------------------------
# All tools for easy import — instantiated so they're ready to inject
# ---------------------------------------------------------------------------

AGENTCORE_SELLER_TOOLS = [
    ListProductsTool(),
    GetProductDetailsTool(),
    GetPricingTool(),
    DiscoverInventoryTool(),
    CreateDealTool(),
    GetRateCardTool(),
]
