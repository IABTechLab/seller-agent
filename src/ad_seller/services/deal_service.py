# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Deal lifecycle service.

Extracted from ``interfaces/api/main.py`` (EP-3.1): quote-to-deal booking,
template-based creation, curated deals, bulk operations, DSP export/push,
SSP distribution, and migration/deprecation/lineage.

Behavior-preserving — error semantics are expressed as ``HTTPException``
exactly as the endpoints raised them, and imports of storage/flows/clients
stay function-level so existing test patch points keep working.
"""

import asyncio
import copy
import hashlib
import logging
import uuid
import weakref
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import HTTPException

from ..models.currency import format_price, seller_currency
from ..models.supply_chain import published_schain
from . import order_service
from .flight_dates import require_flight_dates

logger = logging.getLogger(__name__)

# Dedicated logger for booking-time forensic events. Per proposal §5.1 Step 2
# / §6 row 14b, the seller logs the `audience_plan_id` hash at the moment a
# deal is minted carrying an audience plan. The buyer logs the same hash on
# its side via `ad_buyer.audience.booking`. Matching log entries are the
# forensic anchor for any future dispute about what was actually frozen.
booking_logger = logging.getLogger("ad_seller.audience.booking")


# =============================================================================
# Agentic audience match scoring (proposal §5.7 + §6 row 11)
# =============================================================================


def agentic_match_quality(score: float) -> str:
    """Bucket a [0, 1] match score into the spec's quality labels."""

    if score >= 0.85:
        return "STRONG"
    if score >= 0.65:
        return "MODERATE"
    if score >= 0.4:
        return "WEAK"
    return "POOR"


def deterministic_score(identifier: str) -> float:
    """sha256-derived deterministic [0, 1] mock score.

    Mock-quality is fine here -- per proposal §7, the SHA256-seeded mock is
    explicitly the load-bearing fake under every "agentic match score" we
    display in Epic 1; the real model is Epic 2 / E2-2.
    """

    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    # First 8 hex chars -> 32-bit unsigned int -> normalized to [0, 1].
    return int(digest[:8], 16) / 0xFFFFFFFF


# Wire-format §6.5 match-bucket labels. Note these differ from the
# `agentic_match_quality` labels used by `/agentic-audience/match`
# (which uses POOR for the lowest bucket); the booking response uses the
# `BookingResponse.MatchEntry` enum from the wire-format spec, which has
# `NONE` instead of `POOR`. Keeping the two scales separate avoids breaking
# the §11 endpoint contract while satisfying §6.5 on the booking surface.
def booking_match_label(score: float) -> str:
    """Wire-format §6.5 match-bucket label for a [0, 1] score."""

    if score >= 0.85:
        return "STRONG"
    if score >= 0.65:
        return "MODERATE"
    if score >= 0.4:
        return "WEAK"
    return "NONE"


def score_for_ref(ref: dict[str, Any]) -> float:
    """Deterministic mock match score for a single ref.

    Standard / contextual refs score against their `identifier`; agentic
    refs score against their embedding URI. Score range [0, 1]. Real
    similarity scoring is Epic 2 / E2-2; for Epic 1 the deterministic mock
    matches the rest of the seller's scoring surface.
    """

    identifier = ref.get("identifier") or ""
    return deterministic_score(identifier)


def match_entry_for_ref(ref: dict[str, Any]) -> dict[str, Any]:
    """Build one wire-format §6.5 `MatchEntry` for a single ref."""

    score = score_for_ref(ref)
    return {"match": booking_match_label(score), "score": round(score, 4)}


def build_audience_match_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """Assemble the wire-format §6.5 `audience_match_summary` for a plan.

    Returns the four-role shape (`primary`, `constraints`, `extensions`,
    `exclusions`) -- per the schema, empty arrays MAY be omitted but
    receivers MUST treat absence as empty, so we always emit them so the
    buyer's typed parser has stable structure.
    """

    summary: dict[str, Any] = {
        "primary": match_entry_for_ref(plan.get("primary") or {}),
        "constraints": [match_entry_for_ref(r) for r in (plan.get("constraints") or [])],
        "extensions": [match_entry_for_ref(r) for r in (plan.get("extensions") or [])],
        "exclusions": [match_entry_for_ref(r) for r in (plan.get("exclusions") or [])],
    }
    return summary


def match_agentic_audience(ref: dict[str, Any]) -> dict[str, Any]:
    """Match a buyer-supplied agentic `AudienceRef` against this seller.

    Per proposal §5.7 + §6 row 11. Returns a match score and quality bucket.
    The score is mock-quality (deterministic from sha256 of `identifier`);
    the real embedding-similarity model is Epic 2 (E2-2).
    """
    from ..models.audience_capabilities import build_capability_audience_block

    ref = ref or {}
    if ref.get("type") != "agentic":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_audience_ref",
                "message": "POST /agentic-audience/match requires audience_ref.type='agentic'",
            },
        )

    identifier = ref.get("identifier") or ""
    if not identifier:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_audience_ref",
                "message": "audience_ref.identifier is required",
            },
        )

    seller_caps = build_capability_audience_block()
    agentic_supported = bool(seller_caps.agentic.supported)

    if not agentic_supported:
        return {
            "audience_ref": ref,
            "match_confidence": 0.0,
            "match_quality": "POOR",
            "matched_capabilities": [],
            "agentic_supported_by_seller": False,
            "rationale": (
                "Seller does not advertise top-level agentic capability "
                "(audience_capabilities.agentic.supported=false); returning POOR."
            ),
        }

    score = deterministic_score(identifier)
    quality = agentic_match_quality(score)

    # `matched_capabilities` is a placeholder for the real model's
    # per-signal-type breakdown (E2-2). For now we mirror the seller's
    # advertised top-level agentic flag as a single capability label.
    matched: list[str] = []
    if quality != "POOR":
        matched.append("agentic")

    return {
        "audience_ref": ref,
        "match_confidence": round(score, 4),
        "match_quality": quality,
        "matched_capabilities": matched,
        "agentic_supported_by_seller": True,
        "rationale": (
            f"Deterministic mock score {round(score, 4)} -> {quality}. "
            "Real similarity model is tracked in Epic 2 (E2-2)."
        ),
    }


# =============================================================================
# Quote-to-deal booking (IAB Deals API v1.0)
# =============================================================================


async def _emit_deal_created(deal_data: dict[str, Any], source: str) -> None:
    """Publish ``deal.created`` for a deal just persisted by a booking path.

    Call it after the path's last write (quote marked booked, replaced deal
    deprecated), so a listener reading storage sees the finished state.

    ``source`` names the path (``quote``, ``template``, ``curated``,
    ``bulk``, ``migration``) so consumers of the event feed can tell how
    the deal came to exist.
    ``deal.created`` is audit-class (``AUDIT_EVENT_TYPES``): on bus failure
    the event is written to the audit fallback file and the booking still
    succeeds; if that write also fails the error propagates after the deal
    is already persisted.
    """
    from ..events.helpers import emit_event
    from ..events.models import EventType

    product = deal_data.get("product") or {}
    await emit_event(
        event_type=EventType.DEAL_CREATED,
        deal_id=deal_data.get("deal_id", ""),
        payload={
            "source": source,
            "deal_type": deal_data.get("deal_type"),
            "status": deal_data.get("status"),
            "product_id": product.get("product_id") or deal_data.get("product_id"),
            "quote_id": deal_data.get("quote_id"),
        },
    )


async def _resolve_accepted_negotiation(storage: Any, quote_id: str) -> Optional[dict[str, Any]]:
    """Return the ACCEPTED negotiation about ``quote_id``, or None.

    ``DealBookingRequest`` carries only the quote id, so the quote is the only
    handle the protocol offers for correlating a booking to a negotiation.
    An accepted negotiation indexes itself under
    ``negotiation_by_quote:{quote_id}`` (see
    ``negotiation_service._persist_negotiation``); that pointer names the key
    its record is stored under, whichever id the buyer led with.

    The direct read by quote id is retained as a fallback: a quote-led
    negotiation is itself stored under the quote id, and records written
    before the index existed have no pointer.
    """
    from ..storage.base import negotiation_by_quote_key

    negotiation = None
    pointer = await storage.get(negotiation_by_quote_key(quote_id))
    if isinstance(pointer, str) and pointer:
        negotiation = await storage.get_negotiation(pointer)
    if not negotiation:
        negotiation = await storage.get_negotiation(quote_id)

    if isinstance(negotiation, dict) and negotiation.get("status") == "accepted":
        return negotiation
    return None


def _quote_already_booked(status: Any) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": "quote_already_booked",
            "message": f"Quote status is '{status}', expected 'available'.",
        },
    )


async def _claim_quote(
    storage: Any, quote_id: str, as_read: dict[str, Any], claimed: dict[str, Any]
) -> bool:
    """Move a quote from the state it was read in to ``claimed``, atomically.

    Exactly one of any number of concurrent bookings, across workers, wins.
    """
    return bool(await storage.compare_and_set(f"quote:{quote_id}", as_read, claimed))


async def _release_quote_claim(
    storage: Any,
    quote_id: str,
    claimed: dict[str, Any],
    as_read: dict[str, Any],
    deal_id: str,
) -> None:
    """Return a quote claimed for a failed booking to the state it was read in.

    Never raises, so the booking's own error is what the caller sees. A quote
    that could not be restored is logged with the state found in storage, so
    an operator can repair a quote left booked for a deal that does not exist.
    """
    try:
        if await _claim_quote(storage, quote_id, claimed, as_read):
            return
        current = await storage.get_quote(quote_id)
        logger.warning(
            "Quote %s could not be restored after booking deal %s failed; "
            "stored status=%s deal_id=%s",
            quote_id,
            deal_id,
            current.get("status") if current else "missing",
            current.get("deal_id") if current else None,
        )
    except Exception as undo_error:
        logger.warning(
            "Could not undo the claim on quote %s for deal %s (%s)",
            quote_id,
            deal_id,
            type(undo_error).__name__,
        )


