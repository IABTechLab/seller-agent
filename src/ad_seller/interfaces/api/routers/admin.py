# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Operator/admin endpoints: root & health, event log inspection, API key
lifecycle, supply-chain self-description, rate card, and inventory sync."""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from .... import __version__
from .. import deps
from ..schemas import (
    CreateApiKeyRequest,
    CreateOperatorApiKeyRequest,
    RateCardEntry,
    RateCardResponse,
    SupplyChainNodeModel,
    SupplyChainResponse,
)

router = APIRouter()


@router.get("/", tags=["Core"])
async def root():
    """API root."""
    return {
        "name": "Ad Seller System API",
        "version": __version__,
        "docs": "/docs",
    }


@router.get("/health", tags=["Core"])
async def health():
    """Health check endpoint."""
    return {"status": "healthy"}


# =============================================================================
# Event Endpoints
# =============================================================================


@router.get("/events", tags=["Events"])
async def list_events(
    flow_id: Optional[str] = None,
    event_type: Optional[str] = None,
    session_id: Optional[str] = None,
    limit: int = 50,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """List events, optionally filtered by flow_id, event_type, or session_id."""
    from ....events.bus import get_event_bus

    bus = await get_event_bus()
    events = await bus.list_events(
        flow_id=flow_id, event_type=event_type, session_id=session_id, limit=limit
    )
    return {"events": [e.model_dump(mode="json") for e in events]}


@router.get("/events/{event_id}", tags=["Events"])
async def get_event(
    event_id: str,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Get a specific event by ID."""
    from ....events.bus import get_event_bus

    bus = await get_event_bus()
    event = await bus.get_event(event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event.model_dump(mode="json")


# =============================================================================
# API Key Management Endpoints (Operator-facing)
# =============================================================================


@router.post("/auth/api-keys", tags=["Authentication"])
async def create_api_key(
    request: CreateApiKeyRequest,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Create a new BUYER-role API key for a buyer identity.

    Requires an operator credential. Operator keys are created via
    ``POST /auth/api-keys/operator``.

    The response contains the full API key which is shown ONLY ONCE.
    Store it securely — it cannot be retrieved again.
    """
    from ....auth.api_key_service import ApiKeyService
    from ....models.api_key import ApiKeyCreateRequest
    from ....storage.factory import get_storage

    storage = await get_storage()
    service = ApiKeyService(storage)

    create_req = ApiKeyCreateRequest(
        seat_id=request.seat_id,
        seat_name=request.seat_name,
        dsp_platform=request.dsp_platform,
        agency_id=request.agency_id,
        agency_name=request.agency_name,
        agency_holding_company=request.agency_holding_company,
        advertiser_id=request.advertiser_id,
        advertiser_name=request.advertiser_name,
        seat_ids=request.seat_ids,
        advertiser_domains=request.advertiser_domains,
        label=request.label,
        expires_in_days=request.expires_in_days,
    )

    response = await service.create_key(create_req)
    return response.model_dump(mode="json")


@router.post("/auth/api-keys/operator", tags=["Authentication"])
async def create_operator_api_key(
    request: CreateOperatorApiKeyRequest,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Create a new OPERATOR-role API key (no buyer identity).

    Requires an existing operator credential. Bootstrap the FIRST
    operator key with ``ad-seller create-operator-key`` (writes directly
    to storage, no network surface).

    The response contains the full API key which is shown ONLY ONCE.
    Store it securely — it cannot be retrieved again.
    """
    from ....auth.api_key_service import ApiKeyService
    from ....models.api_key import OperatorApiKeyCreateRequest
    from ....storage.factory import get_storage

    storage = await get_storage()
    service = ApiKeyService(storage)

    try:
        response = await service.create_operator_key(
            OperatorApiKeyCreateRequest(
                label=request.label,
                expires_in_days=request.expires_in_days,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return response.model_dump(mode="json")


@router.get("/auth/api-keys", tags=["Authentication"])
async def list_api_keys(
    _operator=Depends(deps._require_operator_api_key_record),
):
    """List all API keys (metadata only, no secrets)."""
    from ....auth.api_key_service import ApiKeyService
    from ....storage.factory import get_storage

    storage = await get_storage()
    service = ApiKeyService(storage)
    keys = await service.list_keys()
    return {
        "keys": [k.model_dump(mode="json") for k in keys],
        "total": len(keys),
    }


@router.get("/auth/api-keys/{key_id}", tags=["Authentication"])
async def get_api_key_details(
    key_id: str,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Get details for a specific API key."""
    from ....auth.api_key_service import ApiKeyService
    from ....storage.factory import get_storage

    storage = await get_storage()
    service = ApiKeyService(storage)
    info = await service.get_key_info(key_id)
    if not info:
        raise HTTPException(status_code=404, detail="API key not found")
    return info.model_dump(mode="json")


@router.delete("/auth/api-keys/{key_id}", tags=["Authentication"])
async def revoke_api_key(
    key_id: str,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Revoke an API key. Revoked keys return 401 on use."""
    from ....auth.api_key_service import ApiKeyService
    from ....storage.factory import get_storage

    storage = await get_storage()
    service = ApiKeyService(storage)
    revoked = await service.revoke_key(key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"key_id": key_id, "status": "revoked"}


# =============================================================================
# Supply Chain Transparency (Deal Library Phase 4)
# =============================================================================


@router.get("/api/v1/supply-chain", tags=["Supply Chain"], response_model=SupplyChainResponse)
async def get_supply_chain():
    """Return sellers.json-based self-description of this seller instance.

    If SELLERS_JSON_PATH is configured, parses the real sellers.json file
    per IAB spec. Otherwise returns a default single-node chain.
    Also includes an OpenRTB-compatible schain object.
    """
    from ....config import get_settings, seller_id_or_default
    from ....models.supply_chain import build_schain_from_sellers_json, load_sellers_json

    settings = get_settings()
    seller_domain = getattr(settings, "seller_domain", "demo-publisher.example.com")
    seller_name = getattr(settings, "seller_name", "Demo Publisher")
    seller_id = seller_id_or_default(settings)
    sellers_json_path = getattr(settings, "sellers_json_path", None)

    sellers_json = load_sellers_json(sellers_json_path)

    if sellers_json:
        # Build from real sellers.json
        primary = next(
            (s for s in sellers_json.sellers if s.seller_id == seller_id),
            sellers_json.sellers[0] if sellers_json.sellers else None,
        )

        schain_obj = build_schain_from_sellers_json(sellers_json, seller_id)
        schain_nodes = [
            SupplyChainNodeModel(
                asi=node.asi,
                sid=node.sid,
                name=node.name or "",
                domain=node.domain or node.asi,
                seller_type=(
                    next(
                        (s.seller_type for s in sellers_json.sellers if s.seller_id == node.sid),
                        "PUBLISHER",
                    )
                ),
                is_direct=(node == schain_obj.nodes[0]) if schain_obj.nodes else False,
                comment=next(
                    (s.comment for s in sellers_json.sellers if s.seller_id == node.sid), None
                ),
            )
            for node in schain_obj.nodes
        ]

        return SupplyChainResponse(
            seller_id=primary.seller_id if primary else seller_id,
            seller_name=primary.name if primary else seller_name,
            seller_type=primary.seller_type if primary else "PUBLISHER",
            domain=primary.domain if primary else seller_domain,
            is_direct=primary.seller_type == "PUBLISHER" if primary else True,
            supported_deal_types=["programmatic_guaranteed", "preferred_deal", "private_auction"],
            contact_email=sellers_json.contact_email,
            schain=schain_nodes,
            version=sellers_json.version,
        )

    # Default: single-node chain (no sellers.json configured)
    return SupplyChainResponse(
        seller_id=seller_id,
        seller_name=seller_name,
        seller_type="PUBLISHER",
        domain=seller_domain,
        is_direct=True,
        supported_deal_types=["programmatic_guaranteed", "preferred_deal", "private_auction"],
        schain=[
            SupplyChainNodeModel(
                asi=seller_domain,
                sid=seller_id,
                name=seller_name,
                domain=seller_domain,
                seller_type="PUBLISHER",
                is_direct=True,
                comment="Direct seller — no intermediaries",
            ),
        ],
    )


# =============================================================================
# Rate Card Management
# =============================================================================


@router.get("/api/v1/rate-card", tags=["Pricing"])
async def get_rate_card():
    """Get the current rate card (base CPMs by inventory type).

    Matching entries override the catalog product's base CPM as the
    starting price for quotes, from-template bookings, and negotiation
    anchors (floors still apply) — see ``rate_card_service`` (issue #69).
    Can be updated via PUT to reflect ad server rate cards.

    ``source: "defaults"`` means no rate card has ever been stored for
    this seller — the entries below are generic reference values, not an
    operator-configured card, and they do NOT drive pricing (a stored
    entry has to match a product's inventory type to take effect).
    ``source: "stored"`` is the operator's actual card.
    """
    from ....storage.factory import get_storage

    storage = await get_storage()
    rate_card = await storage.get("rate_card:current")

    if not rate_card:
        return RateCardResponse(
            entries=[
                RateCardEntry(inventory_type="display", base_cpm=12.0),
                RateCardEntry(inventory_type="video", base_cpm=25.0),
                RateCardEntry(inventory_type="ctv", base_cpm=35.0),
                RateCardEntry(inventory_type="mobile_app", base_cpm=18.0),
                RateCardEntry(inventory_type="native", base_cpm=10.0),
                RateCardEntry(inventory_type="audio", base_cpm=15.0),
            ],
            updated_at=None,
            source="defaults",
        )

    return RateCardResponse(
        entries=[RateCardEntry(**e) for e in rate_card.get("entries", [])],
        updated_at=rate_card.get("updated_at"),
        source="stored",
    )


@router.put("/api/v1/rate-card", tags=["Pricing"])
async def update_rate_card(
    entries: list[RateCardEntry],
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Update the rate card with current base CPMs from ad server.

    Publishers should update this when their ad server rate cards change.
    An entry whose ``inventory_type`` matches a catalog product overrides
    that product's base CPM as the starting price for quotes,
    from-template bookings, and negotiation anchors — the product's floor
    CPM still applies (issue #69; see ``rate_card_service``). Products
    with no matching entry keep pricing from the catalog, unchanged.
    """
    from ....models.currency import CurrencyMismatchError
    from ....services import rate_card_service
    from ....storage.factory import get_storage

    try:
        rate_card_service.validate_entries(entries)
    except CurrencyMismatchError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "currency_mismatch", "message": str(exc)},
        ) from exc

    storage = await get_storage()
    now = datetime.utcnow().isoformat() + "Z"

    rate_card = {
        "entries": [e.model_dump() for e in entries],
        "updated_at": now,
    }
    await storage.set("rate_card:current", rate_card)

    return RateCardResponse(entries=entries, updated_at=now, source="stored")


# =============================================================================
# Inventory Sync Status & Trigger
# =============================================================================


@router.get("/api/v1/inventory-sync/status", tags=["Core"])
async def get_inventory_sync_status():
    """Get the current status of the periodic inventory sync scheduler."""
    from ....services.inventory_sync_scheduler import get_sync_status

    return get_sync_status()


@router.post("/api/v1/inventory-sync/trigger", tags=["Core"])
async def trigger_inventory_sync(
    incremental: bool = False,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Manually trigger an inventory sync.

    Args:
        incremental: If true, only sync items changed since last sync
            (based on stored sync watermark). Full sync if false or no
            previous watermark exists.
    """
    from ....config import get_settings
    from ....services.inventory_sync_scheduler import _run_sync
    from ....storage.factory import get_storage

    settings = get_settings()
    storage = await get_storage()

    since_timestamp = None
    if incremental:
        watermark = await storage.get("sync_watermark:inventory")
        if watermark:
            since_timestamp = watermark.get("last_sync_at")

    result = await _run_sync(include_archived=settings.inventory_sync_include_archived)

    # Store sync watermark for incremental support
    now = datetime.utcnow().isoformat() + "Z"
    await storage.set(
        "sync_watermark:inventory",
        {
            "last_sync_at": now,
            "was_incremental": incremental,
            "since_timestamp": since_timestamp,
        },
    )

    result["incremental"] = incremental
    result["since_timestamp"] = since_timestamp
    return result


@router.get("/api/v1/inventory-sync/watermark", tags=["Core"])
async def get_sync_watermark():
    """Get the last sync watermark (used for incremental sync)."""
    from ....storage.factory import get_storage

    storage = await get_storage()
    watermark = await storage.get("sync_watermark:inventory")

    if not watermark:
        return {"last_sync_at": None, "message": "No sync has been performed yet."}

    return watermark


# =============================================================================
# GAM Reporting (seller-internal; main PR #12 surface in the router layer)
# =============================================================================


@router.get("/gam/orders", tags=["Reporting"])
async def gam_list_orders(
    limit: int = 50,
    agent_created_only: bool = False,
    _operator=Depends(deps._require_operator_api_key_record),
) -> dict:
    """List recent GAM orders directly from the ad server.

    Args:
        limit: Maximum number of orders to return (default 50)
        agent_created_only: If true, return only orders created by the agent
            (deals whose stored record carries a gam_order_id link)

    Requires GAM_ENABLED=true, GAM_NETWORK_CODE, GAM_JSON_KEY_PATH in .env.
    """
    from ....services import gam_reporting_service

    return await gam_reporting_service.list_gam_orders(
        limit=limit, agent_created_only=agent_created_only
    )


@router.get("/gam/report", tags=["Reporting"])
async def gam_delivery_report(
    order_ids: str,
    days: int = 30,
    _operator=Depends(deps._require_operator_api_key_record),
) -> dict:
    """Pull a delivery report from GAM by order ID(s).

    Args:
        order_ids: Comma-separated numeric GAM order IDs
        days: Look-back window in days (default 30)

    Returns order metadata, line items, and delivery data (impressions,
    clicks, revenue). Requires GAM_ENABLED=true, GAM_NETWORK_CODE,
    GAM_JSON_KEY_PATH in .env.
    """
    from ....services import gam_reporting_service

    return await gam_reporting_service.get_gam_delivery_report(order_ids, days=days)
