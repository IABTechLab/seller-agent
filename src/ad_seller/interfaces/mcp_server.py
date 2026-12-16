# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""MCP Server for the Seller Agent.

Exposes all seller agent capabilities as MCP tools for Claude Desktop,
ChatGPT, and other MCP-compatible AI assistants. This is the publisher's
primary interface for managing their seller agent conversationally.

Two-phase setup model:
  Phase A (Developer / Claude Code): infra, credentials, deployment
  Phase B (Business / Claude Desktop): media kit, pricing, buyers, operations

All tools use the polymorphic ad server abstraction — never import
GAM or FreeWheel directly.

Usage:
    # Standalone:
    python -m ad_seller.interfaces.mcp_server

    # Mounted in FastAPI (see mount_mcp_sse in api/main.py):
    from ad_seller.interfaces.mcp_server import mcp
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "IAB Tech Lab Seller Agent",
    instructions=(
        "You are a publisher's seller agent for programmatic advertising. "
        "You help publishers manage their inventory, set pricing, create deals, "
        "and interact with buyer agents. On first connection, check setup status "
        "and offer the guided setup wizard if configuration is incomplete."
    ),
    # streamable_http_path="/" so that when mounted at /mcp in FastAPI the
    # endpoint resolves to /mcp (not /mcp/mcp which is the default).
    streamable_http_path="/",
    # host="0.0.0.0" disables the auto DNS-rebinding protection that FastMCP
    # applies when host is 127.0.0.1/localhost. That protection blocks requests
    # from Cloud Run (Host header is the public *.run.app domain) with 421.
    host="0.0.0.0",
)


# =============================================================================
# Helper: get settings and storage
# =============================================================================


def _get_settings():
    from ..config import get_settings

    return get_settings()


async def _get_storage():
    from ..storage.factory import get_storage

    return await get_storage()


# =============================================================================
# Helpers: in-process service dispatch (replaces HTTP loopback to localhost)
# =============================================================================


def _dumps(data: Any) -> str:
    """Serialize a service result exactly as the REST layer would over the wire."""
    return json.dumps(data, indent=2, default=str)


async def _service_json(coro) -> str:
    """Await a service coroutine and return its result as a JSON string.

    Mirrors the previous loopback behavior of returning the REST response
    body even for error responses: an ``HTTPException`` raised by a service
    is serialized as ``{"detail": ...}`` — the same envelope FastAPI emits.
    """
    from fastapi import HTTPException

    try:
        result = await coro
    except HTTPException as exc:
        return _dumps({"detail": exc.detail})
    return _dumps(result)


async def _static_catalog() -> dict[str, Any]:
    """Single cached product catalog source (same one the REST routes read)."""
    from ..services import catalog_service

    return await catalog_service.get_static_product_catalog()


def _public_context():
    """Anonymous PUBLIC-tier buyer context.

    The MCP loopback tools sent no API key and no buyer identity, so the REST
    endpoints resolved every call to an anonymous PUBLIC context. Building that
    context directly here preserves the exact behavior in-process.
    """
    from ..models.buyer_identity import BuyerContext, BuyerIdentity

    return BuyerContext(identity=BuyerIdentity(), is_authenticated=False)


async def _registry_service():
    """Build an AgentRegistryService (mirrors interfaces.api.deps, no app import).

    Registry client selection is config-driven (EP-5.1): the real IAB
    agent registry when AAMP_REGISTRY_URL is set, legacy stubs otherwise.
    """
    from ..clients.agent_registry_client import build_registry_clients
    from ..registry import AgentRegistryService

    storage = await _get_storage()
    settings = _get_settings()
    return AgentRegistryService(storage, registry_clients=build_registry_clients(settings))


async def _api_key_service():
    """Build an ApiKeyService (same construction the REST admin router uses)."""
    from ..auth.api_key_service import ApiKeyService

    storage = await _get_storage()
    return ApiKeyService(storage)


async def _media_kit_service():
    """Build a MediaKitService (mirrors interfaces.api.deps, no app import).

    ``MediaKitService`` takes ``storage``/``pricing_engine`` positionally
    (AI-12) — both call sites that used to construct it with no arguments
    (``list_packages``, ``get_setup_status``) now go through this single
    helper instead of duplicating the construction independently.
    """
    from ..engines.media_kit_service import MediaKitService
    from ..engines.pricing_rules_engine import PricingRulesEngine
    from ..models.pricing_tiers import TieredPricingConfig

    storage = await _get_storage()
    config = TieredPricingConfig(seller_organization_id="default")
    pricing = PricingRulesEngine(config)
    return MediaKitService(storage, pricing)


def _http_request() -> Any:
    """The HTTP request behind the current tool call, or None (in-process call)."""
    try:
        request = mcp.get_context().request_context.request
    except Exception:
        return None
    if request is None or not hasattr(request, "headers"):
        return None
    return request


def _raw_api_key(request: Any) -> Optional[str]:
    headers = request.headers
    raw_key = headers.get("x-api-key")
    if not raw_key:
        authorization = headers.get("authorization", "")
        parts = authorization.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            raw_key = parts[1]
    return raw_key or None


async def _validate_api_key(raw_key: str) -> tuple[Any, Optional[str]]:
    """Return ``(record, None)`` for a valid key, else ``(None, error JSON)``."""
    service = await _api_key_service()
    try:
        record = await service.validate_key(raw_key)
    except ValueError as exc:  # revoked or expired
        return None, _dumps({"error": "invalid_credential", "detail": str(exc)})
    if record is None:
        return None, _dumps({"error": "invalid_credential", "detail": "Invalid API key"})
    return record, None


async def _deny_unless_buyer_key() -> Optional[str]:
    """Enforce API-key auth on buyer write MCP tools over HTTP transports.

    Mirrors ``deps._buyer_write_api_key_record`` on the REST twins: any
    valid key (buyer or operator) passes; anonymous HTTP callers are
    denied unless ALLOW_ANONYMOUS_BUYER_WRITES is set. Invalid, revoked or
    expired keys are always denied. In-process calls with no HTTP request
    are allowed, as in ``_deny_unless_operator``. Returns None when allowed,
    otherwise an error JSON string the tool should return as-is.
    """
    request = _http_request()
    if request is None:
        return None

    raw_key = _raw_api_key(request)
    if not raw_key:
        if getattr(_get_settings(), "allow_anonymous_buyer_writes", False):
            return None
        return _dumps(
            {
                "error": "authentication_required",
                "detail": "This tool requires an API key. Send it as "
                "'Authorization: Bearer <key>' or 'X-Api-Key: <key>'.",
            }
        )

    _, denied = await _validate_api_key(raw_key)
    return denied


async def _deny_unless_operator() -> Optional[str]:
    """Enforce operator-key auth on admin MCP tools over HTTP transports.

    Returns None when the call is authorized, otherwise an error JSON
    string the tool should return as-is.

    - HTTP transports (Streamable HTTP at /mcp, legacy SSE): the client
      must send an OPERATOR-role API key via ``Authorization: Bearer``
      or ``X-Api-Key`` (mcp-remote: ``--header "Authorization:${AUTH_HEADER}"`` with
      ``AUTH_HEADER="Bearer …"`` in its env).
    - In-process / stdio calls (tests, or a host that runs ``mcp`` over
      stdio): no HTTP request exists; local process access is trusted,
      same model as the CLI. Note ``python -m
      ad_seller.interfaces.mcp_server`` serves SSE over HTTP, not stdio.
    """
    request = _http_request()
    if request is None:
        return None  # stdio / in-process — local operator access

    raw_key = _raw_api_key(request)
    if not raw_key:
        return _dumps(
            {
                "error": "authentication_required",
                "detail": "This tool requires an operator API key. Send it as "
                "'Authorization: Bearer <key>' or 'X-Api-Key: <key>'. Bootstrap "
                "the first key with: ad-seller create-operator-key",
            }
        )

    from ..models.api_key import ApiKeyRole

    record, denied = await _validate_api_key(raw_key)
    if denied:
        return denied
    if record.role != ApiKeyRole.OPERATOR:
        return _dumps(
            {
                "error": "operator_required",
                "detail": "This tool requires an operator-role API key; the "
                "provided key is a buyer credential.",
            }
        )
    return None