async def _remove_order_of_failed_booking(storage: Any, deal_data: dict[str, Any]) -> None:
    """Delete the order opened for a booking that failed. Never raises; a failure is logged."""
    order_id = deal_data.get("order_id")
    if not order_id:
        return
    try:
        await storage.delete_order(order_id)
    except Exception as undo_error:
        logger.warning(
            "Could not remove order %s after booking deal %s failed (%s)",
            order_id,
            deal_data.get("deal_id"),
            type(undo_error).__name__,
        )


async def book_deal(
    request: Any, buyer_id: Optional[str] = None, buyer_context: Any = None
) -> dict[str, Any]:
    """Book a deal from a previously issued quote (``DealBookingRequestModel``).

    Validates the quote, generates a Deal ID, and returns confirmed terms.
    This is the commit point — the quote becomes bound. When the request
    carries an ``audience_plan``, the plan is validated against seller
    capabilities, frozen onto the deal record as ``audience_plan_snapshot``,
    and the forensic hash is logged via ``ad_seller.audience.booking``.

    ``buyer_context`` is the booking caller's verified context; its seat IDs
    and advertiser domains become the deal's OpenRTB ``wseat``/``wadomain``.
    """
    from ..models.quotes import DealBookingResponse, DealBookingStatus, QuoteStatus
    from ..storage.factory import get_storage

    storage = await get_storage()

    # Retrieve the quote
    quote = await storage.get_quote(request.quote_id)
    as_read = copy.deepcopy(quote)
    if not quote:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "quote_not_found",
                "message": f"Quote '{request.quote_id}' not found.",
            },
        )

    # Lazy expiry check
    if quote.get("expires_at"):
        expires = datetime.fromisoformat(quote["expires_at"].rstrip("Z"))
        if datetime.utcnow() > expires:
            quote["status"] = QuoteStatus.EXPIRED.value
            if await _claim_quote(storage, request.quote_id, as_read, quote):
                await storage.set_quote(request.quote_id, quote, ttl=3600)
            raise HTTPException(
                status_code=410,
                detail={
                    "error": "quote_expired",
                    "message": "Quote has expired. Request a new quote.",
                },
            )

    # Validate status — must be "available"
    if quote.get("status") != QuoteStatus.AVAILABLE.value:
        raise _quote_already_booked(quote.get("status"))

    # Honor ACCEPTED negotiation state on this quote: when a negotiation about
    # this quote concluded accepted, the booking strikes the AGREED price, not
    # the stale quoted price. A quote with no accepted negotiation (including a
    # re-quote at the agreed price, the buyer's historical workaround) books
    # unchanged.
    #
    # Resolution goes through the quote index an accepted negotiation writes
    # (`negotiation_by_quote:{quote_id}` -> the key its record is stored
    # under). Passing the quote id straight to get_negotiation only ever
    # worked for a QUOTE-LED negotiation, which happens to be stored under the
    # quote id; a proposal-led one is stored under its `prop-` id, so the
    # lookup missed every time and the agreed price was silently dropped. The
    # direct read is kept as a fallback so quote-led negotiations recorded
    # before this index existed are still honored.
    negotiation = await _resolve_accepted_negotiation(storage, request.quote_id)
    if negotiation:
        rounds = negotiation.get("rounds") or []
        agreed_cpm = rounds[-1].get("seller_price") if rounds else None
        if agreed_cpm is None:
            # A negotiation that concluded accepted with no price is a corrupt
            # record. Booking it at list price is the worst available outcome —
            # it is exactly the silent overpayment this whole path exists to
            # prevent — so refuse instead.
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "negotiation_price_unresolved",
                    "message": (
                        f"Negotiation '{negotiation.get('negotiation_id')}' for quote "
                        f"'{request.quote_id}' is accepted but carries no agreed price. "
                        "Refusing to book at the un-negotiated quoted price."
                    ),
                },
            )
        quote = {
            **quote,
            "pricing": {
                **quote["pricing"],
                "final_cpm": agreed_cpm,
                "rationale": (
                    f"{quote['pricing'].get('rationale', '')} | Negotiated to "
                    f"{format_price(agreed_cpm, seller_currency())} CPM ({negotiation.get('negotiation_id')})"
                ).strip(" |"),
            },
        }

    # Pre-flight: if the buyer sent an audience_plan with this booking, validate
    # it against the seller's capability block. Per proposal §5.7 layer 3, any
    # unsupported part triggers a structured `audience_plan_unsupported` 400 so
    # the buyer's degrade_plan_for_seller() can retry.
    if request.audience_plan:
        from ..models.audience_capabilities import build_capability_audience_block
        from .audience_plan_validator import validate_audience_plan

        seller_caps = build_capability_audience_block()
        unsupported = validate_audience_plan(request.audience_plan, seller_caps)
        if unsupported:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "audience_plan_unsupported",
                    "unsupported": unsupported,
                },
            )

    # Generate deal
    now = datetime.utcnow()
    deal_id = f"DEMO-{uuid.uuid4().hex[:12].upper()}"
    deal_expires = now + timedelta(days=30)

    from ..models.quotes import QuotePricing, QuoteProductInfo, QuoteTerms
    from .deals_api import build_openrtb_deal_params, verified_deal_allow_lists

    wseat, wadomain = verified_deal_allow_lists(buyer_context)

    pricing = QuotePricing(**quote["pricing"])
    deal = DealBookingResponse(
        deal_id=deal_id,
        deal_type=quote["deal_type"],
        status=DealBookingStatus.PROPOSED,
        quote_id=request.quote_id,
        product=QuoteProductInfo(**quote["product"]),
        pricing=pricing,
        terms=QuoteTerms(**quote["terms"]),
        buyer_tier=quote.get("buyer_tier", "public"),
        expires_at=deal_expires.isoformat() + "Z",
        activation_instructions={
            "ttd": f"In The Trade Desk, create a new PMP deal with Deal ID: {deal_id}",
            "dv360": f"In DV360, add deal {deal_id} under Inventory > My Inventory > Deals",
            "xandr": f"In Xandr, navigate to Deals and enter Deal ID: {deal_id}",
        },
        openrtb_params=build_openrtb_deal_params(
            deal_id,
            quote["deal_type"],
            quote["pricing"]["final_cpm"],
            currency=pricing.currency,
            guaranteed_impressions=(quote.get("terms") or {}).get("impressions"),
            seat_ids=wseat,
            advertiser_domains=wadomain,
        ),
        created_at=now.isoformat() + "Z",
    )

    deal_data = deal.model_dump(mode="json")
    deal_data["schain"] = _build_seller_schain()
    if buyer_id:
        deal_data["buyer_id"] = buyer_id

    # Freeze the audience plan onto the deal record + compute per-role match
    # summary (proposal §5.1 Step 2 + wire-format §6.5). Both fields are added
    # only when the buyer supplied an audience_plan; legacy bookings remain
    # byte-for-byte identical.
    if request.audience_plan:
        plan_snapshot = dict(request.audience_plan)
        deal_data["audience_plan_snapshot"] = plan_snapshot
        deal_data["audience_match_summary"] = build_audience_match_summary(plan_snapshot)

        # Forensic anchor hash log (proposal §5.1 Step 2 / row 14b). Buyer
        # logs the same hash on its side via `ad_buyer.audience.booking`.
        plan_id = plan_snapshot.get("audience_plan_id") or ""
        booking_logger.info(
            "deal_booking deal_id=%s audience_plan_id=%s quote_id=%s",
            deal_id,
            plan_id,
            request.quote_id,
        )

    # Claim the quote for this deal before anything else is written, so
    # concurrent bookings of it can't each mint a deal.
    quote["status"] = QuoteStatus.BOOKED.value
    quote["deal_id"] = deal_id
    if not await _claim_quote(storage, request.quote_id, as_read, quote):
        current = await storage.get_quote(request.quote_id)
        raise _quote_already_booked((current or {}).get("status"))
    try:
        await order_service.open_order_for_deal(
            storage, deal_data, reason=f"Booked from quote {request.quote_id}"
        )
        await storage.set_quote(request.quote_id, quote, ttl=86400)
        # Store the deal in deal storage (coexists with proposal-based deals).
        # The snapshot fields land on the persisted record so
        # `honor_audience_plan_snapshot()` can read them at fulfillment time.
        await storage.set_deal(deal_id, deal_data)
    except BaseException:
        await _release_quote_claim(storage, request.quote_id, quote, as_read, deal_id)
        try:
            await storage.delete(f"deal:{deal_id}")
        except Exception as undo_error:
            logger.warning(
                "Could not remove deal %s after its booking failed (%s)",
                deal_id,
                type(undo_error).__name__,
            )
        await _remove_order_of_failed_booking(storage, deal_data)
        raise
    await _emit_deal_created(deal_data, source="quote")

    return deal_data


def _owner_of(buyer_context: Any) -> Optional[str]:
    """The buyer that owns a deal booked under ``buyer_context``, if it has an identity."""
    from .deal_lifecycle_service import owner_identity

    owner: Optional[str] = owner_identity(buyer_context.identity)
    return owner


