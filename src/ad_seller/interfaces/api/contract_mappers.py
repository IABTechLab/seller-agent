# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Anti-corruption boundary mappers: shared contract <-> seller internal.

EP-12.2: the seller now speaks the shared ``iab-agentic-primitives``
contract AT THE WIRE EDGE only. The REST request/response boundary
(``interfaces/api/routers/*``) parses and builds the shared protocol
types; everything below the router — services, engines, storage — keeps
the seller's internal models untouched. These mappers are the ONE place
the two shapes meet, so the internal models never leak onto the wire and
the shared types never leak into the service layer.

Money (flagged decision FD-11): the internal models price in ``float``
dollars; the shared contract prices in :class:`Money` (integer micros).
Conversion happens here and nowhere else.
"""

import hashlib
import json
from datetime import date, datetime
from typing import Any, Optional

from iab_agentic_primitives.primitives import (
    AccessTier,
    Deal,
    DealStatus,
    DealType,
    DeliveryType,
    MediaType,
    Money,
    NegotiationAction,
    NegotiationRound,
    NegotiationStatus,
    OpenRTBParams,
    PricingModel,
    PricingType,
    Product,
    ProductRef,
    Quote,
    QuoteAvailability,
    QuotePricing,
    QuoteStatus,
    QuoteTerms,
)
from iab_agentic_primitives.protocol import (
    DealBookingRequest,
    DealBookingResponse,
    NegotiationRoundResponse,
    ProductListResponse,
    QuoteRequest,
    QuoteResponse,
)
from iab_agentic_primitives.protocol.errors import ErrorCode, ErrorDetail

from ...services.deals_api import (
    build_openrtb_deal_params,
    deal_type_code,
    with_derived_auction_type,
)

# ---------------------------------------------------------------------------
# Scalar helpers
# ---------------------------------------------------------------------------


def float_to_money(amount: Optional[float], currency: str = "USD") -> Optional[Money]:
    """Convert internal float dollars to shared :class:`Money` (micros)."""
    if amount is None:
        return None
    return Money(amount_micros=round(float(amount) * 1_000_000), currency=currency)


def money_to_float(amount: Optional[Money]) -> Optional[float]:
    """Convert shared :class:`Money` (micros) back to internal float dollars."""
    if amount is None:
        return None
    return amount.amount_micros / 1_000_000


def _parse_dt(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (tolerating a trailing ``Z``)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _parse_date(value: Any) -> Optional[date]:
    """Parse a ``YYYY-MM-DD`` date string."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


# ---------------------------------------------------------------------------
# Structured error envelope (FD-6)
# ---------------------------------------------------------------------------


def unsupported_capability_detail(
    capabilities: list[dict[str, Any]] | list[str],
    message: str = "",
) -> dict[str, Any]:
    """Build the ``{"error": ..., "unsupported": [...]}`` inner detail.

    Returned as the ``detail`` of a FastAPI ``HTTPException`` so the wire
    shape is the shared :class:`ErrorEnvelope`
    (``{"detail": {"error": "unsupported_capability", "unsupported": [...]}}``).
    """
    detail = ErrorDetail(
        error=ErrorCode.UNSUPPORTED_CAPABILITY,
        message=message,
        unsupported=capabilities,
    )
    return detail.model_dump(mode="json")


def foreign_currency_detail(amount: Optional[Money], path: str) -> Optional[dict[str, Any]]:
    """The FD-6 rejection detail when ``amount`` is not in the seller currency.

    Returns ``None`` when ``amount`` is absent or already in the seller
    currency. Amounts are never converted between currencies.
    """
    from ...models.currency import seller_currency

    if amount is None:
        return None
    expected = seller_currency()
    if amount.currency == expected:
        return None
    return unsupported_capability_detail(
        [
            {
                "capability": f"currency:{amount.currency}",
                "path": path,
                "reason": f"Seller prices in {expected}.",
            }
        ],
        message=f"Seller prices in {expected}; {path} is in {amount.currency}.",
    )


def idempotency_conflict_detail(message: str = "") -> dict[str, Any]:
    """Build the ``{"error": "idempotency_conflict", ...}`` inner detail (FD-12).

    Returned as the ``detail`` of a FastAPI ``HTTPException(status_code=409)``
    when an ``idempotency_key`` is reused with a different request body.
    """
    detail = ErrorDetail(
        error=ErrorCode.IDEMPOTENCY_CONFLICT,
        message=message or "idempotency_key was reused with a different request body.",
    )
    return detail.model_dump(mode="json")


def request_payload_hash(payload: dict[str, Any]) -> str:
    """Stable hash of a request payload, for idempotency-key conflict detection.

    Callers pass ``request.model_dump(mode="json", exclude={"idempotency_key"})``
    so the key itself never affects its own conflict check. ``sort_keys``
    makes the hash independent of dict/field ordering.
    """
    encoded = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def idempotency_buyer_scope(identity: Any) -> str:
    """Stable per-buyer scope string for idempotency-key namespacing (FD-12).

    FD-12 scopes an ``idempotency_key`` to a buyer/seller pair — a global
    key namespace lets two different buyers collide on the same
    client-chosen key. Mirrors the specificity order of
    :meth:`BuyerContext.get_pricing_key` so a request-body identity
    (``buyer_identity`` / an API key's ``.identity``) resolves to the same
    scope wherever it is used.

    ``identity`` is any object exposing optional ``advertiser_id`` /
    ``agency_id`` / ``seat_id`` attributes (or ``None``).
    """
    if identity is None:
        return "public"
    if getattr(identity, "advertiser_id", None):
        return f"advertiser:{identity.advertiser_id}"
    if getattr(identity, "agency_id", None):
        return f"agency:{identity.agency_id}"
    if getattr(identity, "seat_id", None):
        return f"seat:{identity.seat_id}"
    return "public"


# ---------------------------------------------------------------------------
# Quote surface
# ---------------------------------------------------------------------------

#: Media types the seller can price. ``linear_tv`` is deliberately absent —
#: it is rejected structurally (FD-6) rather than silently mispriced.
SUPPORTED_MEDIA_TYPES: frozenset[MediaType] = frozenset({MediaType.DIGITAL, MediaType.CTV})


def quote_request_to_internal(req: QuoteRequest) -> Any:
    """Map the shared :class:`QuoteRequest` to the seller's internal model.

    The internal :class:`QuoteRequestModel` is the shape the untouched
    ``quote_service.create_quote`` expects: string ``deal_type``, string
    dates, and float ``target_cpm``.
    """
    from .schemas import QuoteBuyerIdentityModel, QuoteRequestModel

    buyer_identity = None
    if req.buyer_identity is not None:
        buyer_identity = QuoteBuyerIdentityModel(
            seat_id=req.buyer_identity.seat_id,
            agency_id=req.buyer_identity.agency_id,
            advertiser_id=req.buyer_identity.advertiser_id,
            dsp_platform=req.buyer_identity.dsp_platform,
        )

    return QuoteRequestModel(
        product_id=req.product_id,
        deal_type=req.deal_type.value,
        impressions=req.impressions,
        flight_start=req.flight_start.isoformat() if req.flight_start else None,
        flight_end=req.flight_end.isoformat() if req.flight_end else None,
        target_cpm=money_to_float(req.target_cpm),
        buyer_identity=buyer_identity,
    )


def _quote_pricing_to_shared(pricing: dict[str, Any]) -> QuotePricing:
    currency = pricing.get("currency", "USD")
    return QuotePricing(
        pricing_type=PricingType(pricing.get("pricing_type", "fixed")),
        base_cpm=float_to_money(pricing.get("base_cpm"), currency),
        tier_discount_pct=pricing.get("tier_discount_pct", 0.0),
        volume_discount_pct=pricing.get("volume_discount_pct", 0.0),
        final_cpm=float_to_money(pricing.get("final_cpm"), currency),
        pricing_model=PricingModel(pricing.get("pricing_model", "cpm")),
        rationale=pricing.get("rationale", ""),
    )


def _quote_terms_to_shared(terms: dict[str, Any]) -> QuoteTerms:
    return QuoteTerms(
        impressions=terms.get("impressions"),
        flight_start=_parse_date(terms.get("flight_start")),
        flight_end=_parse_date(terms.get("flight_end")),
        guaranteed=terms.get("guaranteed", False),
    )


def internal_quote_to_shared_quote(
    data: dict[str, Any],
    media_type: MediaType = MediaType.DIGITAL,
) -> Quote:
    """Build the shared :class:`Quote` primitive from the internal quote dict."""
    product = data.get("product", {})
    availability = data.get("availability")
    return Quote(
        quote_id=data["quote_id"],
        status=QuoteStatus(data.get("status", "available")),
        deal_type=DealType(data["deal_type"]),
        product=ProductRef(
            product_id=product.get("product_id", ""),
            name=product.get("name", ""),
            inventory_type=product.get("inventory_type"),
        ),
        pricing=_quote_pricing_to_shared(data.get("pricing", {})),
        terms=_quote_terms_to_shared(data.get("terms", {})),
        availability=(
            QuoteAvailability(
                inventory_available=availability.get("inventory_available", True),
                estimated_fill_rate=availability.get("estimated_fill_rate"),
                competing_demand=availability.get("competing_demand"),
            )
            if isinstance(availability, dict)
            else None
        ),
        buyer_tier=AccessTier(data.get("buyer_tier", "public")),
        expires_at=_parse_dt(data.get("expires_at")),
        seller_id=data.get("seller_id"),
        created_at=_parse_dt(data.get("created_at")) or datetime.now(),
        deal_id=data.get("deal_id"),
        media_type=media_type,
    )


def internal_quote_to_response(
    data: dict[str, Any],
    media_type: MediaType = MediaType.DIGITAL,
) -> QuoteResponse:
    """Wrap the internal quote dict in the shared :class:`QuoteResponse`."""
    return QuoteResponse(quote=internal_quote_to_shared_quote(data, media_type))


# ---------------------------------------------------------------------------
# Deal booking surface
# ---------------------------------------------------------------------------


def deal_booking_request_to_internal(req: DealBookingRequest) -> Any:
    """Map the shared :class:`DealBookingRequest` to the seller's internal model.

    ``idempotency_key`` and ``consent_context`` are handled at the boundary
    (router) and by the shared model; the internal
    :class:`DealBookingRequestModel` keeps only the fields
    ``deal_service.book_deal`` reads.
    """
    from .schemas import DealBookingRequestModel, QuoteBuyerIdentityModel

    buyer_identity = None
    if req.buyer_identity is not None:
        buyer_identity = QuoteBuyerIdentityModel(
            seat_id=req.buyer_identity.seat_id,
            agency_id=req.buyer_identity.agency_id,
            advertiser_id=req.buyer_identity.advertiser_id,
            dsp_platform=req.buyer_identity.dsp_platform,
        )

    return DealBookingRequestModel(
        quote_id=req.quote_id,
        buyer_identity=buyer_identity,
        notes=req.notes,
        audience_plan=req.audience_plan,
    )


def _openrtb_to_shared(params: dict[str, Any] | None) -> Optional[OpenRTBParams]:
    if not params:
        return None
    return OpenRTBParams(
        id=params.get("id", ""),
        bidfloor=float_to_money(params.get("bidfloor"), params.get("bidfloorcur", "USD"))
        or Money(amount_micros=0, currency=params.get("bidfloorcur", "USD")),
        at=params.get("at", 3),
        wseat=params.get("wseat", []) or [],
        wadomain=params.get("wadomain", []) or [],
    )


#: Internal deal statuses that have no member on the shared
#: :class:`DealStatus` wire enum -> the wire value they mean. The
#: from-template, bulk-create, curated, and migrate paths (and the MCP
#: ``create_deal_from_template`` tool on top of them) store deals as
#: ``"confirmed"``; migrate/deprecate leave the superseded deal as
#: ``"deprecated"``. Neither exists on the shared enum, so mapping them
#: here keeps GET /api/v1/deals/{deal_id} from raising (issue #73).
#: Storage is left untouched — this is the wire boundary, and rewriting
#: stored statuses would touch every write path and existing rows.
INTERNAL_TO_WIRE_STATUS: dict[str, str] = {
    # A confirmed (auto-booked) deal is a booked deal on the wire.
    "confirmed": DealStatus.BOOKED.value,
    # A deprecated deal is one buyers must stop targeting; the closest
    # shared terminal state is cancelled.
    "deprecated": DealStatus.CANCELLED.value,
}


def internal_deal_status_to_wire(status: Any) -> DealStatus:
    """Map an internal deal status to the shared :class:`DealStatus`.

    Internal statuses with no shared member are translated via
    :data:`INTERNAL_TO_WIRE_STATUS`; anything else must already be a
    shared value. An unmapped internal status fails loudly, naming the
    offending status, instead of surfacing a bare ``ValueError`` from the
    enum constructor.
    """
    raw = str(getattr(status, "value", status))
    wire = INTERNAL_TO_WIRE_STATUS.get(raw, raw)
    try:
        return DealStatus(wire)
    except ValueError:
        raise ValueError(
            f"Internal deal status {raw!r} has no shared DealStatus wire value; "
            "add a translation to INTERNAL_TO_WIRE_STATUS in contract_mappers."
        ) from None


def _deal_openrtb_params(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A deal's OpenRTB parameters, derived for flat records stored without them.

    Template and migrated deals booked before their parameters were stored
    get them from their deal type and price at read time; storage is not
    rewritten. Deals with an unknown deal type or no price get none.
    """
    params = data.get("openrtb_params")
    if params:
        return with_derived_auction_type(params, data["deal_type"])
    price = data.get("actual_price_cpm")
    if price is None or deal_type_code(data["deal_type"]) is None:
        return None
    return build_openrtb_deal_params(
        data["deal_id"],
        data["deal_type"],
        price,
        currency=data.get("currency") or "USD",
        guaranteed_impressions=data.get("impressions"),
    )


def internal_deal_to_shared_deal(data: dict[str, Any]) -> Deal:
    """Build the shared :class:`Deal` primitive from the internal deal dict."""
    # Template bookings store flat fields. Preserve nested quote-booked
    # sections when present, including deliberately empty sections.
    product = data.get("product")
    if product is None:
        product = {"product_id": data.get("product_id", "")}
    pricing = data.get("pricing")
    if pricing is None:
        pricing = {
            "final_cpm": data.get("actual_price_cpm"),
            "currency": data.get("currency", "USD"),
        }
    terms = data.get("terms")
    if terms is None:
        terms = {
            "impressions": data.get("impressions"),
            "flight_start": data.get("flight_start"),
            "flight_end": data.get("flight_end"),
            "guaranteed": data.get("guaranteed", deal_type_code(data["deal_type"]) == "PG"),
        }
    return Deal(
        deal_id=data["deal_id"],
        deal_type=DealType(data["deal_type"]),
        status=internal_deal_status_to_wire(data.get("status", "proposed")),
        quote_id=data.get("quote_id"),
        product=ProductRef(
            product_id=product.get("product_id", ""),
            name=product.get("name", ""),
            inventory_type=product.get("inventory_type"),
        ),
        pricing=_quote_pricing_to_shared(pricing),
        terms=_quote_terms_to_shared(terms),
        buyer_tier=AccessTier(data.get("buyer_tier", "public")),
        seller_id=data.get("seller_id"),
        expires_at=_parse_dt(data.get("expires_at")),
        activation_instructions=data.get("activation_instructions", {}) or {},
        openrtb_params=_openrtb_to_shared(_deal_openrtb_params(data)),
        created_at=_parse_dt(data.get("created_at")) or datetime.now(),
    )


def internal_deal_to_response(data: dict[str, Any]) -> DealBookingResponse:
    """Wrap the internal deal dict in the shared :class:`DealBookingResponse`.

    The seller's audience-plan snapshot / match-summary (proposal §5.7) ride
    on the envelope alongside the Deal primitive.
    """
    return DealBookingResponse(
        deal=internal_deal_to_shared_deal(data),
        audience_plan_snapshot=data.get("audience_plan_snapshot"),
        audience_match_summary=data.get("audience_match_summary"),
    )


# ---------------------------------------------------------------------------
# Negotiation surface (the seller side of the 422 fix, FD-5)
# ---------------------------------------------------------------------------


def negotiation_round_to_response(data: dict[str, Any]) -> NegotiationRoundResponse:
    """Map the internal counter-offer result dict to the shared response.

    The internal ``negotiation_service.counter_proposal`` returns float
    prices; the shared :class:`NegotiationRound` prices in :class:`Money`,
    in the seller currency: the only currency a buyer price is accepted in.
    """
    from ...models.currency import seller_currency

    currency = seller_currency()
    rounds_remaining = data.get("rounds_remaining")
    if rounds_remaining is not None:
        rounds_remaining = max(int(rounds_remaining), 0)
    return NegotiationRoundResponse(
        negotiation_id=data["negotiation_id"],
        status=NegotiationStatus(data.get("status", "active")),
        round=NegotiationRound(
            round_number=data.get("round_number", 1),
            buyer_price=float_to_money(data.get("buyer_price", 0.0), currency)
            or Money(amount_micros=0, currency=currency),
            seller_price=float_to_money(data.get("seller_price", 0.0), currency)
            or Money(amount_micros=0, currency=currency),
            action=NegotiationAction(data.get("action", "counter")),
            concession_pct=data.get("concession_pct", 0.0),
            cumulative_concession_pct=data.get("cumulative_concession_pct", 0.0),
            rationale=data.get("rationale", ""),
        ),
        rounds_remaining=rounds_remaining,
    )


def terminal_round_response(
    status_data: dict[str, Any],
    action: NegotiationAction,
    buyer_price: Optional[float] = None,
) -> NegotiationRoundResponse:
    """Build a terminal (accept/reject) response from negotiation history.

    Used for the buyer's ``accept``/``reject`` moves, which do not run the
    seller's price-evaluation engine (that stays untouched). Prices are
    taken from the last recorded round; ``accept`` may echo a ``buyer_price``.
    Both are in the seller currency, like every negotiation round.
    """
    from ...models.currency import seller_currency

    currency = seller_currency()
    rounds = status_data.get("rounds") or []
    last = rounds[-1] if rounds else {}
    buyer_p = buyer_price if buyer_price is not None else last.get("buyer_price", 0.0)
    seller_p = last.get("seller_price", buyer_p or 0.0)
    status = (
        NegotiationStatus.ACCEPTED
        if action is NegotiationAction.ACCEPT
        else NegotiationStatus.REJECTED
    )
    return NegotiationRoundResponse(
        negotiation_id=status_data["negotiation_id"],
        status=status,
        round=NegotiationRound(
            round_number=last.get("round_number", 1),
            buyer_price=float_to_money(buyer_p, currency)
            or Money(amount_micros=0, currency=currency),
            seller_price=float_to_money(seller_p, currency)
            or Money(amount_micros=0, currency=currency),
            action=action,
            # buyer_rationale, never rationale: this response is built from
            # STORED rounds, whose internal rationale names the seller's
            # guardrails (e.g. "Maximum N rounds reached" when the last round
            # was an engine walk-away). Older stored rounds without a
            # buyer_rationale fall back to empty, never to the internal one.
            rationale=last.get("buyer_rationale", ""),
        ),
        rounds_remaining=0,
    )


# ---------------------------------------------------------------------------
# Catalog surface
# ---------------------------------------------------------------------------

#: Registry-issued id of this seller org. The internal ProductDefinition
#: does not carry it (seller-local), so it is supplied at the boundary.
SELLER_ORGANIZATION_ID = "seller-premium-pub-001"

#: Internal long-form DealType values -> canonical short wire values.
_DEAL_TYPE_WIRE = {
    "programmaticguaranteed": "PG",
    "preferreddeal": "PD",
    "privateauction": "PA",
}


def _deal_type_wire_value(deal_type: Any) -> str:
    raw = getattr(deal_type, "value", deal_type)
    return _DEAL_TYPE_WIRE.get(str(raw), str(raw))


def internal_product_to_shared(product: Any) -> Product:
    """Map the seller's internal ``ProductDefinition`` to the shared Product.

    Seller-local fields with no home on the shared schema (inventory_type,
    minimum_impressions, the deal-type list, audience capability ids) ride
    in the reserved ``ext`` slot so nothing is silently dropped.

    ``floor_cpm`` is deliberately NOT one of them. The floor is the seller's
    negotiation reserve, one of the guardrails the shared ``Negotiation``
    primitive keeps off the wire; this mapper backs the anonymous
    ``GET /products`` catalog, so publishing it here told every caller the
    lowest price the seller would accept.

    ``inventory_type`` additionally populates the shared ``ad_formats``
    field (e.g. "display" -> ["display"], "video" -> ["video"]) so buyers
    filtering the catalog by adFormat can match products. Serving
    ``ad_formats: []`` with the taxonomy hidden in ``ext.inventory_type``
    made every adFormat-filtered client-side search return zero products.
    ``ext.inventory_type`` is kept as-is for existing consumers.
    """
    currency = getattr(product, "currency", "USD") or "USD"

    inventory_type = getattr(product, "inventory_type", None)
    ad_formats = [inventory_type] if inventory_type else []

    pricing_models = getattr(product, "supported_pricing_models", None) or []
    pricing_model = PricingModel.CPM
    if pricing_models:
        pricing_model = PricingModel(getattr(pricing_models[0], "value", pricing_models[0]))

    pricing_type = PricingType.FIXED
    internal_pt = getattr(product, "pricing_type", None)
    if internal_pt is not None:
        pricing_type = PricingType(getattr(internal_pt, "value", internal_pt))

    ext = {
        "inventory_type": inventory_type,
        "minimum_impressions": getattr(product, "minimum_impressions", None),
        "deal_types": [
            _deal_type_wire_value(dt)
            for dt in (getattr(product, "supported_deal_types", None) or [])
        ],
        "audience_capabilities": getattr(product, "audience_capabilities", None) or [],
    }

    return Product(
        product_id=product.product_id,
        seller_organization_id=SELLER_ORGANIZATION_ID,
        name=product.name,
        description=getattr(product, "description", None),
        base_price=float_to_money(getattr(product, "base_cpm", None), currency),
        pricing_type=pricing_type,
        pricing_model=pricing_model,
        delivery_type=DeliveryType.GUARANTEED,
        ad_formats=ad_formats,
        audience_targeting=getattr(product, "audience_targeting", None),
        ad_product_targeting=getattr(product, "ad_product_targeting", None),
        content_targeting=getattr(product, "content_targeting", None),
        available_impressions=getattr(product, "maximum_impressions", None),
        ext=ext,
    )


def products_to_list_response(
    products: list[Any],
    limit: int = 50,
    offset: int = 0,
) -> ProductListResponse:
    """Build the shared :class:`ProductListResponse` from internal products.

    Pagination is applied over the full internal catalog; ``total_count`` is
    the unpaginated size (shared catalog contract).
    """
    total = len(products)
    page = products[offset : offset + limit]
    return ProductListResponse(
        products=[internal_product_to_shared(p) for p in page],
        total_count=total,
        limit=limit,
        offset=offset,
    )