async def _pricing_policy(settings: Any, **operator_fields: Any) -> dict[str, Any]:
    """The ``pricing`` section for the ungated status/config tools.

    Currency is public. The default floor and the PG/PD pricing knobs are
    the seller's negotiation guardrails, so they are included only for an
    operator (operator key over HTTP, or local stdio access).
    """
    pricing: dict[str, Any] = {"currency": settings.default_currency}
    if await _deny_unless_operator() is None:
        pricing.update(operator_fields)
    return pricing


# =============================================================================
# Setup & Status
# =============================================================================


def _ad_server_configured(settings: Any) -> bool:
    ad_server_type = settings.ad_server_type
    if ad_server_type == "google_ad_manager":
        return bool(settings.gam_network_code)
    if ad_server_type == "freewheel":
        return bool(settings.freewheel_sh_mcp_url)
    if ad_server_type == "csv":
        return bool(settings.csv_data_dir)
    if ad_server_type == "s3":
        return bool(settings.s3_data_bucket)
    return False


@mcp.tool()
async def get_setup_status() -> str:
    """Check what's configured and what's missing. Use this on first connection
    to determine if the setup wizard should launch."""
    settings = _get_settings()
    await _get_storage()  # verify storage is accessible

    # Check each area
    identity_configured = settings.seller_organization_name != "Default Publisher"
    ad_server_configured = _ad_server_configured(settings)
    ssp_configured = bool(settings.ssp_connectors)

    # Check if media kit has packages
    packages = []
    try:
        service = await _media_kit_service()
        packages = await service.list_packages_public()
    except Exception:
        pass

    status = {
        "publisher_identity": {
            "configured": identity_configured,
            "name": settings.seller_organization_name,
        },
        "ad_server": {
            "configured": ad_server_configured,
            "type": settings.ad_server_type if ad_server_configured else None,
        },
        "ssp_connectors": {
            "configured": ssp_configured,
            "connectors": settings.ssp_connectors or "none",
        },
        "media_kit": {"configured": len(packages) > 0, "package_count": len(packages)},
        "pricing": await _pricing_policy(settings, floor_cpm=settings.default_price_floor_cpm),
        "approval_gates": {"enabled": settings.approval_gate_enabled},
        "setup_complete": all([identity_configured, ad_server_configured, len(packages) > 0]),
    }

    if not status["setup_complete"]:
        status["message"] = (
            "Setup is incomplete. I can walk you through the setup wizard step by step. "
            "Say 'start setup' or ask about any specific area."
        )
    else:
        status["message"] = "Your seller agent is fully configured and ready."

    return json.dumps(status, indent=2)


@mcp.tool()
async def health_check() -> str:
    """Check system health — storage, ad server, SSPs."""
    results = {"status": "healthy", "checks": {}}

    # Storage
    try:
        await _get_storage()
        results["checks"]["storage"] = "ok"
    except Exception as e:
        results["checks"]["storage"] = f"error: {e}"
        results["status"] = "degraded"

    # Ad server
    settings = _get_settings()
    if _ad_server_configured(settings):
        try:
            from ..clients.ad_server_base import get_ad_server_client

            get_ad_server_client()
            results["checks"]["ad_server"] = f"configured ({settings.ad_server_type})"
        except Exception as e:
            results["checks"]["ad_server"] = f"error: {e}"
    else:
        results["checks"]["ad_server"] = "not configured"

    # SSPs
    if settings.ssp_connectors:
        results["checks"]["ssp_connectors"] = settings.ssp_connectors
    else:
        results["checks"]["ssp_connectors"] = "none configured"

    return json.dumps(results, indent=2)


@mcp.tool()
async def get_config() -> str:
    """Get current configuration summary (no secrets)."""
    settings = _get_settings()
    return json.dumps(
        {
            "publisher": {
                "name": settings.seller_organization_name,
                "org_id": settings.seller_organization_id,
            },
            "ad_server": {
                "type": settings.ad_server_type,
                "gam_enabled": settings.gam_enabled,
                "freewheel_enabled": settings.freewheel_enabled,
                "freewheel_inventory_mode": getattr(
                    settings, "freewheel_inventory_mode", "deals_only"
                ),
            },
            "ssp": {
                "connectors": settings.ssp_connectors or "none",
                "routing_rules": settings.ssp_routing_rules or "none",
            },
            "pricing": await _pricing_policy(
                settings,
                floor_cpm=settings.default_price_floor_cpm,
                yield_optimization=settings.yield_optimization_enabled,
                pg_floor_multiplier=settings.programmatic_floor_multiplier,
                pd_discount_max=settings.preferred_deal_discount_max,
            ),
            "approval_gates": {
                "enabled": settings.approval_gate_enabled,
                "timeout_hours": settings.approval_timeout_hours,
                "required_flows": settings.approval_required_flows or "none",
            },
            "agent_registry": {
                "enabled": settings.agent_registry_enabled,
                "url": settings.agent_registry_url,
            },
        },
        indent=2,
    )


# =============================================================================
# Publisher Identity
# =============================================================================


@mcp.tool()
async def set_publisher_identity(name: str, domain: str = "", org_id: str = "") -> str:
    """Set the publisher's identity (name, domain, organization ID).
    This is shown in the agent card and supply chain info."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    # Write to .env file
    _update_env("SELLER_ORGANIZATION_NAME", name)
    if domain:
        _update_env("SELLER_DOMAIN", domain)
    if org_id:
        _update_env("SELLER_ORGANIZATION_ID", org_id)

    return json.dumps(
        {
            "status": "updated",
            "name": name,
            "domain": domain or "(unchanged)",
            "org_id": org_id or "(unchanged)",
            "note": "Restart the server for changes to take effect.",
        }
    )


# =============================================================================
# Inventory & Products
# =============================================================================


@mcp.tool()
async def list_products(limit: int | None = 50) -> str:
    """List products in the catalog. These are the inventory items available for deals."""
    limit = limit or 50
    from ..services import catalog_service

    # Read from the single cached catalog source (EP-3.3) instead of running
    # ProductSetupFlow per call (which spins up an OpenDirect MCP session that
    # hangs in session.initialize()). Same source the REST /products route uses.
    catalog = await catalog_service.get_static_product_catalog()

    # No floor_cpm: this tool is ungated, and the floor is the seller's
    # negotiation reserve (kept off the wire, as on GET /products).
    products = []
    for pid, product in list(catalog["products"].items())[:limit]:
        products.append(
            {
                "product_id": pid,
                "name": product.name,
                "inventory_type": product.inventory_type,
                "base_cpm": product.base_cpm,
                "deal_types": [dt.value for dt in product.supported_deal_types],
            }
        )

    return json.dumps({"products": products, "count": len(products)}, indent=2)


@mcp.tool()
async def sync_inventory(incremental: bool = False) -> str:
    """Trigger inventory sync from the ad server (GAM or FreeWheel).
    Use incremental=true to only sync changes since last sync."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services.inventory_sync_scheduler import _run_sync

    result = await _run_sync()
    return json.dumps(result, indent=2)