async def get_deal(deal_id: str) -> dict[str, Any]:
    """Get the current status of a deal (lazy expiry for 'proposed')."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    deal = await storage.get_deal(deal_id)

    if not deal:
        raise HTTPException(
            status_code=404,
            detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
        )

    # Lazy expiry check for proposed deals
    if deal.get("status") == "proposed" and deal.get("expires_at"):
        expires = datetime.fromisoformat(deal["expires_at"].rstrip("Z"))
        if datetime.utcnow() > expires:
            deal["status"] = "expired"
            await storage.set_deal(deal_id, deal)
            await order_service.close_order_for_deal(
                storage, deal_id, reason="Deal expired before it was activated"
            )

    return deal


async def get_deal_performance(deal_id: str) -> dict[str, Any]:
    """Return delivery stats for a deal.

    Provides performance feedback for buyer SPO (Supply Path Optimization).

    If GAM is configured and the deal has a linked ``gam_order_id`` (set when
    the deal is trafficked into GAM), returns real delivery data from the ad
    server via ``GAMSoapClient.get_delivery_report`` (main PR #12 wiring,
    re-grounded in the service layer). Otherwise returns
    placeholder stats.
    """
    from ..config import get_settings
    from ..storage.factory import get_storage

    storage = await get_storage()
    deal = await storage.get_deal(deal_id)

    if not deal:
        raise HTTPException(
            status_code=404,
            detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
        )

    now = datetime.utcnow().isoformat() + "Z"
    settings = get_settings()

    # Real path: GAM configured + deal was trafficked into GAM
    gam_order_id = deal.get("gam_order_id") or (deal.get("metadata") or {}).get("gam_order_id")
    if (
        settings.gam_enabled
        and settings.gam_network_code
        and settings.gam_json_key_path
        and gam_order_id
    ):
        try:
            from ..clients.gam_soap_client import GAMSoapClient

            client = GAMSoapClient()
            client.connect()
            report = client.get_delivery_report([str(gam_order_id)], days=30)
            client.disconnect()

            summary = report.get("summary", {})
            impressions_served = summary.get("impressions", 0)
            impressions_available = 0
            for order in report.get("orders", []):
                for li in order.get("line_items", []):
                    goal = li.get("impressions_goal", 0)
                    if goal and goal > 0:
                        impressions_available += goal

            fill_rate = (
                round(impressions_served / impressions_available * 100, 1)
                if impressions_available
                else 0.0
            )
            revenue = summary.get("revenue_usd", 0.0)
            avg_cpm = round(revenue / impressions_served * 1000, 2) if impressions_served else 0.0
            pacing = (
                "not_started"
                if impressions_served == 0
                else "on_track"
                if fill_rate >= 40
                else "behind"
            )

            return {
                "deal_id": deal_id,
                "impressions_available": impressions_available,
                "impressions_served": impressions_served,
                "fill_rate": fill_rate,
                "win_rate": 0.0,
                "avg_cpm_actual": avg_cpm,
                "delivery_pacing": pacing,
                "last_updated": now,
            }
        except Exception:
            logger.exception(
                "GAM delivery report failed for deal %s (order %s) — "
                "falling back to placeholder stats",
                deal_id,
                gam_order_id,
            )

    # Fallback: placeholder stats (GAM not configured or order not yet trafficked)
    return {
        "deal_id": deal_id,
        "impressions_available": 1000000,
        "impressions_served": 0,
        "fill_rate": 0.0,
        "win_rate": 0.0,
        "avg_cpm_actual": 0.0,
        "delivery_pacing": "not_started",
        "last_updated": now,
    }


# =============================================================================
# Legacy proposal-based deal generation (POST /deals)
# =============================================================================


_BOOKABLE_PROPOSAL_STATUSES = ("accepted", "approved")

# Serializes the read-check-mint-store sequence per proposal. Process-local:
# it does not cover several worker processes, which would need a storage-level
# compare-and-set on the proposal's ``deal`` slot.
_proposal_deal_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


async def _blocking_approval_status(storage: Any, proposal: dict[str, Any]) -> Optional[str]:
    """Return the approval status that bars booking ``proposal``, or None.

    A ``proposal_decision`` approval that is pending, timed out or rejected
    bars booking even when a negotiation on the proposal was accepted. An
    operator ``counter`` decision is stored as ``rejected`` too, but it hands
    the proposal back to negotiation, so it does not bar booking.
    """
    from ..events.approval import ApprovalGate
    from ..events.models import ApprovalStatus

    approval_id = proposal.get("approval_id")
    if not approval_id:
        # Gated proposals stored before approval_id was recorded.
        return "pending" if proposal.get("status") == "pending_approval" else None

    gate = ApprovalGate(storage)
    request = await gate.get_request(approval_id)
    if request is None:
        return None
    if request.status in (ApprovalStatus.PENDING, ApprovalStatus.TIMED_OUT):
        return request.status.value
    if request.status == ApprovalStatus.REJECTED:
        response = await gate.get_response(approval_id)
        if response is None or response.decision != "counter":
            return request.status.value
    return None


async def generate_deal_from_proposal(
    proposal_id: str,
    buyer_context: Any,
    api_key_id: Optional[str] = None,
    *,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Generate a deal from a stored, accepted proposal (legacy ``POST /deals``).

    - Unknown proposal: 404 ``proposal_not_found``.
    - Not submitted by the caller's API key: 409 ``proposal_not_bookable``.
      Ownership is the submitting key's ``key_id`` recorded at submission
      (``buyer_key_id``); records without one fall back to the key-derived
      pricing key (``buyer_key``). Keys get no override here, operator keys
      included. A proposal submitted without a key has no owner and cannot
      be turned into a deal here.
    - Stored before ownership was recorded (none of ``buyer_key_id``,
      ``buyer_key``, ``buyer_auth``): 409 ``proposal_owner_unknown``, for
      every key including operator keys; the buyer resubmits the proposal.
    - Not accepted (the proposal decision, an approval, or an accepted
      negotiation): 409 ``proposal_not_accepted``. A pending, timed-out or
      rejected approval wins over an accepted negotiation.

    - Priced below the product's ``floor_cpm`` in ``catalog`` (the floor the
      proposal evaluation uses): 422 ``below_floor_price``, without the
      floor. A product no longer in the catalog is 409 ``product_unavailable``.

    The deal carries the proposal's terms; an accepted negotiation's agreed
    price replaces the proposed price. A repeat call, including a concurrent
    one, returns the deal already generated for the proposal.
    """
    lock = _proposal_deal_locks.setdefault(proposal_id, asyncio.Lock())
    async with lock:
        return await _generate_deal_from_proposal_locked(
            proposal_id, buyer_context, api_key_id, catalog
        )


def _refuse_below_floor(proposal: dict[str, Any], price: Any, catalog: dict[str, Any]) -> None:
    """Refuse a legacy deal priced below the product's floor, before it is minted."""
    product_id = proposal.get("product_id")
    product = (catalog.get("products") or {}).get(product_id)
    if product is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "product_unavailable",
                "message": f"Product '{product_id}' is not in the seller's catalog.",
            },
        )
    floor = getattr(product, "floor_cpm", None)
    if floor is not None and (price is None or float(price) < float(floor)):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "below_floor_price",
                "message": (
                    f"Proposal '{proposal.get('proposal_id')}' is priced below the seller's "
                    "minimum for this product. Accept the seller's counter or negotiate a price."
                ),
            },
        )


async def _generate_deal_from_proposal_locked(
    proposal_id: str,
    buyer_context: Any,
    api_key_id: Optional[str],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    from ..flows import DealGenerationFlow
    from ..storage.factory import get_storage

    storage = await get_storage()
    proposal = await storage.get_proposal(proposal_id)
    if not isinstance(proposal, dict):
        raise HTTPException(
            status_code=404,
            detail={
                "error": "proposal_not_found",
                "message": f"Proposal '{proposal_id}' not found.",
            },
        )

    if not any(field in proposal for field in ("buyer_key_id", "buyer_key", "buyer_auth")):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "proposal_owner_unknown",
                "message": (
                    f"Proposal '{proposal_id}' was stored before the seller recorded which "
                    "API key submitted it, so it cannot be turned into a deal. Resubmit it "
                    "with POST /proposals."
                ),
            },
        )

    keyed_caller = getattr(buyer_context, "authentication_method", None) == "api_key"
    owner_key_id = proposal.get("buyer_key_id")
    if owner_key_id:
        owned = keyed_caller and api_key_id is not None and api_key_id == owner_key_id
    else:
        owned = (
            keyed_caller
            and proposal.get("buyer_auth") == "api_key"
            and proposal.get("buyer_key") == buyer_context.get_pricing_key()
        )
    if not owned:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "proposal_not_bookable",
                "message": f"Proposal '{proposal_id}' was not submitted by this API key.",
            },
        )

    if isinstance(proposal.get("deal"), dict):
        return proposal["deal"]

    approval_status = await _blocking_approval_status(storage, proposal)
    if approval_status is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "proposal_not_accepted",
                "message": (
                    f"Proposal '{proposal_id}' has a '{approval_status}' approval; only "
                    "approved proposals can be turned into deals."
                ),
            },
        )

    price = proposal.get("accepted_price", proposal.get("price"))
    accepted = proposal.get("status") in _BOOKABLE_PROPOSAL_STATUSES
    negotiation = await storage.get_negotiation(proposal_id)
    if isinstance(negotiation, dict) and negotiation.get("status") == "accepted":
        rounds = negotiation.get("rounds") or []
        agreed = rounds[-1].get("seller_price") if rounds else None
        if agreed is not None:
            price, accepted = agreed, True
    if not accepted:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "proposal_not_accepted",
                "message": (
                    f"Proposal '{proposal_id}' is '{proposal.get('status')}'; only accepted "
                    "or approved proposals can be turned into deals."
                ),
            },
        )

    _refuse_below_floor(proposal, price, catalog)

    from .deals_api import verified_deal_allow_lists

    wseat, wadomain = verified_deal_allow_lists(buyer_context)
    flow = DealGenerationFlow()
    result = flow.generate_deal(
        proposal_id=proposal_id,
        proposal_data={
            "status": "accepted",
            "deal_type": proposal.get("deal_type"),
            "price": price,
            "product_id": proposal.get("product_id"),
            "impressions": proposal.get("impressions"),
            "start_date": proposal.get("start_date"),
            "end_date": proposal.get("end_date"),
            "buyer_id": proposal.get("buyer_id") or "",
            "wseat": wseat,
            "wadomain": wadomain,
        },
    )

    if not result.get("deal_id"):
        raise HTTPException(status_code=400, detail="Failed to generate deal")

    await storage.set_proposal(proposal_id, {**proposal, "deal": result})
    return result


