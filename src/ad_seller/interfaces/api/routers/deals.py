# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Deal endpoints: legacy generation, IAB Deals API v1.0 booking, agentic
audience match, template/bulk/curated creation, DSP export/push, SSP
distribution, and migration/deprecation/lineage.

EP-8.4 route-shadowing fix: literal/static routes are registered BEFORE
their ``{param}`` sibling on the same method + prefix, because FastAPI
matches routes in registration order. In particular
``GET /api/v1/deals/export`` is now registered BEFORE
``GET /api/v1/deals/{deal_id}`` so the literal export path is reachable
(previously ``{deal_id}="export"`` shadowed it). Path strings, methods,
and handler behavior are otherwise unchanged.
"""

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from iab_agentic_primitives.primitives import DealStatus
from iab_agentic_primitives.protocol import DealBookingRequest, DealBookingResponse

from ....models.api_key import ApiKeyRole
from ....services import deal_service
from .. import contract_mappers as cm
from .. import deps
from ..schemas import (
    AgenticAudienceMatchRequest,
    BulkDealOperationResult,
    BulkDealRequest,
    BulkDealResponse,
    CuratedDealRequest,
    CuratorRegistrationRequest,
    DealDeprecationRequest,
    DealFromTemplateRequest,
    DealFromTemplateResponse,
    DealListResponse,
    DealMigrationRequest,
    DealPerformanceResponse,
    DealPushRequest,
    DealRequest,
    DealResponse,
    SSPDealDistributeRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Ordered from lowest to highest privilege, mirroring the string values
# ``BuyerContext.effective_tier`` / ``quote.buyer_tier`` carry on the wire.
# Used by ``book_deal`` to confirm the authenticated caller's verified tier
# is at least as high as the tier the referenced quote was priced at.
_TIER_ORDER = ("public", "seat", "agency", "advertiser")


@router.post("/deals", response_model=DealResponse, tags=["Deals"])
async def generate_deal(
    request: DealRequest,
    api_key_record=Depends(deps._require_api_key_record),
):
    """Generate a deal from an accepted proposal.

    Requires an API key. The proposal must exist (404), be accepted or
    approved, and belong to the calling key's buyer (409 otherwise); the
    deal carries the proposal's own terms, and a price below the product's
    floor is refused (422) before the deal is created.
    """
    buyer_context = deps._build_buyer_context(api_key_record=api_key_record)
    result = await deal_service.generate_deal_from_proposal(
        request.proposal_id,
        buyer_context,
        api_key_id=api_key_record.key_id,
        catalog=await deps.get_product_catalog(),
    )

    return DealResponse(
        deal_id=result["deal_id"],
        deal_type=result["deal_type"],
        price=result["price"],
        pricing_model=result["pricing_model"],
        openrtb_params=result["openrtb_params"],
        activation_instructions=result["activation_instructions"],
        product_id=result.get("product_id"),
        flight_start=result.get("flight_start"),
        flight_end=result.get("flight_end"),
    )


@router.post("/api/v1/deals", tags=["Deal Booking"])
async def book_deal(
    request: DealBookingRequest,
    api_key_record=Depends(deps._get_optional_api_key_record),
) -> DealBookingResponse:
    """Book a deal from a previously issued quote.

    The seller validates the quote, generates a Deal ID, and returns
    confirmed terms. This is the commit point — the quote becomes bound.

    **Wire format (proposal §5.6 + §6 row 14b):** the seller accepts both
    audience-plan content types --
    ``application/vnd.ucp.embedding+json; v=1`` (legacy UCP carrier) and
    ``application/vnd.iab.agentic-audiences+json; v=1`` (new IAB Agentic
    Audiences alias). FastAPI's body parsing is content-type-permissive, so
    both names round-trip the same Pydantic model with no custom dependency
    needed; the dual acceptance is exercised by
    ``tests/unit/test_deal_booking_snapshot.py``.

    **Snapshot (proposal §5.1 Step 2 + wire-format §6.5):** when the request
    carries an ``audience_plan``, the seller persists it verbatim as
    ``audience_plan_snapshot`` against the deal record and returns the
    snapshot plus a per-role ``audience_match_summary`` so the buyer can
    verify the booking. The snapshot is authoritative for the lifetime of
    the deal -- if seller capabilities change mid-flight, the snapshot is
    honored (see ``services/fulfillment.honor_audience_plan_snapshot``).

    **Forensic logging (proposal §5.1 Step 2):** the
    ``audience_plan_id`` hash is logged at INFO via
    ``ad_seller.audience.booking``. The buyer logs the same hash on its
    side; matching entries are the cross-system anchor for dispute
    resolution.

    **Authentication (security fix):** every other money-moving path
    (quotes, proposals, negotiation, template booking) requires a verified
    buyer via ``deps._verified_buyer_context``; this route was deliberately
    skipped when that wave landed (July 2026, EP-5.2) because it books at
    the already-capped quoted price -- price integrity was covered, but the
    caller's identity was not. An OPTIONAL key was used only to scope the
    idempotency namespace, so anyone who learned a ``quote_id`` could book
    it at another buyer's negotiated tier pricing. A verified buyer is now
    REQUIRED (401 if absent), and the caller must be the buyer the
    referenced quote was priced for -- both by recorded identity (when the
    quote's origin is on record via ``QuoteHistoryStore``) and by tier
    (403 ``buyer_mismatch`` / ``buyer_tier_mismatch`` otherwise). A quote
    priced at the PUBLIC tier (no identity asserted at quote time) has
    nothing buyer-specific to steal, so any authenticated buyer may book it.

    **Idempotency (FD-12):** the request carries a required
    ``idempotency_key``. A replay with a key already used for an identical
    body returns the same Deal without minting a second one (no duplicate
    side effect); the same key reused with a different body is an
    ``idempotency_conflict`` (HTTP 409). The key is scoped per buyer
    (FD-12) — the now-required API key identity takes priority, matching
    the priority order used to resolve buyer identity elsewhere.
    """
    from ....storage.factory import get_storage
    from ....storage.quote_history import QuoteHistoryStore

    # Security fix: require a verified buyer. Run before anything else --
    # same rationale as the other price-moving paths (see quotes.py): the
    # verified identity scopes the idempotency key, and a replay must never
    # short-circuit past this buyer's own verification.
    if api_key_record is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "authentication_required",
                "message": "API key required to book a deal.",
            },
        )

    buyer_ident = request.buyer_identity
    context = await deps._verified_buyer_context(
        endpoint="POST /api/v1/deals",
        buyer_tier=(
            "advertiser"
            if (buyer_ident and buyer_ident.advertiser_id)
            else "agency"
            if (buyer_ident and buyer_ident.agency_id)
            else "seat"
            if (buyer_ident and buyer_ident.seat_id)
            else "public"
        ),
        agency_id=buyer_ident.agency_id if buyer_ident else None,
        advertiser_id=buyer_ident.advertiser_id if buyer_ident else None,
        seat_id=buyer_ident.seat_id if buyer_ident else None,
        api_key_record=api_key_record,
        agent_url=None,  # DealBookingRequest carries no agent_url field.
    )

    internal_request = cm.deal_booking_request_to_internal(request)

    # Honor the shared idempotency key: same key + same body -> same
    # response, no duplicate booking (FD-12). Kept at the wire edge so
    # deal_service stays untouched. Defensive against storage backends/
    # mocks that do not implement the generic get/set KV methods.
    buyer_identity = api_key_record.identity
    buyer_scope = cm.idempotency_buyer_scope(buyer_identity)
    idem_storage_key = f"idempotency:deal:{buyer_scope}:{request.idempotency_key}"
    payload_hash = cm.request_payload_hash(
        request.model_dump(mode="json", exclude={"idempotency_key"})
    )
    storage = await get_storage()

    # Ownership + tier verification: reject a valid-but-wrong buyer before
    # the quote's lifecycle (expiry/status) even enters the picture. A
    # quote_id that does not exist falls through unchanged to
    # deal_service.book_deal's own 404 -- there is nothing to check
    # ownership against.
    quote = await storage.get_quote(request.quote_id)
    if quote is not None:
        try:
            history_record = await QuoteHistoryStore(storage).get_quote(request.quote_id)
        except Exception:
            history_record = None
        quoted_buyer_id = history_record.get("buyer_id") if history_record else None
        # A PUBLIC-tier quote (buyer_id "public") asserted no identity at
        # quote time -- nothing buyer-specific was priced, so there is no
        # ownership to enforce; only the tier check below applies.
        if (
            quoted_buyer_id
            and quoted_buyer_id != "public"
            and quoted_buyer_id != context.get_pricing_key()
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "buyer_mismatch",
                    "message": "This quote was issued to a different buyer.",
                },
            )

        quoted_tier = quote.get("buyer_tier", "public")
        caller_tier = context.effective_tier.value
        if quoted_tier in _TIER_ORDER and caller_tier in _TIER_ORDER:
            if _TIER_ORDER.index(caller_tier) < _TIER_ORDER.index(quoted_tier):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "buyer_tier_mismatch",
                        "message": (
                            f"This quote was priced at the '{quoted_tier}' tier; "
                            f"the authenticated buyer's verified tier is "
                            f"'{caller_tier}'."
                        ),
                    },
                )

    try:
        prior = await storage.get(idem_storage_key)
    except Exception:
        prior = None
    if prior is None:
        # Fallback for records written before buyer-scoping landed: those
        # were stored bare at idempotency:deal:{key}, with no scope segment,
        # so a scoped-key miss doesn't mean "no prior booking" by itself.
        # Removable one TTL window (24h) after this deploys.
        legacy_storage_key = f"idempotency:deal:{request.idempotency_key}"
        try:
            prior = await storage.get(legacy_storage_key)
        except Exception:
            prior = None
    # Claim the key before booking: of any concurrent requests with this
    # key, across workers, only the claimant books.
    claim = None
    if prior is None:
        claim = {"status": "in_progress", "payload_hash": payload_hash, "claim": uuid.uuid4().hex}
        if not await storage.set_if_absent(
            idem_storage_key, claim, ttl=_IDEMPOTENCY_CLAIM_TTL_SECONDS
        ):
            claim = None
            prior = await storage.get(idem_storage_key)
    # Only a real, previously-persisted record counts as a prior booking;
    # this also guards against AsyncMock storages that auto-return truthy
    # sentinels for undefined KV methods.
    recorded = isinstance(prior, dict) and (
        prior.get("deal_id") or prior.get("status") == "in_progress"
    )
    if recorded and prior.get("payload_hash") != payload_hash:
        raise HTTPException(
            status_code=409,
            detail=cm.idempotency_conflict_detail(
                f"idempotency_key '{request.idempotency_key}' was already used "
                "for a different deal booking request."
            ),
        )
    if isinstance(prior, dict) and prior.get("deal_id"):
        existing = await deal_service.get_deal(prior["deal_id"])
        return cm.internal_deal_to_response(existing)
    elif isinstance(prior, dict) and prior.get("status") == "in_progress":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "idempotency_in_progress",
                "message": (
                    f"A booking with idempotency_key '{request.idempotency_key}' is "
                    "still in progress. Retry to get its result."
                ),
            },
            headers={"Retry-After": "1"},
        )
    elif isinstance(prior, str) and prior:
        # Legacy pre-migration record: plain string deal_id with no stored
        # hash (the shape this endpoint wrote before payload-hash conflict
        # detection and buyer-scoping existed). No hash to compare against,
        # so replay it as the original booking rather than risk a duplicate
        # deal for a key created before this deploy.
        existing = await deal_service.get_deal(prior)
        return cm.internal_deal_to_response(existing)

    from ....services.deal_lifecycle_service import owner_key

    try:
        result = await deal_service.book_deal(
            internal_request, buyer_id=owner_key(api_key_record), buyer_context=context
        )
    except BaseException:
        if claim is not None:
            try:
                if await storage.get(idem_storage_key) == claim:
                    await storage.delete(idem_storage_key)
            except Exception as release_error:
                logger.warning(
                    "Could not release the idempotency claim for quote %s (%s); it expires in %ss",
                    request.quote_id,
                    type(release_error).__name__,
                    _IDEMPOTENCY_CLAIM_TTL_SECONDS,
                )
        raise

    try:
        await storage.set(
            idem_storage_key,
            {"deal_id": result["deal_id"], "payload_hash": payload_hash},
            ttl=86400,
        )
    except Exception:
        pass

    return cm.internal_deal_to_response(result)


# How long an in-flight booking holds its idempotency key; a worker that
# dies mid-booking frees the key for a retry after this.
_IDEMPOTENCY_CLAIM_TTL_SECONDS = 60


@router.post("/agentic-audience/match", tags=["Audience"])
async def agentic_audience_match(request: AgenticAudienceMatchRequest):
    """Match a buyer-supplied agentic `AudienceRef` against this seller.

    Per proposal §5.7 + §6 row 11. Returns a match score and quality bucket.
    The score is mock-quality (deterministic from sha256 of `identifier`);
    the real embedding-similarity model is Epic 2 (E2-2).

    Behavior:
    - Non-agentic refs return HTTP 400.
    - Sellers with no top-level agentic capability (legacy / agentic
      decommissioned) return `agentic_supported_by_seller=False`,
      `match_quality="POOR"`, score 0.
    - Otherwise the score is deterministic per `identifier` and bucketed
      into `STRONG | MODERATE | WEAK | POOR`.
    """
    return deal_service.match_agentic_audience(request.audience_ref)


@router.get("/api/v1/deals", tags=["Deal Booking"], response_model=DealListResponse)
async def list_deals(
    status: DealStatus | None = None,
    _operator=Depends(deps._require_operator_api_key_record),
) -> DealListResponse:
    """List stored deals, optionally filtered by wire status.

    Operator-only: the list spans every buyer's deals. Buyers read their
    own deal with ``GET /api/v1/deals/{deal_id}``.

    ``status`` is the shared :class:`DealStatus` value the deal carries on
    the wire (the same value ``GET /api/v1/deals/{deal_id}`` returns), so
    the filter is applied after mapping each stored record to its
    response shape.

    Registered ahead of ``/api/v1/deals/{deal_id}``; the two paths differ in
    length so there is no shadowing, but keeping literal routes together
    with ``/export`` keeps the EP-8.4 ordering rule easy to audit.
    """
    deals: list[DealBookingResponse] = []
    skipped: list[str] = []
    for record in await deal_service.list_deals():
        try:
            deals.append(cm.internal_deal_to_response(record))
        except Exception:
            deal_id = str(record.get("deal_id"))
            logger.warning("Skipping unserializable stored deal %s", deal_id, exc_info=True)
            skipped.append(deal_id)
    if status is not None:
        deals = [d for d in deals if d.deal.status == status]
    return DealListResponse(deals=deals, count=len(deals), skipped=skipped)


@router.get("/api/v1/deals/export", tags=["Deal Booking"])
async def export_deals(
    format: str = "generic",
    status: Optional[str] = None,
):
    """Export deals in DSP-native format for platform connectors.

    Args:
        format: Export format — generic, ttd, dv360, amazon, xandr
        status: Filter by deal status (confirmed, proposed, cancelled)

    Returns deals formatted for the target DSP's import requirements.
    Enables buyer Phase 4D platform connectors to pull deals natively.

    NOTE (EP-8.4): this literal route is registered BEFORE the
    ``/api/v1/deals/{deal_id}`` catch-all so it is not shadowed. FastAPI
    matches routes in registration order, so static/literal paths must
    precede their ``{param}`` sibling on the same method + prefix.
    """
    return await deal_service.export_deals(format=format, status=status)


@router.get("/api/v1/deals/{deal_id}", tags=["Deal Booking"])
async def get_deal_by_id(deal_id: str) -> DealBookingResponse:
    """Get the current status of a deal.

    Performs a lazy expiry check for deals in 'proposed' status. Returns
    the shared :class:`DealBookingResponse` (wraps the Deal primitive).
    """
    result = await deal_service.get_deal(deal_id)
    return cm.internal_deal_to_response(result)


@router.post(
    "/api/v1/deals/from-template",
    tags=["Deal Booking"],
    response_model=DealFromTemplateResponse,
    status_code=201,
)
async def create_deal_from_template(
    request: DealFromTemplateRequest,
    api_key_record=Depends(deps._get_optional_api_key_record),
):
    """Create a deal directly from template parameters (quote + auto-book).

    Accepts structured template params instead of requiring a pre-existing
    quote. Internally runs the pricing engine, validates the buyer's max_cpm
    against the floor price, and auto-books the deal if acceptable.

    Returns 201 with the created deal on success.
    Returns 422 when max_cpm is below the seller's floor price, including
    the seller's minimum price in the response.
    Returns 401 for unauthenticated requests.
    """
    # Require authentication
    if not api_key_record:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "authentication_required",
                "message": "API key required for deal creation.",
            },
        )

    # Product data from the single cached catalog source (EP-3.3)
    catalog = await deps.get_product_catalog()

    # Resolve buyer context from API key + body. EP-5.2: the tier is capped
    # at the registry-verified ceiling when an agent_url is presented (the
    # API key identity is the EP-4.5 verified principal otherwise).
    buyer_ident = request.buyer_identity
    context = await deps._verified_buyer_context(
        endpoint="POST /api/v1/deals/from-template",
        buyer_tier=(
            "advertiser"
            if (buyer_ident and buyer_ident.advertiser_id)
            else "agency"
            if (buyer_ident and buyer_ident.agency_id)
            else "seat"
            if (buyer_ident and buyer_ident.seat_id)
            else "public"
        ),
        agency_id=buyer_ident.agency_id if buyer_ident else None,
        advertiser_id=buyer_ident.advertiser_id if buyer_ident else None,
        seat_id=buyer_ident.seat_id if buyer_ident else None,
        api_key_record=api_key_record,
        agent_url=request.agent_url,
    )

    deal_data = await deal_service.create_deal_from_template(request, context, catalog)

    return DealFromTemplateResponse(
        deal_id=deal_data["deal_id"],
        order_id=deal_data.get("order_id"),
        status="confirmed",
        deal_type=deal_data["deal_type"],
        product_id=deal_data["product_id"],
        actual_price_cpm=deal_data["actual_price_cpm"],
        currency=deal_data["currency"],
        impressions=deal_data["impressions"],
        flight_start=deal_data["flight_start"],
        flight_end=deal_data["flight_end"],
        buyer_tier=deal_data["buyer_tier"],
        activation_instructions=deal_data["activation_instructions"],
        guaranteed=deal_data["guaranteed"],
        openrtb_params=deal_data["openrtb_params"],
        schain=deal_data["schain"],
        created_at=deal_data["created_at"],
    )


@router.get("/api/v1/deals/{deal_id}/performance", tags=["Deal Performance"])
async def get_deal_performance(deal_id: str):
    """Return delivery stats for a deal.

    Provides performance feedback for buyer SPO (Supply Path Optimization).
    Returns placeholder/mock stats initially — real ad server integration
    comes in a future phase.
    """
    data = await deal_service.get_deal_performance(deal_id)
    return DealPerformanceResponse(**data)


@router.post("/api/v1/deals/bulk", tags=["Bulk Operations"], response_model=BulkDealResponse)
async def bulk_deal_operations(
    request: BulkDealRequest,
    api_key_record=Depends(deps._get_optional_api_key_record),
):
    """Process a batch of deal operations (create/update/cancel).

    Enables the Deal Library buyer agent to efficiently manage multiple
    deals in a single request. Each operation is processed independently
    and returns per-operation success/failure.
    """
    results = await deal_service.bulk_deal_operations(
        request.operations,
        cancel_allowed=api_key_record is not None and api_key_record.role == ApiKeyRole.OPERATOR,
    )

    result_models = [BulkDealOperationResult(**r) for r in results]
    succeeded = sum(1 for r in result_models if r.success)
    return BulkDealResponse(
        total=len(request.operations),
        succeeded=succeeded,
        failed=len(request.operations) - succeeded,
        results=result_models,
    )


@router.post("/api/v1/deals/push", tags=["Deal Booking"])
async def push_deal_to_buyers(
    request: DealPushRequest,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Push a deal to one or more buyer endpoints via IAB Deals API v1.0.

    The seller sends deal terms to buyer DSPs. Each buyer receives an
    HTTP POST with the full IAB Deal object and responds with acceptance status.

    This is the standardized deal distribution path — alternative to
    SSP-mediated distribution (PubMatic, Index Exchange, etc.).
    """
    return await deal_service.push_deal_to_buyers(request)


@router.get("/api/v1/deals/{deal_id}/buyer-status", tags=["Deal Booking"])
async def get_deal_buyer_status(deal_id: str, buyer_url: str):
    """Query a buyer for their acceptance status of a deal.

    Polls the buyer's deal status endpoint to check if the deal
    has been approved, rejected, or is ready to serve.
    """
    return await deal_service.get_deal_buyer_status(deal_id, buyer_url)


@router.post("/api/v1/deals/distribute", tags=["Deal Booking"])
async def distribute_deal_via_ssp(
    request: SSPDealDistributeRequest,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Distribute a deal through configured SSP(s).

    Routes the deal to the appropriate SSP based on routing rules
    or explicit ssp_name. The SSP handles DSP-side distribution.

    Supports multiple SSPs: PubMatic (MCP), Index Exchange (REST),
    Magnite (REST), or any configured SSP connector.
    """
    return await deal_service.distribute_deal_via_ssp(request)


@router.get("/api/v1/deals/{deal_id}/ssp-troubleshoot", tags=["Deal Booking"])
async def troubleshoot_deal_via_ssp(deal_id: str, ssp_name: str):
    """Troubleshoot a deal via SSP diagnostics.

    Calls the SSP's troubleshooting tool (e.g., PubMatic's
    deal_troubleshooting) to diagnose performance issues.
    """
    return await deal_service.troubleshoot_deal_via_ssp(deal_id, ssp_name)


@router.get("/api/v1/curators", tags=["Curators"])
async def list_curators():
    """List all registered curators.

    Returns curators who can create deals against this publisher's
    inventory. Agent Range is pre-registered as a day-one curator.
    """
    return deal_service.list_curators()


@router.get("/api/v1/curators/{curator_id}", tags=["Curators"])
async def get_curator(curator_id: str):
    """Get details for a specific curator."""
    return deal_service.get_curator(curator_id)


@router.post("/api/v1/curators", tags=["Curators"], status_code=201)
async def register_curator(
    request: CuratorRegistrationRequest,
    _operator=Depends(deps._require_operator_api_key_record),
):
    """Register a new curator.

    Curators can then create deals against this publisher's inventory
    via the /api/v1/deals/curated endpoint.
    """
    return await deal_service.register_curator(request)


@router.post("/api/v1/deals/curated", tags=["Curators"], status_code=201)
async def create_curated_deal(request: CuratedDealRequest):
    """Create a deal with curator overlay.

    The curator's fee is added on top of the publisher's base price.
    The curator appears as a node in the deal's schain. The buyer
    pays the total CPM (publisher + curator fee).

    The deal is created via the normal from-template flow, then
    enriched with curator identity, fee, and targeting overlay.
    """
    # Product base price from the single cached catalog source (EP-3.3)
    catalog = await deps.get_product_catalog()
    return await deal_service.create_curated_deal(request, catalog)


@router.post("/api/v1/deals/{deal_id}/migrate", tags=["Deal Booking"], status_code=201)
async def migrate_deal(
    deal_id: str,
    request: DealMigrationRequest,
    api_key_record=Depends(deps._require_operator_api_key_record),
):
    """Migrate (replace) an existing deal with a new one.

    Requires an operator credential (no key → 401, buyer key → 403):
    migration deprecates the buyer's deal and can re-price it, so only the
    seller's operator may do it until deal ownership lets the booking buyer
    migrate its own deals.

    Creates a replacement deal with parent_deal_id lineage pointing
    to the old deal, then deprecates the old deal. The buyer's Deal
    Jockey can follow the lineage chain to track deal evolution.

    The replacement keeps the agreed price when product, deal type and
    impressions are unchanged; otherwise it is re-priced at the caller's
    verified tier, which for an operator key is the public list price.
    ``max_cpm`` is only a cap (422 ``below_floor_price``).

    Returns the new deal with lineage metadata.
    """
    buyer_ident = request.buyer_identity
    context = await deps._verified_buyer_context(
        endpoint="POST /api/v1/deals/{deal_id}/migrate",
        buyer_tier=(
            "advertiser"
            if (buyer_ident and buyer_ident.advertiser_id)
            else "agency"
            if (buyer_ident and buyer_ident.agency_id)
            else "seat"
            if (buyer_ident and buyer_ident.seat_id)
            else "public"
        ),
        agency_id=buyer_ident.agency_id if buyer_ident else None,
        advertiser_id=buyer_ident.advertiser_id if buyer_ident else None,
        seat_id=buyer_ident.seat_id if buyer_ident else None,
        api_key_record=api_key_record,
    )
    catalog = await deps.get_product_catalog()
    return await deal_service.migrate_deal(deal_id, request, catalog, context)


@router.post("/api/v1/deals/{deal_id}/deprecate", tags=["Deal Booking"])
async def deprecate_deal(
    deal_id: str,
    request: DealDeprecationRequest,
):
    """Deprecate a deal with reason and optional replacement.

    Marks the deal as deprecated rather than cancelled — preserving
    the history that this deal was intentionally sunset. If a
    replacement_deal_id is provided, creates a lineage link.

    The buyer's Deal Library uses this to:
    - Know which deals to stop targeting
    - Follow lineage to the replacement deal
    - Feed SPO scoring (why was this path deprecated?)
    """
    return await deal_service.deprecate_deal(deal_id, request)


@router.get("/api/v1/deals/{deal_id}/lineage", tags=["Deal Booking"])
async def get_deal_lineage(deal_id: str):
    """Get the lineage chain for a deal.

    Walks parent_deal_id backwards and replacement_deal_id forwards
    to show the full evolution of a deal through migrations.
    """
    return await deal_service.get_deal_lineage(deal_id)