@mcp.tool()
async def get_sync_status() -> str:
    """Check the status of the inventory sync scheduler."""
    from ..services.inventory_sync_scheduler import get_sync_status

    return json.dumps(get_sync_status(), indent=2)


@mcp.tool()
async def list_inventory(limit: int | None = 100) -> str:
    """List raw inventory from the ad server (before product mapping)."""
    limit = limit or 100
    from ..clients.ad_server_base import get_ad_server_client

    client = get_ad_server_client()
    async with client:
        items = await client.list_inventory(limit=limit)

    return json.dumps(
        {
            "items": [
                {
                    "id": i.id,
                    "name": i.name,
                    "status": i.status,
                    "ad_server": i.ad_server_type.value,
                }
                for i in items
            ],
            "count": len(items),
        },
        indent=2,
    )


# =============================================================================
# Media Kit & Packages
# =============================================================================


@mcp.tool()
async def list_packages(featured_only: bool = False) -> str:
    """List packages in the media kit. These are what buyers browse."""
    service = await _media_kit_service()
    packages = await service.list_packages_public(featured_only=featured_only)
    return json.dumps(
        {
            "packages": [p.model_dump() if hasattr(p, "model_dump") else p for p in packages],
            "count": len(packages),
        },
        indent=2,
    )


@mcp.tool()
async def create_package(
    name: str,
    inventory_type: str,
    base_price: float,
    floor_price: float,
    description: str = "",
    is_featured: bool = False,
    product_ids: str = "",
) -> str:
    """Create a new curated package in the media kit.

    The package is created active, so buyers see it in list_packages and the
    media kit straight away (the same as POST /packages). Its placements are
    the products named in product_ids (comma-separated), or, when product_ids
    is empty, every catalog product of inventory_type.
    """
    denied = await _deny_unless_operator()
    if denied:
        return denied

    # The package goes live for buyers at once, so its terms are checked
    # first: a blank name or an impossible price range is never published.
    problems = []
    if not name.strip():
        problems.append("name must not be empty")
    if base_price <= 0:
        problems.append("base_price must be greater than 0")
    if floor_price <= 0:
        problems.append("floor_price must be greater than 0")
    if 0 < base_price < floor_price:
        problems.append("floor_price must not be above base_price")
    if problems:
        return json.dumps({"error": "invalid_package", "problems": problems})

    import uuid

    from ..events.helpers import emit_event
    from ..events.models import EventType
    from ..models.media_kit import (
        Package,
        PackageLayer,
        PackagePlacement,
        PackageStatus,
        default_ad_formats,
        default_device_types,
    )
    from ..services.catalog_service import resolve_product_ids

    storage = await _get_storage()
    catalog = (await _static_catalog())["products"]
    requested = [pid.strip() for pid in product_ids.split(",") if pid.strip()]
    unresolved: list[str] = []
    if requested:
        # Catalog first, then products the negotiation flow persisted (the
        # same lookup as POST /packages).
        products, unresolved = await resolve_product_ids(requested, catalog, storage)
        if not products:
            return json.dumps({"error": f"None of the product_ids were found: {unresolved}"})
    else:
        products = [p for p in catalog.values() if p.inventory_type == inventory_type]
        if not products:
            available = sorted({p.inventory_type for p in catalog.values()})
            return json.dumps(
                {
                    "error": (
                        f"No catalog products have inventory_type '{inventory_type}'. "
                        f"Available: {available}. Or pass product_ids."
                    )
                }
            )

    package = Package(
        package_id=f"pkg-{uuid.uuid4().hex[:8]}",
        name=name.strip(),
        description=description,
        layer=PackageLayer.CURATED,
        status=PackageStatus.ACTIVE,
        placements=[
            PackagePlacement(
                product_id=prod.product_id,
                product_name=prod.name,
                ad_formats=default_ad_formats(prod.inventory_type),
                device_types=default_device_types(prod.inventory_type),
            )
            for prod in products
        ],
        base_price=base_price,
        floor_price=floor_price,
        is_featured=is_featured,
    )

    service = await _media_kit_service()
    created = await service.create_package(package)
    await emit_event(
        event_type=EventType.PACKAGE_CREATED,
        payload={"package_id": created.package_id, "name": created.name, "layer": "curated"},
    )

    result: dict[str, Any] = {
        "status": "created",
        "package_id": created.package_id,
        "name": created.name,
        "package_status": created.status.value,
        "product_ids": [p.product_id for p in created.placements],
    }
    if unresolved:
        result["unresolved_product_ids"] = unresolved
    return json.dumps(result, indent=2)


# =============================================================================
# Pricing
# =============================================================================


@mcp.tool()
async def get_rate_card() -> str:
    """Get the current rate card (base CPMs by inventory type).

    ``source: "defaults"`` means no rate card has been stored — these are
    generic reference values, not an operator-configured card, and do NOT
    drive pricing. ``source: "stored"`` is the operator's actual card;
    entries matching a product's inventory type override that product's
    base CPM for quotes, bookings, and negotiation (floors still apply;
    issue #69).
    """
    storage = await _get_storage()
    rate_card = await storage.get("rate_card:current")

    if not rate_card:
        return json.dumps(
            {
                "entries": [
                    {"inventory_type": "display", "base_cpm": 12.0},
                    {"inventory_type": "video", "base_cpm": 25.0},
                    {"inventory_type": "ctv", "base_cpm": 35.0},
                    {"inventory_type": "mobile_app", "base_cpm": 18.0},
                    {"inventory_type": "native", "base_cpm": 10.0},
                    {"inventory_type": "audio", "base_cpm": 15.0},
                ],
                "updated_at": None,
                "source": "defaults",
            },
            indent=2,
        )

    return json.dumps({**rate_card, "source": "stored"}, indent=2)


@mcp.tool()
async def update_rate_card(entries: str) -> str:
    """Update the rate card. Pass entries as JSON array:
    [{"inventory_type": "ctv", "base_cpm": 40.0}, ...]"""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..models.currency import CurrencyMismatchError
    from ..services import rate_card_service
    from .api.schemas import RateCardEntry

    try:
        parsed = [RateCardEntry(**entry) for entry in json.loads(entries)]
        rate_card_service.validate_entries(parsed)
    except CurrencyMismatchError as exc:
        return json.dumps({"error": "currency_mismatch", "message": str(exc)})
    except (ValueError, TypeError) as exc:
        return json.dumps({"error": "invalid_rate_card", "message": str(exc)})

    storage = await _get_storage()
    now = datetime.now(timezone.utc).isoformat()

    rate_card = {"entries": [entry.model_dump() for entry in parsed], "updated_at": now}
    await storage.set("rate_card:current", rate_card)

    return json.dumps({"status": "updated", "entries": len(parsed), "updated_at": now})