# =============================================================================
# Template-based deal creation (Deal Library Phase 4)
# =============================================================================


async def create_deal_from_template(
    request: Any,
    buyer_context: Any,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Create a deal directly from template parameters (quote + auto-book).

    Product resolution now reads the single cached catalog source
    (EP-3.3) instead of running ProductSetupFlow per request.
    Returns the created deal data dict (includes ``schain``).
    """
    from ..models.quotes import DealBookingStatus
    from ..storage.factory import get_storage

    deal_type_str = _normalize_deal_type_code(request.deal_type)
    if deal_type_str is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_deal_type",
                "message": f"Deal type must be one of: PG, PD, PA. Got: {request.deal_type}",
            },
        )

    # PG requires impressions
    if deal_type_str == "PG" and not request.impressions:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "pg_requires_impressions",
                "message": "Programmatic Guaranteed deals require an impressions count.",
            },
        )

    product = catalog["products"].get(request.product_id)
    if not product:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "product_not_found",
                "message": f"Product '{request.product_id}' not found in catalog.",
            },
        )

    final_cpm = await _seller_cpm(
        product, request.product_id, deal_type_str, request.impressions, buyer_context
    )
    _check_buyer_max_cpm(request.max_cpm, final_cpm, request.product_id, deal_type_str)

    # Auto-book: generate deal directly (skip separate quote step)
    now = datetime.utcnow()
    deal_id = f"DEMO-{uuid.uuid4().hex[:12].upper()}"

    flight_start, flight_end = require_flight_dates(request.flight_start, request.flight_end)

    deal_data = {
        "deal_id": deal_id,
        "deal_type": deal_type_str,
        "status": DealBookingStatus.CONFIRMED.value,
        "product_id": request.product_id,
        "actual_price_cpm": final_cpm,
        "currency": seller_currency(),
        "impressions": request.impressions,
        "flight_start": flight_start,
        "flight_end": flight_end,
        "buyer_tier": buyer_context.effective_tier.value,
        "buyer_id": _owner_of(buyer_context),
        "notes": request.notes,
        "created_at": now.isoformat() + "Z",
        "activation_instructions": {
            "ttd": f"In The Trade Desk, create a new PMP deal with Deal ID: {deal_id}",
            "dv360": f"In DV360, add deal {deal_id} under Inventory > My Inventory > Deals",
            "amazon": f"In Amazon DSP, navigate to Supply > Deals and add Deal ID: {deal_id}",
            "xandr": f"In Xandr, navigate to Deals and enter Deal ID: {deal_id}",
        },
    }
    deal_data.update(_template_deal_openrtb(deal_id, deal_type_str, final_cpm, deal_data))

    # Build schain for the deal response
    deal_data["schain"] = _build_seller_schain()

    storage = await get_storage()
    await order_service.open_order_for_deal(storage, deal_data, reason="Booked from template")
    await storage.set_deal(deal_id, deal_data)
    await _emit_deal_created(deal_data, source="template")

    return deal_data


async def _seller_cpm(
    product: Any,
    product_id: str,
    deal_type: str,
    impressions: Optional[int],
    buyer_context: Any,
) -> float:
    """The seller's CPM for these terms at the buyer's verified tier.

    Base price is the operator rate card's override when one is stored and
    matches this product's inventory type (issue #69), else honest catalog
    pricing: base_cpm falling back to floor_cpm; unpriced products with no
    matching rate card entry are still a 422, never a fabricated price.
    """
    from ..engines.pricing_rules_engine import PricingRulesEngine
    from ..models.pricing_tiers import TieredPricingConfig
    from . import rate_card_service

    engine = PricingRulesEngine(TieredPricingConfig(seller_organization_id="default"))
    decision = engine.calculate_price(
        product_id=product_id,
        base_price=await rate_card_service.resolve_base_cpm(product),
        buyer_context=buyer_context,
        deal_type=_quote_deal_type_map()[deal_type],
        volume=impressions or 0,
        inventory_type=product.inventory_type,
    )
    return float(decision.final_price)


def _check_buyer_max_cpm(
    max_cpm: Optional[float], seller_cpm: float, product_id: str, deal_type: str
) -> None:
    """Reject a buyer whose maximum CPM is below the seller's price (422)."""
    if max_cpm is not None and max_cpm < seller_cpm:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "below_floor_price",
                "message": f"Buyer max CPM {format_price(max_cpm, seller_currency())} is below seller minimum {format_price(seller_cpm, seller_currency())}.",
                "seller_minimum_cpm": seller_cpm,
                "buyer_max_cpm": max_cpm,
                "product_id": product_id,
                "deal_type": deal_type,
            },
        )


def _curated_migration_price(
    curator: dict[str, Any],
    product: Any,
    stored_base_cpm: Optional[float],
    impressions: Optional[int],
) -> dict[str, Any]:
    """Re-price a curated deal as it was created: base price plus the curator's fee.

    The base is the product's priceable CPM, or the stored base when the
    deal has no catalog product. The curator must still be registered and
    active, as at creation.
    """
    from .catalog_service import priceable_cpm
    from .curator_registry import build_curator_registry

    if product is not None:
        base_cpm = priceable_cpm(product)
    elif stored_base_cpm is not None:
        base_cpm = float(stored_base_cpm)
    else:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "curated_base_price_unknown",
                "message": "Curated deal has no product and no stored base price to re-price from.",
            },
        )

    registry = build_curator_registry()
    try:
        registered = registry.get(curator.get("curator_id", ""))
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "curator_not_found",
                "message": f"Curator '{curator.get('curator_id')}' not registered.",
            },
        )
    if not registered.is_active:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "curator_inactive",
                "message": f"Curator '{registered.name}' is not active.",
            },
        )

    curated = registry.create_curated_deal(
        curator_id=registered.curator_id,
        deal_id="pending",
        base_cpm=base_cpm,
        impressions=impressions or 0,
    )
    return {
        "base_cpm": base_cpm,
        "curator_fee_cpm": curated.curator_fee_cpm,
        "total_cpm": curated.total_cpm,
        "curator": {**curator, "fee": registered.fee.model_dump()},
    }


def _quote_deal_type_map():
    from ..models.core import DealType

    return {
        "PG": DealType.PROGRAMMATIC_GUARANTEED,
        "PD": DealType.PREFERRED_DEAL,
        "PA": DealType.PRIVATE_AUCTION,
    }


_DEAL_TYPE_ALIASES: dict[str, str] = {
    "PG": "PG",
    "PROGRAMMATICGUARANTEED": "PG",
    "PROGRAMMATIC_GUARANTEED": "PG",
    "PD": "PD",
    "PREFERREDDEAL": "PD",
    "PREFERRED_DEAL": "PD",
    "PA": "PA",
    "PRIVATEAUCTION": "PA",
    "PRIVATE_AUCTION": "PA",
}


def _normalize_deal_type_code(raw: str) -> Optional[str]:
    """Map any accepted deal-type spelling to its canonical short code.

    Returns ``None`` when ``raw`` matches none of the accepted spellings.
    """
    return _DEAL_TYPE_ALIASES.get(raw.upper())


def _template_deal_openrtb(
    deal_id: str, deal_type: str, price: float, deal_data: dict[str, Any]
) -> dict[str, Any]:
    """``guaranteed`` and OpenRTB deal parameters for a template-booked or migrated deal."""
    from .deals_api import build_openrtb_deal_params

    return {
        "guaranteed": deal_type == "PG",
        "openrtb_params": build_openrtb_deal_params(
            deal_id,
            deal_type,
            price,
            currency=deal_data["currency"],
            seat_ids=deal_data.get("buyer_seat_ids") or None,
            advertiser_domains=deal_data.get("advertiser_domains") or None,
            guaranteed_impressions=deal_data.get("impressions"),
        ),
    }


def _generic_export_record(deal: dict[str, Any]) -> dict[str, Any]:
    record = {**deal, "currency": _stored_deal_currency(deal)}
    if "schain" in record:
        record["schain"] = published_schain(record["schain"])
    return record


def _build_seller_schain(extra_nodes: Optional[list[Any]] = None) -> Optional[dict[str, Any]]:
    """This seller's schain, or ``None`` when its identity isn't configured."""
    from ..config import get_settings
    from ..models.supply_chain import build_seller_schain

    return build_seller_schain(get_settings(), extra_nodes)


# =============================================================================
# Bulk deal operations (Deal Library Phase 5)
# =============================================================================


async def bulk_deal_operations(
    operations: list[Any], *, cancel_allowed: bool = False
) -> list[dict[str, Any]]:
    """Process a batch of deal operations (create/update/cancel).

    Each operation is processed independently; returns per-operation
    result dicts (index/action/success/deal_id/error). A cancel succeeds
    only when ``cancel_allowed`` (the seller's operator); buyers cancel
    through ``POST /api/v1/deals/{deal_id}/cancel``.
    """
    from ..models.quotes import DealBookingStatus, QuoteStatus
    from ..storage.factory import get_storage

    storage = await get_storage()
    results: list[dict[str, Any]] = []

    def _result(index: int, action: str, success: bool, deal_id=None, error=None):
        return {
            "index": index,
            "action": action,
            "success": success,
            "deal_id": deal_id,
            "error": error,
        }

    for i, op in enumerate(operations):
        try:
            if op.action == "create":
                if not op.quote_id:
                    results.append(
                        _result(i, "create", False, error="quote_id is required for create")
                    )
                    continue

                quote = await storage.get_quote(op.quote_id)
                if not quote:
                    results.append(
                        _result(i, "create", False, error=f"Quote '{op.quote_id}' not found")
                    )
                    continue
                as_read = copy.deepcopy(quote)

                if quote.get("status") != QuoteStatus.AVAILABLE.value:
                    results.append(
                        _result(
                            i,
                            "create",
                            False,
                            error=f"Quote status is '{quote.get('status')}', expected 'available'",
                        )
                    )
                    continue

                # Generate deal
                now = datetime.utcnow()
                deal_id = f"DEMO-{uuid.uuid4().hex[:12].upper()}"

                deal_data = {
                    "deal_id": deal_id,
                    "quote_id": op.quote_id,
                    "status": DealBookingStatus.CONFIRMED.value,
                    # Carry the booked terms from the quote so the deal is
                    # readable through GET /api/v1/deals/{deal_id} (the
                    # shared Deal primitive requires deal_type; issue #73).
                    "deal_type": quote.get("deal_type"),
                    "product": quote.get("product", {}),
                    "pricing": quote.get("pricing", {}),
                    "terms": quote.get("terms", {}),
                    "buyer_tier": quote.get("buyer_tier", "public"),
                    "created_at": now.isoformat() + "Z",
                    "notes": op.notes,
                }
                quote["status"] = QuoteStatus.BOOKED.value
                quote["deal_id"] = deal_id
                if not await _claim_quote(storage, op.quote_id, as_read, quote):
                    current = await storage.get_quote(op.quote_id) or {}
                    results.append(
                        _result(
                            i,
                            "create",
                            False,
                            error=f"Quote status is '{current.get('status')}', expected 'available'",
                        )
                    )
                    continue
                try:
                    await order_service.open_order_for_deal(
                        storage, deal_data, reason=f"Bulk booking from quote {op.quote_id}"
                    )
                    await storage.set_quote(op.quote_id, quote)
                    await storage.set_deal(deal_id, deal_data)
                except Exception:
                    await _release_quote_claim(storage, op.quote_id, quote, as_read, deal_id)
                    await _remove_order_of_failed_booking(storage, deal_data)
                    raise
                await _emit_deal_created(deal_data, source="bulk")

                results.append(_result(i, "create", True, deal_id=deal_id))

            elif op.action == "cancel":
                if not cancel_allowed:
                    results.append(
                        _result(
                            i,
                            "cancel",
                            False,
                            deal_id=op.deal_id,
                            error=(
                                "Only the seller's operator can cancel deals in bulk; "
                                "use POST /api/v1/deals/{deal_id}/cancel."
                            ),
                        )
                    )
                    continue
                if not op.deal_id:
                    results.append(
                        _result(i, "cancel", False, error="deal_id is required for cancel")
                    )
                    continue

                deal = await storage.get_deal(op.deal_id)
                if not deal:
                    results.append(
                        _result(i, "cancel", False, error=f"Deal '{op.deal_id}' not found")
                    )
                    continue

                deal["status"] = "cancelled"
                deal["cancelled_at"] = datetime.utcnow().isoformat() + "Z"
                deal["cancel_reason"] = op.notes or "Cancelled via bulk operation"
                await storage.set_deal(op.deal_id, deal)
                await order_service.close_order_for_deal(
                    storage, op.deal_id, reason=f"Deal cancelled: {deal['cancel_reason']}"
                )

                results.append(_result(i, "cancel", True, deal_id=op.deal_id))

            elif op.action == "update":
                if not op.deal_id:
                    results.append(
                        _result(i, "update", False, error="deal_id is required for update")
                    )
                    continue

                deal = await storage.get_deal(op.deal_id)
                if not deal:
                    results.append(
                        _result(i, "update", False, error=f"Deal '{op.deal_id}' not found")
                    )
                    continue

                if op.notes:
                    deal["notes"] = op.notes
                deal["updated_at"] = datetime.utcnow().isoformat() + "Z"
                await storage.set_deal(op.deal_id, deal)

                results.append(_result(i, "update", True, deal_id=op.deal_id))

            else:
                results.append(
                    _result(
                        i,
                        op.action,
                        False,
                        error=f"Unknown action '{op.action}'. Must be create, update, or cancel.",
                    )
                )

        except Exception as e:
            results.append(_result(i, op.action, False, error=str(e)))

    return results


# =============================================================================
# Deal export for DSP connectors (Deal Library Phase 4)
# =============================================================================


async def list_deals(status: Optional[str] = None) -> list[dict[str, Any]]:
    """Return every stored deal, optionally filtered by status.

    Both booking paths persist deals under ``deal:<id>``; the storage
    backend enumerates them via ``list_deals()`` (a ``deal:*`` key scan).
    """
    from ..storage.factory import get_storage

    storage = await get_storage()
    deals = await storage.list_deals()
    if status:
        deals = [d for d in deals if d.get("status") == status]
    return deals


def _stored_deal_cpm(deal: dict[str, Any]) -> Optional[float]:
    """The CPM a stored deal is booked at, whichever booking path wrote it."""
    if deal.get("actual_price_cpm") is not None:
        return deal["actual_price_cpm"]
    pricing = deal.get("pricing")
    if isinstance(pricing, dict) and pricing.get("final_cpm") is not None:
        return pricing["final_cpm"]
    return deal.get("total_cpm")


def _stored_deal_currency(deal: dict[str, Any]) -> str:
    """The currency a stored deal is priced in.

    Records written before deals carried a currency were all priced in USD.
    """
    pricing = deal.get("pricing")
    pricing_currency = pricing.get("currency") if isinstance(pricing, dict) else None
    return deal.get("currency") or pricing_currency or "USD"


def _outgoing_deal_currency(stored_deal: Optional[dict[str, Any]], explicit_price: Any) -> str:
    """The currency to send a deal out in.

    A stored deal keeps its own currency unless the caller supplies a new price,
    which is in the seller currency.
    """
    currency: str = (
        _stored_deal_currency(stored_deal)
        if stored_deal and not explicit_price
        else seller_currency()
    )
    return currency


def _dv360_money(cpm: Optional[float], currency: str) -> dict[str, Any]:
    units, nanos = divmod(round((cpm or 0) * 1_000_000_000), 1_000_000_000)
    return {"currencyCode": currency, "units": str(units), "nanos": nanos}


async def export_deals(format: str = "generic", status: Optional[str] = None) -> dict[str, Any]:
    """Export deals in DSP-native format for platform connectors."""
    all_deals = await list_deals(status=status)

    if format == "ttd":
        # The Trade Desk format
        return {
            "format": "ttd",
            "deals": [
                {
                    "DealId": d.get("deal_id"),
                    "DealType": "ProgrammaticGuaranteed"
                    if d.get("deal_type") == "PG"
                    else "PreferredDeal"
                    if d.get("deal_type") == "PD"
                    else "PrivateAuction",
                    "BidFloor": _stored_deal_cpm(d) or 0,
                    "Currency": _stored_deal_currency(d),
                    "Status": "Active" if d.get("status") == "confirmed" else "Inactive",
                }
                for d in all_deals
            ],
        }
    elif format == "dv360":
        # Display & Video 360 format
        return {
            "format": "dv360",
            "deals": [
                {
                    "dealId": d.get("deal_id"),
                    "displayName": f"Deal {d.get('deal_id')}",
                    "dealType": d.get("deal_type", "PD"),
                    "fixedCpm": _dv360_money(_stored_deal_cpm(d), _stored_deal_currency(d)),
                    "status": "ACCEPTED" if d.get("status") == "confirmed" else "PENDING",
                }
                for d in all_deals
            ],
        }
    elif format == "amazon":
        # Amazon DSP format
        return {
            "format": "amazon",
            "deals": [
                {
                    "dealId": d.get("deal_id"),
                    "dealName": f"Deal {d.get('deal_id')}",
                    "auctionType": "FIXED_PRICE"
                    if d.get("deal_type") in ("PG", "PD")
                    else "SECOND_PRICE",
                    "priceAmount": _stored_deal_cpm(d) or 0,
                    "priceCurrency": _stored_deal_currency(d),
                }
                for d in all_deals
            ],
        }
    elif format == "xandr":
        # Xandr format
        return {
            "format": "xandr",
            "deals": [
                {
                    "id": d.get("deal_id"),
                    "name": f"Deal {d.get('deal_id')}",
                    "type": {"1": "PG", "2": "PD", "3": "PA"}.get(
                        d.get("deal_type"), d.get("deal_type")
                    ),
                    "floor_price": _stored_deal_cpm(d) or 0,
                    "currency": _stored_deal_currency(d),
                    "active": d.get("status") == "confirmed",
                }
                for d in all_deals
            ],
        }
    else:
        # Generic format
        from .deals_api import stored_deal_openrtb_params

        deals = []
        for d in all_deals:
            params = stored_deal_openrtb_params(d)
            deals.append({**d, "openrtb_params": params} if params is not None else d)
        return {
            "format": "generic",
            "deals": [_generic_export_record(d) for d in deals],
            "count": len(deals),
        }