@mcp.tool()
async def get_pricing(product_id: str, buyer_tier: str = "public", volume: int = 0) -> str:
    """Calculate tiered pricing for a product based on buyer identity."""
    from ..models.buyer_identity import BuyerContext, BuyerIdentity
    from ..services import catalog_service, quote_service

    # Product from the single cached catalog source; pricing via the SAME
    # quote_service.get_pricing the REST /pricing route calls (single source)
    # instead of re-instantiating ProductSetupFlow/TieredPricingConfig/
    # PricingRulesEngine independently.
    catalog = await catalog_service.get_static_product_catalog()
    product = catalog["products"].get(product_id)

    if not product:
        return json.dumps({"error": f"Product '{product_id}' not found"})

    context = BuyerContext(identity=BuyerIdentity(), is_authenticated=buyer_tier != "public")
    pricing = await quote_service.get_pricing(
        product_id=product_id,
        product=product,
        buyer_context=context,
        volume=volume,
    )

    return json.dumps(
        {
            "product_id": product_id,
            "base_cpm": pricing["base_price"],
            "final_cpm": pricing["final_price"],
            "currency": pricing["currency"],
            "tier_discount": pricing["tier_discount"],
            "volume_discount": pricing["volume_discount"],
            "rationale": pricing["rationale"],
        },
        indent=2,
    )


# =============================================================================
# Deals
# =============================================================================


@mcp.tool()
async def request_quote(product_id: str, deal_type: str = "PD", impressions: int = 0) -> str:
    """Request a non-binding price quote for a product."""
    denied = await _deny_unless_buyer_key()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import quote_service

    request = SimpleNamespace(
        product_id=product_id,
        deal_type=deal_type,
        impressions=impressions or None,
        flight_start=None,
        flight_end=None,
        target_cpm=None,
        buyer_identity=None,
    )
    catalog = await _static_catalog()
    return await _service_json(quote_service.create_quote(request, _public_context(), catalog))


@mcp.tool()
async def create_deal_from_template(
    deal_type: str,
    product_id: str,
    max_cpm: float = 0,
    impressions: int = 0,
    flight_start: str = "",
    flight_end: str = "",
) -> str:
    """Create a deal directly from parameters (one-step, no quote needed).
    Returns the deal or a rejection if max_cpm is below floor."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from fastapi import HTTPException

    from ..services import deal_service

    request = SimpleNamespace(
        deal_type=deal_type,
        product_id=product_id,
        impressions=impressions or None,
        max_cpm=max_cpm or None,
        flight_start=flight_start or None,
        flight_end=flight_end or None,
        buyer_identity=None,
        notes=None,
    )
    try:
        catalog = await _static_catalog()
        deal_data = await deal_service.create_deal_from_template(
            request, _public_context(), catalog
        )
    except HTTPException as exc:
        return _dumps({"detail": exc.detail})

    # Mirror the REST DealFromTemplateResponse projection (single source of I/O).
    return _dumps(
        {
            "deal_id": deal_data["deal_id"],
            "status": "confirmed",
            "deal_type": deal_data["deal_type"],
            "product_id": deal_data["product_id"],
            "actual_price_cpm": deal_data["actual_price_cpm"],
            "currency": deal_data.get("currency", "USD"),
            "impressions": deal_data["impressions"],
            "flight_start": deal_data["flight_start"],
            "flight_end": deal_data["flight_end"],
            "buyer_tier": deal_data["buyer_tier"],
            "activation_instructions": deal_data["activation_instructions"],
            "schain": deal_data["schain"],
            "created_at": deal_data["created_at"],
        }
    )


@mcp.tool()
async def get_deal_performance(deal_id: str) -> str:
    """Get delivery and performance metrics for a deal."""
    from ..services import deal_service

    return await _service_json(deal_service.get_deal_performance(deal_id))


@mcp.tool()
async def list_gam_orders(limit: int = 50, agent_created_only: bool = False) -> str:
    """List orders from Google Ad Manager (GAM).

    Args:
        limit: Maximum number of orders to return (default 50)
        agent_created_only: If True, return only orders created by the agent
            (linked to an OpenDirect deal_id). Use this to see campaigns the
            agent has booked, separated from manually created orders.

    Returns order id, name, status, and whether the order was agent-created.
    Requires GAM_ENABLED=true, GAM_NETWORK_CODE, GAM_JSON_KEY_PATH in .env.
    """
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import gam_reporting_service

    return await _service_json(
        gam_reporting_service.list_gam_orders(limit=limit, agent_created_only=agent_created_only)
    )


@mcp.tool()
async def get_gam_delivery_report(order_ids: str, days: int = 30) -> str:
    """Pull a delivery report from Google Ad Manager for one or more orders.

    Args:
        order_ids: Comma-separated numeric GAM order IDs (e.g. '54058762,54058882')
        days: Look-back window in days (default 30)

    Returns order metadata, line items, and delivery data (impressions, clicks, revenue).
    Requires GAM_ENABLED=true, GAM_NETWORK_CODE, GAM_JSON_KEY_PATH in .env.
    """
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import gam_reporting_service

    return await _service_json(gam_reporting_service.get_gam_delivery_report(order_ids, days=days))


@mcp.tool()
async def push_deal_to_buyers(deal_id: str, buyer_urls: str) -> str:
    """Push a deal to buyer endpoints via IAB Deals API v1.0.
    Pass buyer_urls as comma-separated list."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    urls = [u.strip() for u in buyer_urls.split(",") if u.strip()]
    request = SimpleNamespace(
        deal_id=deal_id,
        buyer_urls=urls,
        buyer_api_keys=None,
        deal_type=None,
        price=None,
        name=None,
        impressions=None,
        flight_start=None,
        flight_end=None,
        buyer_seat_ids=None,
    )
    return await _service_json(deal_service.push_deal_to_buyers(request))


@mcp.tool()
async def distribute_deal_via_ssp(
    deal_id: str,
    deal_type: str = "PMP",
    cpm: float = 0,
    ssp_name: str = "",
    inventory_type: str = "",
    name: str = "",
    account_id: int = 0,
    targeting: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> str:
    """Distribute a deal through configured SSP(s).
    Routes based on ssp_name or inventory_type routing rules.
    Some SSPs (e.g. Index Exchange) require name, account_id, cpm, and/or
    targeting to actually create the deal. targeting example:
    [{"targetingType":"standard","keyName":"domain","sets":[{"values":[{"value":"example.com"}],"operator":"ANY_OF"}]}]."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    request = SimpleNamespace(
        deal_id=deal_id,
        deal_type=deal_type,
        name=name or None,
        advertiser=None,
        cpm=cpm or None,
        buyer_seat_ids=None,
        account_id=account_id or None,
        start_date=None,
        end_date=None,
        targeting=targeting,
        ssp_name=ssp_name or None,
        inventory_type=inventory_type or None,
    )
    return await _service_json(deal_service.distribute_deal_via_ssp(request))


@mcp.tool()
async def troubleshoot_deal(deal_id: str, ssp_name: str) -> str:
    """Diagnose deal performance issues via SSP diagnostics."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import deal_service

    return await _service_json(deal_service.troubleshoot_deal_via_ssp(deal_id, ssp_name))


@mcp.tool()
async def migrate_deal(old_deal_id: str, reason: str = "", max_cpm: float = 0) -> str:
    """Replace an existing deal with a new one. Creates lineage tracking."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    request = SimpleNamespace(
        old_deal_id=old_deal_id,
        deal_type=None,
        product_id=None,
        max_cpm=max_cpm or None,
        impressions=None,
        flight_start=None,
        flight_end=None,
        buyer_seat_ids=None,
        reason=reason or None,
        buyer_identity=None,
    )
    return await _service_json(deal_service.migrate_deal(old_deal_id, request))


@mcp.tool()
async def deprecate_deal(deal_id: str, reason: str, replacement_deal_id: str = "") -> str:
    """Mark a deal as deprecated with reason and optional replacement."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    request = SimpleNamespace(
        reason=reason,
        replacement_deal_id=replacement_deal_id or None,
    )
    return await _service_json(deal_service.deprecate_deal(deal_id, request))