# =============================================================================
# IAB Deals API v1.0 — Deal Push & Status
# =============================================================================


async def push_deal_to_buyers(request: Any) -> dict[str, Any]:
    """Push a deal to one or more buyer endpoints via IAB Deals API v1.0."""
    from ..config import get_settings
    from ..storage.factory import get_storage
    from .deals_api import DealsAPIService, stored_deal_allow_lists

    settings = get_settings()
    service = DealsAPIService()

    # Try to load deal from storage first
    storage = await get_storage()
    stored_deal = await storage.get_deal(request.deal_id)

    # Build IAB Deal object
    deal_type = request.deal_type or (stored_deal or {}).get("deal_type", "PD")
    if _normalize_deal_type_code(str(deal_type)) is None:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_deal_type",
                "message": f"Deal type must be one of: PG, PD, PA. Got: {deal_type}",
            },
        )
    price = request.price or _stored_deal_cpm(stored_deal or {}) or 0
    currency = _outgoing_deal_currency(stored_deal, request.price)

    stored_seats, stored_domains = stored_deal_allow_lists(stored_deal)
    deal_obj = service.build_deal_object(
        deal_id=request.deal_id,
        deal_type=deal_type,
        price=price,
        currency=currency,
        name=request.name or (stored_deal or {}).get("name"),
        impressions=request.impressions or (stored_deal or {}).get("impressions"),
        flight_start=request.flight_start or (stored_deal or {}).get("flight_start"),
        flight_end=request.flight_end or (stored_deal or {}).get("flight_end"),
        buyer_seat_ids=request.buyer_seat_ids or stored_seats,
        advertiser_domains=stored_domains,
        seller_id=getattr(settings, "seller_organization_id", None),
        seller_domain=getattr(settings, "seller_domain", None),
    )

    # Build buyer configs
    buyer_configs = []
    for i, url in enumerate(request.buyer_urls):
        config = {"url": url}
        if request.buyer_api_keys and i < len(request.buyer_api_keys):
            config["api_key"] = request.buyer_api_keys[i]
        buyer_configs.append(config)

    # Push to all buyers
    results = await service.push_deal_to_multiple_buyers(deal_obj, buyer_configs)

    return {
        "deal_id": request.deal_id,
        "pushed_to": len(results),
        "succeeded": sum(1 for r in results if r.success),
        "failed": sum(1 for r in results if not r.success),
        "results": [r.model_dump() for r in results],
    }


async def get_deal_buyer_status(deal_id: str, buyer_url: str) -> dict[str, Any]:
    """Query a buyer for their acceptance status of a deal."""
    from .deals_api import DealsAPIService

    service = DealsAPIService()
    result = await service.query_deal_status(deal_id, buyer_url)
    return result.model_dump()


# =============================================================================
# SSP deal distribution
# =============================================================================


async def _resolve_dsp_id_or_pending_approval(
    ssp: Any,
    create_request: Any,
    deal_id: str,
) -> Optional[dict[str, Any]]:
    """Resolve create_request.dsp_id from buyer_seat_ids if not already set.

    Mutates create_request.dsp_id in place when exactly one DSP owns every
    seat ID. Raises a 400 if any seat has no active match or the seats share
    no DSP (a deal can target only one). If more than one DSP owns every
    seat (a seat ID collision), creates a pending ApprovalGate request instead of guessing which one is
    correct, and returns the response dict the caller should return
    immediately — the actual create_deal() call happens later, via the
    ssp_distribution/dsp_resolution resume path, once a human picks one.

    Returns None if no gating was needed: dsp_id was already set, no seat
    IDs were given, the SSP doesn't support seat resolution at all, or
    resolution found exactly one candidate.
    """
    if create_request.dsp_id is not None or not create_request.buyer_seat_ids:
        return None

    resolver = getattr(ssp, "resolve_dsp_ids_for_seat_ids", None)
    if resolver is None:
        return None

    seat_ids = create_request.buyer_seat_ids
    matches = await resolver(seat_ids)

    # A deal carries a single dspID, so it must be valid for every seat.
    dsps_by_seat: dict[str, set[int]] = {s: set() for s in seat_ids}
    for m in matches:
        dsps_by_seat.setdefault(m.requested_seat_id, set()).add(m.dsp_id)

    unmatched = [s for s in seat_ids if not dsps_by_seat[s]]
    if unmatched:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "dsp_resolution_failed",
                "message": f"No active DSP found for seat ID(s): {unmatched}",
            },
        )

    distinct_dsp_ids = sorted(set.intersection(*(dsps_by_seat[s] for s in seat_ids)))
    if not distinct_dsp_ids:
        mapping = {s: sorted(dsps_by_seat[s]) for s in seat_ids}
        raise HTTPException(
            status_code=400,
            detail={
                "error": "dsp_resolution_failed",
                "message": (
                    f"Seat IDs do not belong to a single DSP (seat -> DSP IDs: {mapping}). "
                    "A deal can target only one DSP; create a separate deal per DSP."
                ),
            },
        )
    if len(distinct_dsp_ids) == 1:
        create_request.dsp_id = distinct_dsp_ids[0]
        return None

    candidates = [m for m in matches if m.dsp_id in distinct_dsp_ids]

    from ..events.approval import ApprovalGate
    from ..storage.factory import get_storage

    storage = await get_storage()
    gate = ApprovalGate(storage)
    approval_req = await gate.request_approval(
        flow_id=f"ssp-distribute-{deal_id}",
        flow_type="ssp_distribution",
        gate_name="dsp_resolution",
        context={
            "seat_ids": create_request.buyer_seat_ids,
            "candidates": [m.model_dump() for m in candidates],
        },
        flow_state_snapshot={
            "ssp_name": ssp.ssp_type.value,
            "create_request": create_request.model_dump(mode="json"),
        },
        deal_id=deal_id,
    )
    return {
        "status": "pending_approval",
        "approval_id": approval_req.approval_id,
        "message": (
            f"Seat ID(s) {create_request.buyer_seat_ids} matched multiple DSPs "
            f"{distinct_dsp_ids}; a human must select the correct one via "
            f"POST /approvals/{approval_req.approval_id}/decide "
            '(modifications={"selected_dsp_id": <id>}) before this deal can be created.'
        ),
    }


async def distribute_deal_via_ssp(request: Any) -> dict[str, Any]:
    """Distribute a deal through configured SSP(s) or deal-sync providers."""
    from ..clients.deal_sync_factory import build_deal_sync_registry
    from ..clients.ssp_base import SSPDealCreateRequest, SSPDealOutcomeUnknownError, SSPDealType
    from ..clients.ssp_factory import build_ssp_registry
    from ..storage.factory import get_storage
    from .deals_api import stored_deal_allow_lists

    ssp_registry = build_ssp_registry()
    sync_registry = build_deal_sync_registry()

    if not ssp_registry.list_ssps() and not sync_registry.list_providers():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "no_connectors_configured",
                "message": (
                    "No connectors configured. "
                    "Set SSP_CONNECTORS or DEAL_SYNC_CONNECTORS in environment."
                ),
            },
        )

    # Resolve client — try SSP first, then deal-sync
    client: Any = None
    is_deal_sync = False
    try:
        if request.ssp_name:
            try:
                client = ssp_registry.get_client(request.ssp_name)
            except KeyError:
                client = sync_registry.get_client(request.ssp_name)
                is_deal_sync = True
        else:
            if ssp_registry.list_ssps():
                client = ssp_registry.get_client_for(
                    inventory_type=request.inventory_type,
                    deal_type=request.deal_type,
                )
            else:
                client = sync_registry.get_default()
                is_deal_sync = True
    except (KeyError, RuntimeError) as e:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "ssp_routing_failed",
                "message": str(e),
                "available_ssps": ssp_registry.list_ssps(),
                "available_deal_sync_providers": sync_registry.list_providers(),
            },
        )

    # Map deal type
    deal_type_map = {
        "PMP": SSPDealType.PMP,
        "PG": SSPDealType.PG,
        "PREFERRED": SSPDealType.PREFERRED,
        "pmp": SSPDealType.PMP,
        "pg": SSPDealType.PG,
        "preferred": SSPDealType.PREFERRED,
    }

    # Same fallback push_deal_to_buyers already uses: no MCP tool lets the
    # LLM set buyer_seat_ids on this route, so without this a stored deal's
    # seat IDs (set at creation time) would never reach DSP resolution.
    storage = await get_storage()
    stored_deal = await storage.get_deal(request.deal_id)

    create_request = SSPDealCreateRequest(
        deal_type=deal_type_map.get(request.deal_type or "PMP", SSPDealType.PMP),
        name=request.name,
        advertiser=request.advertiser,
        cpm=request.cpm,
        currency=_outgoing_deal_currency(stored_deal, request.cpm),
        buyer_seat_ids=request.buyer_seat_ids or stored_deal_allow_lists(stored_deal)[0],
        account_id=getattr(request, "account_id", None) or (stored_deal or {}).get("account_id"),
        start_date=request.start_date or (stored_deal or {}).get("flight_start"),
        end_date=request.end_date or (stored_deal or {}).get("flight_end"),
        targeting=request.targeting,
        external_deal_id=request.deal_id,
    )

    try:
        async with client:
            if not is_deal_sync:
                pending = await _resolve_dsp_id_or_pending_approval(
                    client, create_request, request.deal_id
                )
                if pending is not None:
                    return pending

            result = await client.create_deal(create_request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"error": "invalid_request", "message": str(e)})
    except SSPDealOutcomeUnknownError as e:
        raise HTTPException(status_code=502, detail={"error": "outcome_unknown", "message": str(e)})

    if is_deal_sync:
        return {
            "deal_id": result.deal_id,
            "external_deal_id": result.external_deal_id,
            "channel": client.channel,
            "provider": client.provider.value,
            "provider_name": client.provider_name,
            "status": result.status.value,
            "deal": result.model_dump(exclude={"raw", "ssp_type", "ssp_name"}),
        }

    return {
        "deal_id": result.deal_id,
        "external_deal_id": result.external_deal_id,
        "channel": "ssp",
        "ssp": result.ssp_name,
        "ssp_type": result.ssp_type.value,
        "status": result.status.value,
        "deal": result.model_dump(exclude={"raw"}),
    }


async def troubleshoot_deal_via_ssp(deal_id: str, ssp_name: str) -> dict[str, Any]:
    """Troubleshoot a deal via SSP or deal-sync provider diagnostics."""
    from ..clients.deal_sync_factory import build_deal_sync_registry
    from ..clients.ssp_factory import build_ssp_registry

    ssp_registry = build_ssp_registry()
    sync_registry = build_deal_sync_registry()

    # Try SSP first, then deal-sync
    client: Any = None
    try:
        client = ssp_registry.get_client(ssp_name)
    except KeyError:
        try:
            client = sync_registry.get_client(ssp_name)
        except KeyError:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "unknown_ssp",
                    "message": f"SSP '{ssp_name}' not configured.",
                    "available_ssps": ssp_registry.list_ssps(),
                    "available_deal_sync_providers": sync_registry.list_providers(),
                },
            )

    async with client:
        result = await client.troubleshoot_deal(deal_id)

    from ..clients.deal_sync_base import DealSyncClient

    # SSP clients: preserve ssp_type (existing field); deal-sync clients: exclude it
    # (SSPDeal.ssp_type defaults to "custom" for deal-sync — not meaningful to callers)
    exclude: set[str] = {"raw", "ssp_type"} if isinstance(client, DealSyncClient) else {"raw"}
    return result.model_dump(exclude=exclude)


# =============================================================================
# Curator support
# =============================================================================


def list_curators() -> dict[str, Any]:
    """List all registered curators."""
    from .curator_registry import build_curator_registry

    registry = build_curator_registry()
    curators = registry.list_active()

    return {
        "curators": [
            {
                "curator_id": c.curator_id,
                "name": c.name,
                "domain": c.domain,
                "type": c.curator_type.value,
                "description": c.description,
                "fee": c.fee.model_dump(),
                "supported_deal_types": c.supported_deal_types,
                "is_active": c.is_active,
            }
            for c in curators
        ],
        "count": len(curators),
    }


def get_curator(curator_id: str) -> dict[str, Any]:
    """Get details for a specific curator."""
    from .curator_registry import build_curator_registry

    registry = build_curator_registry()
    try:
        curator = registry.get(curator_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "curator_not_found",
                "message": f"Curator '{curator_id}' not registered.",
            },
        )

    return {
        "curator_id": curator.curator_id,
        "name": curator.name,
        "domain": curator.domain,
        "type": curator.curator_type.value,
        "description": curator.description,
        "fee": curator.fee.model_dump(),
        "audience_segments": curator.audience_segments,
        "content_categories": curator.content_categories,
        "supported_deal_types": curator.supported_deal_types,
        "is_active": curator.is_active,
        "tags": curator.tags,
    }


async def register_curator(request: Any) -> dict[str, Any]:
    """Register a new curator."""
    from ..models.curator import Curator, CuratorFee, CuratorFeeType, CuratorType
    from ..storage.factory import get_storage

    curator = Curator(
        curator_id=request.curator_id,
        name=request.name,
        domain=request.domain,
        curator_type=CuratorType(request.curator_type),
        description=request.description,
        fee=CuratorFee(
            fee_type=CuratorFeeType(request.fee_type),
            fee_value=request.fee_value,
        ),
        contact_email=request.contact_email,
        api_key=request.api_key,
        audience_segments=request.audience_segments,
        content_categories=request.content_categories,
        supported_deal_types=request.supported_deal_types,
    )

    # Persist to storage
    storage = await get_storage()
    await storage.set(f"curator:{curator.curator_id}", curator.model_dump())

    return {
        "curator_id": curator.curator_id,
        "name": curator.name,
        "status": "registered",
    }


async def create_curated_deal(request: Any, catalog: dict[str, Any]) -> dict[str, Any]:
    """Create a deal with curator overlay.

    The curator's fee is added on top of the publisher's base price and
    the curator appears as a node in the deal's schain. Product base price
    resolution reads the single cached catalog source (EP-3.3) instead of
    running ProductSetupFlow per request.
    """
    from ..storage.factory import get_storage
    from .curator_registry import build_curator_registry

    # Get curator
    registry = build_curator_registry()
    try:
        curator = registry.get(request.curator_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "curator_not_found",
                "message": f"Curator '{request.curator_id}' not registered.",
            },
        )

    if not curator.is_active:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "curator_inactive",
                "message": f"Curator '{curator.name}' is not active.",
            },
        )

    # Get base price from product catalog. A known-but-unpriced product
    # (no base/floor CPM) is a 422 — never a fabricated price. A product_id
    # that doesn't exist in the catalog at all is a 404, for the same
    # reason — falling through to the no-product default here would price
    # a typo'd/stale product_id at the generic $12 CPM instead of erroring.
    base_cpm = 12.0  # Default when no product_id is supplied at all
    if request.product_id:
        product = catalog["products"].get(request.product_id)
        if not product:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "product_not_found",
                    "message": f"Product '{request.product_id}' not found in catalog.",
                },
            )

        from . import catalog_service

        base_cpm = catalog_service.priceable_cpm(product)

    # Calculate curated pricing
    curated_deal = registry.create_curated_deal(
        curator_id=request.curator_id,
        deal_id="pending",
        base_cpm=base_cpm,
        audience_segments=request.audience_segments,
        content_categories=request.content_categories,
        impressions=request.impressions or 0,
    )

    # Check buyer's max CPM against curated price
    if request.max_cpm is not None and request.max_cpm < curated_deal.total_cpm:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "below_curated_floor",
                "message": f"Buyer max CPM {format_price(request.max_cpm, seller_currency())} is below curated price {format_price(curated_deal.total_cpm, seller_currency())} (base {format_price(base_cpm, seller_currency())} + curator fee {format_price(curated_deal.curator_fee_cpm, seller_currency())}).",
                "base_cpm": base_cpm,
                "curator_fee_cpm": curated_deal.curator_fee_cpm,
                "total_cpm": curated_deal.total_cpm,
                "curator": curator.name,
            },
        )

    # Generate deal
    now = datetime.utcnow()
    deal_id = f"CUR-{uuid.uuid4().hex[:12].upper()}"
    flight_start, flight_end = require_flight_dates(request.flight_start, request.flight_end)

    from ..models.supply_chain import SchainNode

    schain = _build_seller_schain(
        [
            SchainNode(
                asi=curator.domain,
                sid=curator.curator_id,
                hp=1,
                name=curator.name,
                domain=curator.domain,
            )
        ]
    )

    deal_data = {
        "deal_id": deal_id,
        "deal_type": request.deal_type,
        "status": "confirmed",
        "product_id": request.product_id,
        "base_cpm": base_cpm,
        "curator_fee_cpm": curated_deal.curator_fee_cpm,
        "total_cpm": curated_deal.total_cpm,
        "currency": seller_currency(),
        "impressions": request.impressions,
        "flight_start": flight_start,
        "flight_end": flight_end,
        "buyer_seat_ids": request.buyer_seat_ids,
        "curator": {
            "curator_id": curator.curator_id,
            "name": curator.name,
            "domain": curator.domain,
            "type": curator.curator_type.value,
            "fee": curator.fee.model_dump(),
        },
        "curator_targeting": {
            "audience_segments": request.audience_segments,
            "content_categories": request.content_categories,
        },
        "schain": schain,
        "created_at": now.isoformat() + "Z",
    }

    storage = await get_storage()
    await order_service.open_order_for_deal(
        storage, deal_data, reason=f"Curated deal by {curator.curator_id}"
    )
    await storage.set_deal(deal_id, deal_data)
    await _emit_deal_created(deal_data, source="curated")

    return {
        "deal_id": deal_id,
        "order_id": deal_data["order_id"],
        "status": "confirmed",
        "deal_type": request.deal_type,
        "pricing": {
            "base_cpm": base_cpm,
            "curator_fee_cpm": curated_deal.curator_fee_cpm,
            "total_cpm": curated_deal.total_cpm,
            "currency": deal_data["currency"],
        },
        "curator": {
            "curator_id": curator.curator_id,
            "name": curator.name,
            "type": curator.curator_type.value,
        },
        "schain": schain,
        "flight_start": flight_start,
        "flight_end": flight_end,
        "created_at": deal_data["created_at"],
    }


# =============================================================================
# Deal migration & deprecation (Deal Library Phase 4)
# =============================================================================