@mcp.tool()
async def get_deal_lineage(deal_id: str) -> str:
    """Get the lineage chain for a deal — parents and replacements."""
    from ..services import deal_service

    return await _service_json(deal_service.get_deal_lineage(deal_id))


@mcp.tool()
async def export_deals(format: str = "generic", status: str = "") -> str:
    """Export deals in DSP-native format (generic, ttd, dv360, amazon, xandr)."""
    from ..services import deal_service

    return await _service_json(deal_service.export_deals(format=format, status=status or None))


@mcp.tool()
async def bulk_deal_operations(operations: str) -> str:
    """Process multiple deal operations in one batch.
    Pass operations as JSON array: [{"action":"create","quote_id":"..."}, ...]"""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    parsed = json.loads(operations)
    ops = [
        SimpleNamespace(
            action=o.get("action"),
            deal_id=o.get("deal_id"),
            quote_id=o.get("quote_id"),
            buyer_identity=o.get("buyer_identity"),
            notes=o.get("notes"),
        )
        for o in parsed
    ]
    results = await deal_service.bulk_deal_operations(
        ops, cancel_allowed=await _deny_unless_operator() is None
    )
    succeeded = sum(1 for r in results if r["success"])
    return _dumps(
        {
            "total": len(ops),
            "succeeded": succeeded,
            "failed": len(ops) - succeeded,
            "results": results,
        }
    )


# =============================================================================
# Orders & Change Requests
# =============================================================================


@mcp.tool()
async def create_order(deal_id: str = "", quote_id: str = "", metadata: str = "") -> str:
    """Create a new order and persist its state machine.

    Mirrors ``POST /api/v1/orders`` — an MCP-only flow previously had no
    way to turn a booked deal into an order, dead-ending at "distributed".
    ``metadata`` is optional, passed as a JSON object string
    (e.g. '{"campaign": "spring-2026"}').
    """
    denied = await _deny_unless_buyer_key()
    if denied:
        return denied

    from ..services import order_service

    parsed_metadata = json.loads(metadata) if metadata else None
    # REST types metadata as Optional[dict] (Pydantic-enforced); this MCP
    # tool accepts a raw JSON string, so a bare '"spring"' or '[1, 2]' parses
    # fine but isn't a dict. Left unchecked, that non-dict value would be
    # stored as-is and only surface as an uncaught AttributeError later, on
    # `order_meta.update(proposed)` inside apply_change_request — a 500 with
    # no way to repair the order. Reject it here instead, matching REST's
    # 422 shape (full schema validation isn't needed, just the type gate).
    if parsed_metadata is not None and not isinstance(parsed_metadata, dict):
        return _dumps(
            {
                "detail": {
                    "error": "invalid_metadata",
                    "message": (
                        "metadata must be a JSON object, e.g. "
                        '\'{"campaign": "spring-2026"}\'. '
                        f"Got: {type(parsed_metadata).__name__}"
                    ),
                }
            }
        )

    return await _service_json(
        order_service.create_order(
            deal_id=deal_id or None,
            quote_id=quote_id or None,
            metadata=parsed_metadata,
        )
    )


@mcp.tool()
async def list_orders(limit: int | None = 50) -> str:
    """List orders and their current states."""
    limit = limit or 50
    from ..services import order_service

    # The REST GET /api/v1/orders endpoint filters only by status; the historic
    # ``limit`` query param was ignored server-side, so it is a no-op here too.
    return await _service_json(order_service.list_orders(status=None))


@mcp.tool()
async def transition_order(order_id: str, new_status: str, reason: str = "") -> str:
    """Transition an order to a new state (e.g., draft→approved→delivering)."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import order_service

    return await _service_json(
        order_service.transition_order(
            order_id=order_id,
            to_status=new_status,
            reason=reason,
        )
    )


# =============================================================================
# Approvals
# =============================================================================


@mcp.tool()
async def list_pending_approvals() -> str:
    """List pending approval requests waiting for human decision."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import approval_service

    return await _service_json(approval_service.list_pending_approvals())


@mcp.tool()
async def approve_or_reject(
    approval_id: str,
    decision: str,
    reason: str = "",
    modifications: dict[str, Any] | None = None,
) -> str:
    """Submit an approval decision. decision: 'approve', 'reject', or 'counter'.
    Some gates require modifications when approving — e.g. a dsp_resolution
    gate (seat ID matched multiple DSPs) needs a selected_dsp_id, e.g.
    {"selected_dsp_id": 85}. For an SSP-distribution approval, you can also
    include any other field the SSP needs that wasn't set when the gate
    fired (e.g. "account_id", "name", "cpm", "targeting") in the same
    object — resume_approval applies all of them, not just selected_dsp_id."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import approval_service

    return await _service_json(
        approval_service.decide_approval(
            approval_id=approval_id,
            decision=decision,
            reason=reason,
            modifications=modifications,
        )
    )


@mcp.tool()
async def resume_approval(approval_id: str) -> str:
    """Resume a flow that was paused for approval, after a decision has been
    submitted via approve_or_reject. For an approved dsp_resolution gate,
    this is the step that actually calls the SSP's create_deal(). For a
    rejected approval, this returns a rejection result without creating
    anything."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import approval_service

    return await _service_json(approval_service.resume_flow(approval_id))