async def migrate_deal(
    deal_id: str,
    request: Any,
    catalog: dict[str, Any],
    buyer_context: Any = None,
) -> dict[str, Any]:
    """Migrate (replace) an existing deal with a new one, keeping lineage.

    The replacement keeps the agreed price when its product, deal type and
    impression goal are unchanged and that price still clears the product
    floor (the global floor when the deal has no catalog product).
    Otherwise it is priced by the pricing engine for the new terms at the
    buyer's verified tier (PUBLIC when ``buyer_context`` is None), as a
    template booking is; a curated deal is re-priced as it was created,
    the product's base price plus the curator's fee, and stays curated.
    ``max_cpm`` is only the buyer's cap: a price above it is a 422
    ``below_floor_price`` and nothing is stored.
    """
    from ..models.buyer_identity import BuyerContext, BuyerIdentity
    from ..models.pricing_tiers import TieredPricingConfig
    from ..storage.factory import get_storage
    from .deals_api import stored_deal_allow_lists

    storage = await get_storage()

    # Load old deal
    old_deal = await storage.get_deal(deal_id)
    if not old_deal:
        raise HTTPException(
            status_code=404,
            detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
        )

    # A deal that's already been migrated (or deprecated some other way)
    # can't be migrated again — the code below would happily overwrite
    # replacement_deal_id with a brand new deal, and the deal it had
    # previously pointed to would still be sitting there fully active but
    # unreachable from lineage. Same guard deprecate_deal already has for
    # the same reason, one function down.
    if old_deal.get("status") == "deprecated":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "already_deprecated",
                "message": f"Deal '{deal_id}' is already deprecated and cannot be migrated again.",
                "deprecated_at": old_deal.get("deprecated_at"),
                "replacement_deal_id": old_deal.get("replacement_deal_id"),
            },
        )

    old_terms = old_deal.get("terms") if isinstance(old_deal.get("terms"), dict) else {}
    flight_start, flight_end = require_flight_dates(
        request.flight_start or old_deal.get("flight_start") or old_terms.get("flight_start"),
        request.flight_end or old_deal.get("flight_end") or old_terms.get("flight_end"),
        allow_past_start=not request.flight_start,
    )

    # Build new deal from old deal + overrides
    now = datetime.utcnow()
    new_deal_id = f"DEMO-{uuid.uuid4().hex[:12].upper()}"
    old_seats, old_domains = stored_deal_allow_lists(old_deal)

    old_product = old_deal.get("product") if isinstance(old_deal.get("product"), dict) else {}

    old_product_id = old_deal.get("product_id") or old_product.get("product_id")
    old_impressions = old_deal.get("impressions") or old_terms.get("impressions")
    old_type = str(old_deal.get("deal_type") or "PD")
    product_id: str = request.product_id or old_product_id or ""
    impressions = request.impressions or old_impressions
    deal_type = _normalize_deal_type_code(str(request.deal_type or old_type))
    if request.deal_type and deal_type is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_deal_type",
                "message": f"Deal type must be one of: PG, PD, PA. Got: {request.deal_type}",
            },
        )

    product = catalog["products"].get(product_id) if product_id else None
    product_not_found = HTTPException(
        status_code=404,
        detail={
            "error": "product_not_found",
            "message": f"Product '{product_id}' not found in catalog.",
        },
    )
    if request.product_id and product is None:
        raise product_not_found
    if deal_type == "PG" and not impressions:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "pg_requires_impressions",
                "message": "Programmatic Guaranteed deals require an impressions count.",
            },
        )

    old_cpm = _stored_deal_cpm(old_deal)
    floor = max(
        float(product.floor_cpm or 0) if product else 0.0,
        TieredPricingConfig(seller_organization_id="default").global_floor_cpm,
    )
    same_terms = (
        product_id == (old_product_id or "")
        and impressions == old_impressions
        and (request.deal_type is None or deal_type == _normalize_deal_type_code(old_type))
    )
    curator = old_deal.get("curator") if isinstance(old_deal.get("curator"), dict) else None
    curated_fields: dict[str, Any] = {}
    if same_terms and old_cpm is not None and old_cpm >= floor:
        price, basis = float(old_cpm), "carried_over"
        if curator:
            curated_fields = {
                "base_cpm": old_deal.get("base_cpm"),
                "curator_fee_cpm": old_deal.get("curator_fee_cpm"),
                "total_cpm": price,
                "curator": curator,
            }
    elif curator:
        if product_id and product is None:
            raise product_not_found
        curated_fields = _curated_migration_price(
            curator, product, old_deal.get("base_cpm"), impressions
        )
        price, basis = curated_fields["total_cpm"], "repriced"
    else:
        if product is None:
            raise product_not_found
        if deal_type is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_deal_type",
                    "message": f"Deal type must be one of: PG, PD, PA. Got: {old_type}",
                },
            )
        context = buyer_context or BuyerContext(identity=BuyerIdentity(), is_authenticated=False)
        price = await _seller_cpm(product, product_id, deal_type, impressions, context)
        basis = "repriced"
    if curator:
        curated_fields["curator_targeting"] = old_deal.get("curator_targeting")
    _check_buyer_max_cpm(request.max_cpm, price, product_id, deal_type or old_type)

    new_deal = {
        "deal_id": new_deal_id,
        "deal_type": deal_type or old_type,
        "status": "confirmed",
        "product_id": product_id,
        "actual_price_cpm": price,
        "migration_pricing": {"basis": basis, "previous_cpm": old_cpm},
        **curated_fields,
        "currency": _stored_deal_currency(old_deal)
        if basis == "carried_over"
        else seller_currency(),
        "impressions": impressions,
        "flight_start": flight_start,
        "flight_end": flight_end,
        "buyer_seat_ids": request.buyer_seat_ids or old_seats,
        "advertiser_domains": old_domains,
        "buyer_id": old_deal.get("buyer_id"),
        # Lineage
        "parent_deal_id": deal_id,
        "migration_reason": request.reason,
        # Carry forward schain and activation instructions
        "schain": published_schain(old_deal.get("schain")),
        "activation_instructions": old_deal.get("activation_instructions"),
        "created_at": now.isoformat() + "Z",
    }

    code = _normalize_deal_type_code(str(new_deal["deal_type"]))
    if code is not None and new_deal["actual_price_cpm"] is not None:
        new_deal.update(
            _template_deal_openrtb(new_deal_id, code, new_deal["actual_price_cpm"], new_deal)
        )

    await order_service.open_order_for_deal(
        storage, new_deal, reason=f"Replacement for deal {deal_id}"
    )
    await storage.set_deal(new_deal_id, new_deal)

    # Deprecate old deal
    old_deal["status"] = "deprecated"
    old_deal["deprecated_at"] = now.isoformat() + "Z"
    old_deal["deprecated_reason"] = request.reason or "Replaced by migration"
    old_deal["replacement_deal_id"] = new_deal_id
    await storage.set_deal(deal_id, old_deal)
    await order_service.close_order_for_deal(
        storage, deal_id, reason=f"Deal replaced by {new_deal_id}"
    )
    await _emit_deal_created(new_deal, source="migration")

    return {
        "new_deal_id": new_deal_id,
        "old_deal_id": deal_id,
        "status": "migrated",
        "lineage": {
            "parent_deal_id": deal_id,
            "replacement_deal_id": new_deal_id,
            "reason": request.reason,
        },
        "new_deal": new_deal,
    }


async def deprecate_deal(deal_id: str, request: Any) -> dict[str, Any]:
    """Deprecate a deal with reason and optional replacement lineage link."""
    from ..storage.factory import get_storage

    storage = await get_storage()

    deal = await storage.get_deal(deal_id)
    if not deal:
        raise HTTPException(
            status_code=404,
            detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
        )

    if deal.get("status") == "deprecated":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "already_deprecated",
                "message": f"Deal '{deal_id}' is already deprecated.",
                "deprecated_at": deal.get("deprecated_at"),
                "reason": deal.get("deprecated_reason"),
            },
        )

    now = datetime.utcnow().isoformat() + "Z"

    deal["status"] = "deprecated"
    deal["deprecated_at"] = now
    deal["deprecated_reason"] = request.reason
    if request.replacement_deal_id:
        deal["replacement_deal_id"] = request.replacement_deal_id

    await storage.set_deal(deal_id, deal)
    await order_service.close_order_for_deal(
        storage, deal_id, reason=f"Deal deprecated: {request.reason}"
    )

    return {
        "deal_id": deal_id,
        "status": "deprecated",
        "deprecated_at": now,
        "reason": request.reason,
        "replacement_deal_id": request.replacement_deal_id,
    }


async def get_deal_lineage(deal_id: str) -> dict[str, Any]:
    """Get the lineage chain for a deal (parents + replacements)."""
    from ..storage.factory import get_storage

    storage = await get_storage()

    # Walk backwards (parents)
    parents = []
    visited = set()
    walk_id = deal_id
    while walk_id and walk_id not in visited:
        visited.add(walk_id)
        deal = await storage.get_deal(walk_id)
        if not deal:
            break
        parent_id = deal.get("parent_deal_id")
        if parent_id:
            parents.insert(
                0,
                {
                    "deal_id": parent_id,
                    "status": (await storage.get_deal(parent_id) or {}).get("status", "unknown"),
                },
            )
        walk_id = parent_id

    # Current deal
    current_deal = await storage.get_deal(deal_id)

    # Walk forwards (replacements)
    replacements = []
    visited = set()
    walk_id = (current_deal or {}).get("replacement_deal_id")
    while walk_id and walk_id not in visited:
        visited.add(walk_id)
        deal = await storage.get_deal(walk_id)
        if not deal:
            break
        replacements.append(
            {
                "deal_id": walk_id,
                "status": deal.get("status", "unknown"),
                "reason": deal.get("migration_reason"),
            }
        )
        walk_id = deal.get("replacement_deal_id")

    return {
        "deal_id": deal_id,
        "status": (current_deal or {}).get("status", "unknown"),
        "parents": parents,
        "replacements": replacements,
        "chain_length": len(parents) + 1 + len(replacements),
    }