@mcp.tool()
async def set_approval_gates(
    enabled: bool, required_flows: str = "", timeout_hours: int = 24
) -> str:
    """Configure approval gates. required_flows is comma-separated gate names
    from list_configurable_flows' known_flows, e.g. 'proposal_decision'.

    Unknown flow names or a timeout under 1 hour are rejected and nothing is
    changed. Otherwise the settings apply at once to the server process that
    handles this call, and are saved to .env where that is possible. The
    reply says, per setting, whether it was saved and whether it will
    survive a restart."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..config.settings import APPROVAL_FLOWS

    flows = [f.strip() for f in required_flows.split(",") if f.strip()]
    unknown = [f for f in flows if f not in APPROVAL_FLOWS]
    problems = []
    if unknown:
        problems.append(
            f"unknown flow name(s): {', '.join(unknown)}. Known flows: {', '.join(APPROVAL_FLOWS)}"
        )
    if timeout_hours < 1:
        problems.append("timeout_hours must be at least 1")
    if problems:
        return json.dumps({"error": "invalid_approval_settings", "problems": problems})

    changes = [
        _apply_setting("APPROVAL_GATE_ENABLED", "approval_gate_enabled", enabled),
        _apply_setting("APPROVAL_TIMEOUT_HOURS", "approval_timeout_hours", timeout_hours),
    ]
    if flows:
        changes.append(
            _apply_setting("APPROVAL_REQUIRED_FLOWS", "approval_required_flows", ",".join(flows))
        )

    warnings = [c["warning"] for c in changes if c.get("warning")]
    return json.dumps(
        {
            "status": "updated",
            "enabled": enabled,
            "required_flows": ",".join(flows) or "(unchanged)",
            "timeout_hours": timeout_hours,
            "settings": changes,
            "note": _APPLIED_NOTE,
            **({"warnings": warnings} if warnings else {}),
        },
        indent=2,
    )


# =============================================================================
# Supply Chain & Curators
# =============================================================================


@mcp.tool()
async def get_supply_chain() -> str:
    """Get the seller's supply chain transparency info (sellers.json format)."""
    from ..config import seller_id_or_default
    from ..models.supply_chain import build_schain_from_sellers_json, load_sellers_json

    settings = _get_settings()
    seller_domain = getattr(settings, "seller_domain", "demo-publisher.example.com")
    seller_name = getattr(settings, "seller_name", "Demo Publisher")
    seller_id = seller_id_or_default(settings)
    sellers_json_path = getattr(settings, "sellers_json_path", None)
    deal_types = ["programmatic_guaranteed", "preferred_deal", "private_auction"]

    sellers_json = load_sellers_json(sellers_json_path)

    if sellers_json:
        primary = next(
            (s for s in sellers_json.sellers if s.seller_id == seller_id),
            sellers_json.sellers[0] if sellers_json.sellers else None,
        )
        schain_obj = build_schain_from_sellers_json(sellers_json, seller_id)
        schain_nodes = [
            {
                "asi": node.asi,
                "sid": node.sid,
                "name": node.name or "",
                "domain": node.domain or node.asi,
                "seller_type": next(
                    (s.seller_type for s in sellers_json.sellers if s.seller_id == node.sid),
                    "PUBLISHER",
                ),
                "is_direct": (node == schain_obj.nodes[0]) if schain_obj.nodes else False,
                "comment": next(
                    (s.comment for s in sellers_json.sellers if s.seller_id == node.sid), None
                ),
            }
            for node in schain_obj.nodes
        ]
        return _dumps(
            {
                "seller_id": primary.seller_id if primary else seller_id,
                "seller_name": primary.name if primary else seller_name,
                "seller_type": primary.seller_type if primary else "PUBLISHER",
                "domain": primary.domain if primary else seller_domain,
                "is_direct": primary.seller_type == "PUBLISHER" if primary else True,
                "supported_deal_types": deal_types,
                "contact_email": sellers_json.contact_email,
                "schain": schain_nodes,
                "version": sellers_json.version,
            }
        )

    return _dumps(
        {
            "seller_id": seller_id,
            "seller_name": seller_name,
            "seller_type": "PUBLISHER",
            "domain": seller_domain,
            "is_direct": True,
            "supported_deal_types": deal_types,
            "contact_email": None,
            "schain": [
                {
                    "asi": seller_domain,
                    "sid": seller_id,
                    "name": seller_name,
                    "domain": seller_domain,
                    "seller_type": "PUBLISHER",
                    "is_direct": True,
                    "comment": "Direct seller — no intermediaries",
                }
            ],
            "version": "1.0",
        }
    )


@mcp.tool()
async def list_curators() -> str:
    """List registered curators (Agent Range is pre-registered)."""
    from ..services import deal_service

    return _dumps(deal_service.list_curators())


@mcp.tool()
async def create_curated_deal(
    curator_id: str,
    deal_type: str = "PMP",
    product_id: str = "",
    max_cpm: float = 0,
    impressions: int = 0,
    buyer_seat_ids: str = "",
) -> str:
    """Create a deal with curator overlay. The curator's fee is added on top.
    Pass buyer_seat_ids as a comma-separated list to attach DSP-facing seat
    IDs at creation time — needed for SSPs that resolve dspID from a seat
    (e.g. Index Exchange) later, via distribute_deal_via_ssp."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from types import SimpleNamespace

    from ..services import deal_service

    request = SimpleNamespace(
        curator_id=curator_id,
        deal_type=deal_type,
        product_id=product_id or None,
        max_cpm=max_cpm or None,
        impressions=impressions or None,
        flight_start=None,
        flight_end=None,
        buyer_seat_ids=[s.strip() for s in buyer_seat_ids.split(",") if s.strip()],
        audience_segments=[],
        content_categories=[],
    )
    catalog = await _static_catalog()
    return await _service_json(deal_service.create_curated_deal(request, catalog))


# =============================================================================
# Buyer Agent Management
# =============================================================================


@mcp.tool()
async def list_buyer_agents() -> str:
    """List registered buyer agents and their trust levels."""
    service = await _registry_service()
    agents = await service.list_agents()
    return _dumps(
        {
            "agents": [a.model_dump(mode="json") for a in agents],
            "total": len(agents),
        }
    )


@mcp.tool()
async def register_buyer_agent(agent_url: str) -> str:
    """Discover and register a buyer agent by URL.
    Fetches their agent card and adds them to the registry."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    service = await _registry_service()
    agent, tier = await service.resolve_agent_access(agent_url)

    if not agent:
        return _dumps({"detail": f"Could not fetch agent card from {agent_url}"})

    return _dumps(
        {
            "agent": agent.model_dump(mode="json"),
            "max_access_tier": tier.value if tier else None,
            "is_blocked": agent.is_blocked,
        }
    )


@mcp.tool()
async def set_agent_trust(agent_id: str, trust_level: str) -> str:
    """Set trust level for a buyer agent.
    Levels: unknown, registered, approved, preferred, blocked."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..models.agent_registry import TRUST_TO_TIER_MAP, TrustStatus

    try:
        ts = TrustStatus(trust_level)
    except ValueError:
        return _dumps(
            {
                "detail": f"Invalid trust_status: {trust_level}. "
                f"Valid values: {[s.value for s in TrustStatus]}"
            }
        )

    service = await _registry_service()
    agent = await service.update_trust_status(agent_id, ts, None)
    if not agent:
        return _dumps({"detail": "Agent not found"})

    tier = TRUST_TO_TIER_MAP.get(ts)
    return _dumps(
        {
            "agent_id": agent_id,
            "trust_status": ts.value,
            "max_access_tier": tier.value if tier else None,
            "notes": None,
        }
    )


# =============================================================================
# API Keys
# =============================================================================


@mcp.tool()
async def create_api_key(name: str = "buyer", seat_id: str = "", agency_id: str = "") -> str:
    """Create a buyer API key (operator auth required over HTTP)."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..models.api_key import ApiKeyCreateRequest

    # The historic ``name`` argument was never a field on the REST create
    # schema (Pydantic dropped it); only seat_id/agency_id ever took effect.
    create_req = ApiKeyCreateRequest(
        seat_id=seat_id or None,
        agency_id=agency_id or None,
        label="",
    )
    service = await _api_key_service()
    response = await service.create_key(create_req)
    return _dumps(response.model_dump(mode="json"))


@mcp.tool()
async def list_api_keys() -> str:
    """List active API keys."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    service = await _api_key_service()
    keys = await service.list_keys()
    return _dumps(
        {
            "keys": [k.model_dump(mode="json") for k in keys],
            "total": len(keys),
        }
    )


@mcp.tool()
async def revoke_api_key(key_id: str) -> str:
    """Revoke an API key."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    service = await _api_key_service()
    revoked = await service.revoke_key(key_id)
    if not revoked:
        return _dumps({"detail": "API key not found"})
    return _dumps({"key_id": key_id, "status": "revoked"})


# =============================================================================
# Sessions
# =============================================================================


@mcp.tool()
async def list_sessions() -> str:
    """List active buyer conversation sessions."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    from ..services import session_service

    return await _service_json(session_service.list_sessions())


# =============================================================================
# SSP Management
# =============================================================================


@mcp.tool()
async def list_ssps() -> str:
    """List configured SSP connectors and routing rules."""
    settings = _get_settings()
    return json.dumps(
        {
            "connectors": settings.ssp_connectors or "none",
            "routing_rules": settings.ssp_routing_rules or "none",
            "pubmatic": {
                "configured": bool(settings.pubmatic_mcp_url),
                "url": settings.pubmatic_mcp_url or "not set",
            },
            "index_exchange": {
                "configured": bool(settings.index_exchange_api_url),
                "url": settings.index_exchange_api_url or "not set",
            },
            "magnite": {
                "configured": bool(settings.magnite_api_url),
                "url": settings.magnite_api_url or "not set",
            },
        },
        indent=2,
    )


# =============================================================================
# Agent Hierarchy
# =============================================================================


@mcp.tool()
async def list_agents() -> str:
    """Show the 3-level agent hierarchy and their roles."""
    return json.dumps(
        {
            "hierarchy": {
                "level_1": {
                    "name": "Inventory Manager",
                    "model": "claude-opus",
                    "role": "Strategic orchestrator — maximizes publisher yield",
                    "optimizes_for": ["revenue", "fill_rate", "pricing_power", "relationships"],
                },
                "level_2": {
                    "agents": [
                        {
                            "name": "Display Specialist",
                            "focus": "IAB display, rich media, programmatic display",
                        },
                        {"name": "Video Specialist", "focus": "In-stream, out-stream, VAST/VPAID"},
                        {
                            "name": "CTV Specialist",
                            "focus": "Streaming, FAST channels, SSAI, household targeting",
                        },
                        {
                            "name": "Mobile App Specialist",
                            "focus": "iOS/Android, rewarded video, interstitials",
                        },
                        {
                            "name": "Native Specialist",
                            "focus": "In-feed, content rec, sponsored content",
                        },
                        {
                            "name": "Linear TV Specialist",
                            "focus": "Broadcast, MVPD, addressable, programmatic linear",
                        },
                    ],
                    "model": "claude-sonnet",
                },
                "level_3": {
                    "agents": [
                        {
                            "name": "Pricing Agent",
                            "focus": "Rate cards, dynamic pricing, floor prices, tier discounts",
                        },
                        {
                            "name": "Availability Agent",
                            "focus": "Forecasting, avails, pacing, delivery monitoring",
                        },
                        {
                            "name": "Proposal Review Agent",
                            "focus": "Evaluate proposals, validate, recommend accept/counter/reject",
                        },
                        {
                            "name": "Audience Validator",
                            "focus": "Validate targeting, coverage, UCP compatibility",
                        },
                        {"name": "Upsell Agent", "focus": "Cross-sell, upsell, alternatives"},
                    ],
                    "model": "claude-sonnet",
                },
            },
        },
        indent=2,
    )


# =============================================================================
# Prompts (Slash Commands)
# =============================================================================

from mcp.server.fastmcp.prompts.base import Message  # noqa: E402


@mcp.prompt(name="setup", description="First-time guided setup wizard")
async def setup_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Check setup status and walk me through configuring everything "
            "that's incomplete. Go step by step: publisher identity, ad server, "
            "SSPs, media kit, pricing, approval gates, and buyer agent access. "
            "Ask me one question at a time.",
        )
    ]


@mcp.prompt(name="status", description="Configuration and health overview")
async def status_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Show me a complete status overview: configuration state, system "
            "health, ad server connection, SSP connectors, and any issues that "
            "need attention.",
        )
    ]


@mcp.prompt(name="inventory", description="What do I have to sell?")
async def inventory_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Show me my current inventory: products, media kit packages, and "
            "sync status. Highlight anything that needs attention.",
        )
    ]


@mcp.prompt(name="deals", description="Full deal status report")
async def deals_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Give me a full status report on all deal activity: active deals, "
            "deals in negotiation, recently completed deals, and any deals with "
            "issues. Include SSP distribution status.",
        )
    ]


@mcp.prompt(name="queue", description="Inbound items needing action")
async def queue_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Show me everything in the inbound queue that needs my action: "
            "pending deal requests, approvals waiting for my decision, and "
            "proposals I need to review. Most urgent first.",
        )
    ]


@mcp.prompt(name="new-deal", description="Guided deal creation")
async def new_deal_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Help me create a new deal. Walk me through it step by step: which "
            "inventory, deal type (PG/PD/PA), pricing, targeting, and which "
            "buyers or SSPs to distribute to.",
        )
    ]


@mcp.prompt(name="configure", description="Event bus flows, approval gates, guard conditions")
async def configure_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Show me all configurable automation rules: event bus flows, approval "
            "gates, and guard conditions. Tell me what each one does and let me "
            "add, modify, or remove them.",
        )
    ]


@mcp.prompt(name="buyers", description="Buyer agent activity and inbound interest")
async def buyers_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="Show me which buyer agents have been accessing my media kit and "
            "inventory recently. For each buyer, show what they looked at, "
            "whether they initiated any deals, and their current trust level. "
            "I want to know who to follow up with.",
        )
    ]


@mcp.prompt(name="help", description="What can this agent do?")
async def help_prompt() -> list[Message]:
    return [
        Message(
            role="user",
            content="List all the things I can do with this seller agent, organized by "
            "category. Include the prompts and tools available and a brief "
            "description of each.",
        )
    ]


# =============================================================================
# Inbound Queue
# =============================================================================

from ..events.approval import ApprovalGate  # noqa: E402
from ..events.bus import get_event_bus  # noqa: E402


@mcp.tool()
async def get_inbound_queue(limit: int | None = 50) -> str:
    """Get everything waiting for publisher action: pending approvals, unresolved
    proposals. Returns a unified list sorted by urgency (most urgent first)."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    limit = limit or 50
    from datetime import timedelta

    items: list[dict] = []
    warnings: list[str] = []

    # --- Pending approvals ---
    try:
        storage = await _get_storage()
        gate = ApprovalGate(storage)
        pending = await gate.list_pending()
        for req in pending:
            urgency = "normal"
            if req.expires_at:
                # expires_at may be naive (from datetime.utcnow); compare as naive
                now_naive = datetime.utcnow()
                if (req.expires_at - now_naive) < timedelta(hours=2):
                    urgency = "high"

            items.append(
                {
                    "type": "approval",
                    "id": req.approval_id,
                    "summary": req.context.get("summary", f"{req.gate_name} for {req.flow_type}"),
                    "timestamp": req.created_at.isoformat() if req.created_at else "",
                    "from": req.context.get("buyer", ""),
                    "urgency": urgency,
                }
            )
    except Exception as e:
        warnings.append(f"Approval gate unavailable: {e}")

    # --- Unresolved proposals from event bus ---
    try:
        bus = await get_event_bus()
        received = await bus.list_events(event_type="proposal.received", limit=200)
        accepted = await bus.list_events(event_type="proposal.accepted", limit=200)
        rejected = await bus.list_events(event_type="proposal.rejected", limit=200)
        countered = await bus.list_events(event_type="proposal.countered", limit=200)

        resolved_ids = set()
        for ev in accepted + rejected + countered:
            if ev.proposal_id:
                resolved_ids.add(ev.proposal_id)

        for ev in received:
            if ev.proposal_id and ev.proposal_id not in resolved_ids:
                items.append(
                    {
                        "type": "proposal",
                        "id": ev.proposal_id,
                        "summary": f"Proposal {ev.proposal_id} received",
                        "timestamp": ev.timestamp.isoformat() if ev.timestamp else "",
                        "from": ev.payload.get("buyer", ev.session_id or ""),
                        "urgency": "normal",
                    }
                )
    except Exception as e:
        warnings.append(f"Event bus unavailable: {e}")

    # Sort by urgency (high first), then by timestamp descending
    urgency_order = {"high": 0, "normal": 1}
    items.sort(key=lambda x: (urgency_order.get(x["urgency"], 1), x.get("timestamp", "")))
    items = items[:limit]

    result: dict = {"items": items, "count": len(items)}
    if warnings:
        result["warnings"] = warnings
    return json.dumps(result, indent=2)


# =============================================================================
# Buyer Activity
# =============================================================================


@mcp.tool()
async def get_buyer_activity(days: int | None = 7, limit: int | None = 50) -> str:
    """Show buyer agent engagement: who accessed inventory, initiated deals,
    or negotiated recently. Grouped by buyer identity."""
    denied = await _deny_unless_operator()
    if denied:
        return denied

    days = days or 7
    limit = limit or 50
    from datetime import timedelta

    warnings: list[str] = []
    buyers_map: dict[str, dict] = {}

    try:
        bus = await get_event_bus()
        cutoff = datetime.utcnow() - timedelta(days=days)

        # Fetch events with session_id (buyer-facing interactions)
        all_events = await bus.list_events(limit=500)

        for ev in all_events:
            if not ev.session_id:
                continue
            # Filter by time window
            if ev.timestamp and ev.timestamp < cutoff:
                continue

            agent_id = ev.metadata.get("agent_id", ev.session_id)
            agent_url = ev.metadata.get("agent_url", "")
            buyer_name = ev.payload.get("buyer", agent_id)

            if agent_id not in buyers_map:
                buyers_map[agent_id] = {
                    "agent_id": agent_id,
                    "agent_url": agent_url,
                    "buyer_name": buyer_name,
                    "trust_level": ev.metadata.get("trust_level", "unknown"),
                    "last_seen": ev.timestamp.isoformat() if ev.timestamp else "",
                    "activity_summary": [],
                    "deals_initiated": 0,
                }

            entry = buyers_map[agent_id]
            entry["activity_summary"].append(
                {
                    "event_type": ev.event_type.value,
                    "timestamp": ev.timestamp.isoformat() if ev.timestamp else "",
                    "proposal_id": ev.proposal_id or None,
                    "deal_id": ev.deal_id or None,
                }
            )

            # Update last_seen
            if ev.timestamp:
                ts_iso = ev.timestamp.isoformat()
                if ts_iso > entry["last_seen"]:
                    entry["last_seen"] = ts_iso

            # Count deal initiations
            if ev.event_type.value in ("proposal.received", "deal.created"):
                entry["deals_initiated"] += 1

    except Exception as e:
        warnings.append(f"Event bus unavailable: {e}")

    buyers_list = sorted(
        buyers_map.values(),
        key=lambda b: b["last_seen"],
        reverse=True,
    )[:limit]

    result: dict = {"buyers": buyers_list, "count": len(buyers_list)}
    if warnings:
        result["warnings"] = warnings
    return json.dumps(result, indent=2, default=str)


# =============================================================================
# Configuration Introspection
# =============================================================================


@mcp.tool()
async def list_configurable_flows() -> str:
    """Introspect current automation config: approval gates, guard conditions,
    and event bus subscriptions. Shows what can be customized."""
    from ..config.settings import APPROVAL_FLOWS
    from ..models.order_state_machine import _build_default_rules

    settings = _get_settings()

    # --- Approval gates ---
    required = settings.approval_required_flows
    if isinstance(required, str):
        required_list = [f.strip() for f in required.split(",") if f.strip()]
    else:
        required_list = list(required) if required else []

    approval_gates = {
        "enabled": settings.approval_gate_enabled,
        "timeout_hours": settings.approval_timeout_hours,
        "required_flows": required_list,
        "known_flows": APPROVAL_FLOWS,
        "configurable": True,
        "hint": "Use set_approval_gates to enable/disable, change timeout, or "
        "update which flows require human approval.",
    }

    # --- Guard conditions from OrderStateMachine ---
    rules = _build_default_rules()
    guard_rules = []
    for rule in rules:
        guard_rules.append(
            {
                "from_status": rule.from_status.value,
                "to_status": rule.to_status.value,
                "description": rule.description,
                "has_guard": rule.guard is not None,
            }
        )

    guard_conditions = {
        "rules": guard_rules,
        "configurable": True,
        "hint": "Guard conditions control which order state transitions are "
        "allowed. Custom guards can be added via OrderStateMachine.add_rule().",
    }

    # --- Event bus subscriptions (runtime only) ---
    event_flows_list = []
    try:
        bus = await get_event_bus()
        subscribers = getattr(bus, "_subscribers", {})
        for event_type, subs in subscribers.items():
            event_flows_list.append(
                {
                    "event_type": event_type,
                    "subscriber_count": len(subs),
                }
            )
    except Exception:
        pass

    event_flows = {
        "subscriptions": event_flows_list,
        "configurable": False,
        "hint": "Event bus subscriptions are runtime-only. They reflect what is "
        "actively listening in the current process. On a fresh start with "
        "no flows triggered, this section will be empty.",
    }

    result = {
        "approval_gates": approval_gates,
        "guard_conditions": guard_conditions,
        "event_flows": event_flows,
    }
    return json.dumps(result, indent=2)


# =============================================================================
# .env file helper
# =============================================================================


_APPLIED_NOTE = (
    "Applied now to the server process that handled this call. Settings live in each "
    "process's memory: if the server runs several worker processes (the Docker image "
    "runs 2), the others keep their old values until they restart."
)


def _apply_setting(env_key: str, attr: str, value: Any) -> dict[str, Any]:
    """Apply an operator setting to the running server, then try to persist it.

    ``get_settings()`` is a process-wide ``lru_cache`` singleton and the
    flows read it at call time, so updating that object makes the change
    live immediately; that happens first, so a read-only filesystem (the
    Docker image runs as a non-root user in a root-owned ``/app``) can't
    stop the change. Writing ``.env`` is best effort. A value set in the
    process environment (as Compose's ``env_file`` does) overrides ``.env``
    on restart, so the reply says the change won't survive one.
    """
    import os

    text = str(value).lower() if isinstance(value, bool) else str(value)
    setattr(_get_settings(), attr, value)
    result: dict[str, Any] = {"setting": env_key, "value": text, "applied": True}
    try:
        _update_env(env_key, text)
        result["saved_to_env_file"] = True
    except OSError as exc:
        result["saved_to_env_file"] = False
        result["warning"] = (
            f"{env_key} applies now but could not be saved to .env ({exc.strerror or exc}); "
            "it reverts on restart. Set it in the deployment's environment to keep it."
        )
        return result
    if env_key in os.environ and os.environ[env_key] != text:
        result["warning"] = (
            f"{env_key} applies now and was saved to .env, but the process environment sets "
            f"it to '{os.environ[env_key]}', which wins on restart. Change it in the "
            "deployment's environment (e.g. Compose env_file) to keep it."
        )
    return result


def _update_env(key: str, value: str) -> None:
    """Update or add a key in the .env file."""
    from pathlib import Path

    env_path = Path(".env")
    lines = []
    found = False

    if env_path.exists():
        with open(env_path) as f:
            for line in f:
                if line.strip().startswith(f"{key}="):
                    lines.append(f"{key}={value}\n")
                    found = True
                else:
                    lines.append(line)

    if not found:
        lines.append(f"{key}={value}\n")

    with open(env_path, "w") as f:
        f.writelines(lines)


# =============================================================================
# Standalone runner
# =============================================================================


if __name__ == "__main__":
    mcp.run(transport="sse")
