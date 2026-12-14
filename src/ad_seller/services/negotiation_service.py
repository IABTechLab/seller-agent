# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Proposal & negotiation service.

Extracted from ``interfaces/api/main.py`` (EP-3.1): proposal submission
(evaluation + approval-gate routing + pricing verification) and the
multi-round counter-offer logic (counter/accept/decline via the
NegotiationEngine).
"""

import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)


def build_negotiation_engine():
    """Construct the seller's ``NegotiationEngine`` with its standard wiring.

    Single source of the engine assembly (default tiered-pricing config +
    pricing-rules engine + yield optimizer). Both the REST negotiation path
    (``counter_proposal``) and the chat adapter build the engine here so the
    negotiation behavior stays identical across surfaces (EP-3.2).
    """
    from ..engines.negotiation_engine import NegotiationEngine
    from ..engines.pricing_rules_engine import PricingRulesEngine
    from ..engines.yield_optimizer import YieldOptimizer
    from ..models.pricing_tiers import TieredPricingConfig

    config = TieredPricingConfig(seller_organization_id="default")
    pricing_engine = PricingRulesEngine(config)
    yield_opt = YieldOptimizer()
    return NegotiationEngine(pricing_engine, yield_opt)


async def _persist_negotiation(storage: Any, proposal_id: str, data: dict[str, Any]) -> None:
    """Store a negotiation, and index it by the quote it concerns.

    Single write path for every stored negotiation so the quote index cannot
    be forgotten at one of the three call sites. The index entry is written
    only once the negotiation has concluded ``accepted`` and carries a
    ``quote_id``: only an accepted negotiation changes a booking price, so
    presence in the index means exactly "this quote has an agreed price"
    (resolved at booking by ``deal_service.book_deal``).

    A pointer, not a duplicated record — the record is mutable because rounds
    are appended, so two copies of it would drift on the first append.
    """
    from ..storage.base import negotiation_by_quote_key

    await storage.set_negotiation(proposal_id, data)

    quote_id = data.get("quote_id")
    if data.get("status") == "accepted" and quote_id:
        await storage.set(negotiation_by_quote_key(quote_id), proposal_id)


async def resolve_negotiation_key(
    proposal_id: Optional[str] = None,
    negotiation_id: Optional[str] = None,
    quote_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve a negotiation message's ids to the key its history is stored under.

    The seller keys negotiations by ``proposal_id``, and a quote-led open keys
    off the ``quote_id``. Deriving that key as ``proposal_id or negotiation_id
    or quote_id`` made it depend on which ids a given MESSAGE happened to
    carry rather than on the negotiation: a round-one open keyed on one id
    followed by a continuation carrying a different id resolved to two
    different records, and the continuation silently restarted the
    negotiation from round one.

    So every supplied id is tried against the store first and an existing
    negotiation wins, whichever id the continuation leads with. A new
    negotiation is minted under the first supplied id — the previous
    or-chain order, unchanged — only when none of them resolves. Which id a
    negotiation is stored under is deliberately NOT changed here; re-keying
    storage on ``negotiation_id`` is the structural fix.

    Returns ``None`` only when no id was supplied at all.
    """
    from ..storage.factory import get_storage

    candidates = [candidate for candidate in (proposal_id, negotiation_id, quote_id) if candidate]
    if not candidates:
        return None

    storage = await get_storage()
    for candidate in candidates:
        if await storage.get_negotiation(candidate):
            return candidate

    return candidates[0]


def _quote_not_found_detail(quote_id: str) -> dict[str, str]:
    """The exact detail shape ``quote_service.get_quote`` emits for a missing
    quote — reused verbatim so an unowned quote is indistinguishable from a
    nonexistent one (no existence oracle; house pattern, PR #98)."""
    return {"error": "quote_not_found", "message": f"Quote '{quote_id}' not found."}


async def _verify_quote_binding(storage: Any, quote_id: str, buyer_context: Any) -> None:
    """Gate binding a ``quote_id`` onto a negotiation on quote ownership.

    A negotiation message may name the quote its agreed price will apply to;
    an accepted negotiation is then indexed by that quote and REWRITES the
    booked ``final_cpm`` when the quote is booked. Without this check, buyer A
    could accept its own negotiation while naming buyer B's quote id, and B's
    booking would silently carry A's price. The caller must own the quote it
    binds — the same ownership the booking route enforces before honouring a
    quote (``routers/deals.py``).

    Rules, mirroring the booking route's, fail-closed on identity:

    - The quote must resolve at all (the live quote record or its history
      entry). Binding an unresolvable id is refused loudly — it could never
      be booked, so the binding is either a buyer bug or an attack, and
      silently dropping it would hide both.
    - Ownership comes from the quote-history record's ``buyer_id`` (written
      at quote issue time from the verified pricing key). No record, or no
      recorded buyer: legacy data, nothing to enforce — allowed, as at
      booking. A ``"public"`` buyer asserted no identity at quote time, so
      there is no ownership to enforce.
    - The caller's pricing key counts only when it is key-derived
      (``authentication_method == "api_key"``). This route's auth is
      OPTIONAL, and an anonymous caller's identity fields are self-asserted
      wire data — EP-5.2 floors the TIER but the pricing key would still
      echo whatever ids the body claimed, so trusting it here would let an
      anonymous caller impersonate the victim's identity and pass the very
      check aimed at it. Every other caller is treated as public.
    - A mismatch reads as 404 ``quote_not_found``, byte-identical to the
      nonexistent case: a distinguishable "exists but not yours" would turn
      this route into an existence oracle over every tenant's quote ids.
    """
    from ..storage.quote_history import QuoteHistoryStore

    quote = await storage.get_quote(quote_id)
    try:
        history_record = await QuoteHistoryStore(storage).get_quote(quote_id)
    except Exception:
        history_record = None
    if not isinstance(history_record, dict):
        history_record = None

    if quote is None and history_record is None:
        raise HTTPException(status_code=404, detail=_quote_not_found_detail(quote_id))

    quoted_buyer_id = history_record.get("buyer_id") if history_record else None
    if not quoted_buyer_id or quoted_buyer_id == "public":
        return

    caller_key = (
        buyer_context.get_pricing_key()
        if buyer_context is not None
        and getattr(buyer_context, "authentication_method", None) == "api_key"
        else "public"
    )
    if quoted_buyer_id != caller_key:
        raise HTTPException(status_code=404, detail=_quote_not_found_detail(quote_id))


def _outright_accept_history(
    proposal_id: str,
    quote_id: str,
    product_id: str,
    buyer_context: Any,
    agreed_price: float,
    product: Any,
    evaluation: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """The negotiation record for a proposal the seller accepted outright.

    An outright accept is a one-round negotiation that concluded ``accepted``
    at the buyer's own opening price, so it is recorded as exactly that: the
    same ``NegotiationHistory`` shape the counter path persists (opened by
    the engine so tier, strategy and limits match a countered negotiation),
    with a single ``accept`` round whose ``seller_price`` is the agreed price.
    That is the field ``deal_service._resolve_accepted_negotiation`` /
    ``book_deal`` read, so booking the quote strikes the accepted price with
    no change on the booking side.

    ``base_price`` anchors at the evaluation's recommended price (rate card
    or catalog, issue #69) and ``floor_price`` at the product floor, as the
    flow's own counter path does; both fall back to the agreed price when
    the evaluation or product is unavailable. Neither drives a price here --
    the agreed price is the buyer's offer -- they only keep the record
    well-formed and internally consistent.
    """
    from ..models.negotiation import NegotiationAction, NegotiationRound

    recommended = evaluation.get("recommended_price") if evaluation else None
    base_price = recommended if recommended is not None else agreed_price
    floor_price = getattr(product, "floor_cpm", None)
    if floor_price is None:
        floor_price = agreed_price

    history = build_negotiation_engine().start_negotiation(
        proposal_id=proposal_id,
        product_id=product_id,
        buyer_context=buyer_context,
        base_price=base_price,
        floor_price=floor_price,
    )
    history.quote_id = quote_id
    text = f"Seller accepted the buyer's opening proposal at ${agreed_price:.2f} CPM."
    history.rounds.append(
        NegotiationRound(
            round_number=1,
            buyer_price=agreed_price,
            seller_price=agreed_price,
            action=NegotiationAction.ACCEPT,
            rationale=text,
            # Same text on both: an accept at the buyer's own price discloses
            # no seller guardrail.
            buyer_rationale=text,
        )
    )
    history.status = "accepted"
    history.completed_at = datetime.utcnow()
    return history.model_dump(mode="json")


async def submit_proposal(
    request: Any, buyer_context: Any, catalog: dict[str, Any]
) -> dict[str, Any]:
    """Evaluate a submitted proposal.

    Product data now comes from the single cached catalog source (EP-3.3)
    instead of running ProductSetupFlow per request. Returns the response
    payload dict (status may be ``pending_approval`` with an approval_id).

    The crew evaluation runs via ``handle_proposal_async`` so the blocking
    ``kickoff()`` never stalls the event loop, and a flow failure degrades
    to a structured reject/failed payload instead of a raw 500 (main
    PR #29 / buyer-booking-workflow hardening, ported to the service layer).

    When the request names the ``quote_id`` the proposal is an opening offer
    on, the quote is bound to whatever negotiation the proposal opens. The
    case that matters is the seller accepting the opening offer OUTRIGHT:
    that proposal never enters the negotiation-message loop, so until now
    only ``proposal:{id}`` (``status: accepted``) was stored -- no
    negotiation record, no ``negotiation_by_quote`` pointer -- and booking
    the quote struck the QUOTED price, not the accepted one (a $6.80 quote
    accepted at $6.00 booked at $6.80; buyer #174 review). An outright accept
    now persists a one-round accepted ``NegotiationHistory`` through the
    same ``_persist_negotiation`` write path the counter path uses, so
    ``deal_service.book_deal`` resolves it unchanged. Binding is gated on
    quote ownership (``_verify_quote_binding``) BEFORE the proposal is
    evaluated, so an unowned quote id is refused (404 ``quote_not_found``)
    with nothing stored, mirroring the message path.

    Precedence: the pointer follows the most recent acceptance that named
    the quote, same as the counter path. The outright-accept record lives
    under its own ``prop-`` id, so a later negotiation on the same quote
    (another proposal, or quote-led) never overwrites it, and a counter on
    the accepted proposal itself is refused by ``counter_proposal``
    (``Negotiation is accepted, cannot counter``).
    """
    from ..flows import ProposalHandlingFlow

    # Process proposal
    proposal_id = f"prop-{uuid.uuid4().hex[:8]}"
    quote_id = getattr(request, "quote_id", None)
    if quote_id:
        from ..storage.factory import get_storage

        await _verify_quote_binding(await get_storage(), quote_id, buyer_context)
    proposal_data = {
        "product_id": request.product_id,
        "deal_type": request.deal_type,
        "price": request.price,
        "impressions": request.impressions,
        "start_date": request.start_date,
        "end_date": request.end_date,
        "buyer_id": request.buyer_id,
    }

    try:
        flow = ProposalHandlingFlow()
        result = await flow.handle_proposal_async(
            proposal_id=proposal_id,
            proposal_data=proposal_data,
            buyer_context=buyer_context,
            products=catalog["products"],
        )
    except Exception as exc:  # noqa: BLE001 — degrade to a structured failure
        logger.exception("ProposalHandlingFlow failed for %s: %s", proposal_id, exc)
        return {
            "proposal_id": proposal_id,
            "recommendation": "reject",
            "status": "failed",
            "errors": [
                {
                    "stage": "flow",
                    "code": "internal",
                    "detail": f"Proposal evaluation error: {exc}",
                }
            ],
        }

    # Verify pricing against quote history (Layer 4 — CPM hallucination defense)
    from ..storage.factory import get_storage
    from ..storage.quote_history import QuoteHistoryStore

    storage = await get_storage()

    # Persist the proposal (and its product pricing) so the REST negotiation
    # surface is reachable cold — without this, POST /api/v1/negotiations/
    # messages 404'd ("Proposal not found") on every fresh negotiation
    # .
    await storage.set_proposal(
        proposal_id,
        {
            **proposal_data,
            "proposal_id": proposal_id,
            "recommendation": result.get("recommendation"),
            "status": result.get("status"),
        },
    )
    product = catalog["products"].get(request.product_id)
    if product is not None:
        from .catalog_service import serialize_product

        await storage.set_product(request.product_id, serialize_product(product))

    # If the flow opened a NegotiationHistory for its counter, persist it so
    # the buyer's next round continues the SAME negotiation (same id, same
    # round numbering) instead of silently starting over. A quote named on
    # the proposal is bound onto it (ownership verified above), so the
    # eventual accept indexes by quote even if no later message repeats it.
    flow_history = result.pop("_negotiation_history", None)
    if flow_history:
        if quote_id and not flow_history.get("quote_id"):
            flow_history["quote_id"] = quote_id
        await _persist_negotiation(storage, proposal_id, flow_history)
    elif (
        quote_id
        and result.get("recommendation") == "accept"
        and result.get("status") == "accepted"
        and not result.get("pending_approval")
    ):
        # Outright accept of the opening offer: the only accepted outcome
        # that never passes through the negotiation-message loop, so index
        # it here or booking the quote strikes the quoted price. Strict on
        # shape (accept AND accepted AND final): anything else writes
        # nothing, which fails safe -- the quote books unchanged, exactly as
        # before. An approval-gated accept is decided later by
        # approval_service._resume_proposal_flow and is not indexed here.
        await _persist_negotiation(
            storage,
            proposal_id,
            _outright_accept_history(
                proposal_id=proposal_id,
                quote_id=quote_id,
                product_id=request.product_id,
                buyer_context=buyer_context,
                agreed_price=request.price,
                product=product,
                evaluation=result.get("evaluation"),
            ),
        )
    quote_history = QuoteHistoryStore(storage)
    verification = await quote_history.verify_pricing(
        buyer_id=buyer_context.get_pricing_key(),
        product_id=request.product_id,
        proposed_cpm=request.price,
    )
    pricing_verified = verification.pricing_verified
    pricing_verification_reason = verification.reason

    # If pending approval, create the approval request
    if result.get("pending_approval"):
        from ..events.approval import ApprovalGate

        gate = ApprovalGate(storage)
        approval_req = await gate.request_approval(
            flow_id=result["flow_id"],
            flow_type="proposal_handling",
            gate_name="proposal_decision",
            context={
                "proposal_id": proposal_id,
                "recommendation": result["recommendation"],
                "evaluation": result.get("evaluation"),
                "counter_terms": result.get("counter_terms"),
                "pricing_verified": pricing_verified,
                "pricing_verification_reason": pricing_verification_reason,
            },
            flow_state_snapshot=result.get("_flow_state_snapshot", {}),
            proposal_id=proposal_id,
        )
        return {
            "proposal_id": proposal_id,
            "recommendation": result["recommendation"],
            "status": "pending_approval",
            "counter_terms": result.get("counter_terms"),
            "approval_id": approval_req.approval_id,
            "pricing_verified": pricing_verified,
            "pricing_verification_reason": pricing_verification_reason,
            "errors": result.get("errors", []),
        }

    # Wire commitment (issue #34): status=failed must never ship an empty
    # errors[] — an unattributed failure is backfilled with a structured
    # internal cause rather than answered detail-lessly.
    status = result.get("status", "failed")
    errors = result.get("errors") or []
    if status == "failed" and not errors:
        errors = [
            {
                "stage": "flow",
                "code": "internal",
                "detail": "Proposal failed without a recorded cause.",
            }
        ]

    return {
        "proposal_id": proposal_id,
        "recommendation": result.get("recommendation") or "reject",
        "status": status,
        "counter_terms": result.get("counter_terms"),
        "approval_id": None,
        "pricing_verified": pricing_verified,
        "pricing_verification_reason": pricing_verification_reason,
        "errors": errors,
    }


async def counter_proposal(
    proposal_id: str,
    buyer_price: float,
    buyer_context: Any,
    quote_id: Optional[str] = None,
) -> dict[str, Any]:
    """Submit a counter-offer in an ongoing negotiation.

    Loads or creates a NegotiationHistory, evaluates the buyer's offer,
    persists the updated history, and emits a NEGOTIATION_ROUND event.

    ``quote_id`` is the quote the buyer is negotiating, as supplied on the
    inbound message. It is recorded on the history so an accepted negotiation
    can be found again from the quote that gets booked. The first one seen
    wins: a later round naming a different quote must not silently move which
    quote the agreed price applies to.
    """
    from ..events.helpers import emit_event
    from ..events.models import EventType
    from ..models.negotiation import NegotiationHistory
    from ..storage.factory import get_storage

    storage = await get_storage()
    neg_engine = build_negotiation_engine()

    # Load existing negotiation or start new one
    existing = await storage.get_negotiation(proposal_id)
    if existing:
        history = NegotiationHistory(**existing)
        if history.status != "active":
            raise HTTPException(
                status_code=400,
                detail=f"Negotiation is {history.status}, cannot counter",
            )
    else:
        # Look up the negotiation subject: a stored proposal, or — quote-led
        # — a stored quote keyed by the same id.
        proposal_data = await storage.get_proposal(proposal_id)
        if proposal_data:
            product_id = proposal_data.get("product_id", "")
        else:
            quote_data = await storage.get_quote(proposal_id)
            if not quote_data:
                raise HTTPException(status_code=404, detail="Proposal not found")
            product_id = (quote_data.get("product") or {}).get("product_id", "")
            # Quote-led: the key IS the quote, so the quote id has arrived
            # even when the message did not spell it out in its own field.
            quote_id = quote_id or proposal_id

        product_data = await storage.get_product(product_id)
        if not product_data:
            # Cold fallback: products are catalog-sourced (EP-3.3) and were
            # historically never written to storage — read the live catalog
            # before giving up.
            from .catalog_service import get_static_product_catalog, serialize_product

            product = (await get_static_product_catalog())["products"].get(product_id)
            if product is None:
                raise HTTPException(status_code=404, detail="Product not found")
            product_data = serialize_product(product)

        # Anchor off the operator rate card's override when one is stored
        # and matches this product's inventory type (issue #69), else the
        # product's own base/floor CPM — unchanged from before.
        from .rate_card_service import resolve_negotiation_anchor

        anchor_base_price, anchor_floor_price = await resolve_negotiation_anchor(product_data)

        history = neg_engine.start_negotiation(
            proposal_id=proposal_id,
            product_id=product_id,
            buyer_context=buyer_context,
            base_price=anchor_base_price,
            floor_price=anchor_floor_price,
        )

        await emit_event(
            event_type=EventType.NEGOTIATION_STARTED,
            proposal_id=proposal_id,
            payload={
                "negotiation_id": history.negotiation_id,
                "strategy": history.strategy.value,
                "base_price": history.base_price,
            },
        )

    # Retain the quote this negotiation concerns. Backfills a negotiation
    # opened before the quote was named; first one seen wins. Binding is
    # gated on ownership: this id is what routes an agreed price onto a
    # booked deal, so a caller may only bind a quote issued to it — whether
    # the id arrived in the message's quote_id field or as a quote-led key.
    if quote_id and not history.quote_id:
        await _verify_quote_binding(storage, quote_id, buyer_context)
        history.quote_id = quote_id

    # Evaluate buyer's offer
    round_result = neg_engine.evaluate_buyer_offer(history, buyer_price, buyer_context)
    history = neg_engine.record_round(history, round_result)

    # Persist (and index by quote, if this round concluded accepted)
    await _persist_negotiation(storage, proposal_id, history.model_dump(mode="json"))

    # Emit round event
    await emit_event(
        event_type=EventType.NEGOTIATION_ROUND,
        proposal_id=proposal_id,
        payload={
            "negotiation_id": history.negotiation_id,
            "round_number": round_result.round_number,
            "action": round_result.action.value,
            "buyer_price": round_result.buyer_price,
            "seller_price": round_result.seller_price,
        },
    )

    # Emit concluded event if terminal
    if history.status in ("accepted", "rejected"):
        await emit_event(
            event_type=EventType.NEGOTIATION_CONCLUDED,
            proposal_id=proposal_id,
            payload={
                "negotiation_id": history.negotiation_id,
                "status": history.status,
                "total_rounds": len(history.rounds),
                "final_price": round_result.seller_price,
            },
        )

    return {
        "negotiation_id": history.negotiation_id,
        "round_number": round_result.round_number,
        "action": round_result.action.value,
        "buyer_price": round_result.buyer_price,
        "seller_price": round_result.seller_price,
        "concession_pct": round_result.concession_pct,
        "cumulative_concession_pct": round_result.cumulative_concession_pct,
        # This dict is returned to the buyer verbatim on the legacy counter
        # route and mapped into the shared NegotiationRoundResponse on the
        # canonical route, so it carries the buyer-facing rationale. The
        # internal rationale (floor, strategy, round budget) stays in the
        # stored history persisted above.
        "rationale": round_result.buyer_rationale,
        "status": history.status,
        "rounds_remaining": history.limits.max_rounds - round_result.round_number,
    }


async def apply_terminal_action(
    proposal_id: str,
    action: str,
    buyer_price: Optional[float] = None,
    quote_id: Optional[str] = None,
    buyer_context: Optional[Any] = None,
) -> dict[str, Any]:
    """Record a buyer's terminal accept/reject on the stored negotiation.

    Without this, a buyer 'accept' produced an accepted-looking response
    while the STORED history stayed active — so booking could never see
    the agreed state. The price engine is not run: accept
    strikes at the seller's last stated price; reject is a walk-away.

    ``quote_id`` backfills the quote this negotiation concerns when the
    accept is the first message to name it. On accept, this is the point the
    quote index is written, which is what lets booking find the agreed price.
    Binding a NEW quote id is gated on quote ownership against
    ``buyer_context`` (see ``_verify_quote_binding``); a ``None`` context is
    treated as an anonymous (public) caller, so it fails closed against
    buyer-specific quotes rather than skipping the check.

    No-ops (returning current status) when no stored negotiation exists or
    it is already terminal, preserving the read-only legacy behavior.
    """
    from ..models.negotiation import NegotiationAction, NegotiationHistory, NegotiationRound
    from ..storage.factory import get_storage

    storage = await get_storage()
    data = await storage.get_negotiation(proposal_id)
    if data:
        history = NegotiationHistory(**data)
        if history.status == "active" and action in ("accept", "reject"):
            if quote_id and not history.quote_id:
                await _verify_quote_binding(storage, quote_id, buyer_context)
                history.quote_id = quote_id
            last = history.rounds[-1] if history.rounds else None
            seller_price = last.seller_price if last else history.base_price
            history.rounds.append(
                NegotiationRound(
                    round_number=len(history.rounds) + 1,
                    buyer_price=buyer_price if buyer_price is not None else seller_price,
                    seller_price=seller_price,
                    action=NegotiationAction(action),
                    rationale=(
                        f"Buyer accepted at ${seller_price:.2f} CPM."
                        if action == "accept"
                        else "Buyer declined (walk-away)."
                    ),
                    # Same text on both: the buyer's own terminal move
                    # discloses no seller guardrail.
                    buyer_rationale=(
                        f"Buyer accepted at ${seller_price:.2f} CPM."
                        if action == "accept"
                        else "Buyer declined (walk-away)."
                    ),
                )
            )
            history.status = "accepted" if action == "accept" else "rejected"
            history.completed_at = datetime.utcnow()
            await _persist_negotiation(storage, proposal_id, history.model_dump(mode="json"))

    return await get_negotiation_status(proposal_id)


async def get_negotiation_status(proposal_id: str) -> dict[str, Any]:
    """Get the buyer-visible negotiation status for a proposal.

    This is a BUYER-FACING projection of the internal
    ``NegotiationHistory``, not a dump of it. The history's ``strategy``,
    ``base_price``, ``floor_price`` and ``limits`` (``max_rounds``) are the
    seller's internal negotiation guardrails and are deliberately omitted:
    a counterparty who knows the seller's floor and remaining concession
    budget concedes nothing above it. The shared ``Negotiation`` primitive
    excludes the same four fields for exactly this reason.

    Anything added here reaches the wire, so add buyer-visible facts only.
    """
    from ..models.negotiation import NegotiationHistory
    from ..storage.factory import get_storage

    storage = await get_storage()
    data = await storage.get_negotiation(proposal_id)
    if not data:
        raise HTTPException(status_code=404, detail="No negotiation found for this proposal")

    history = NegotiationHistory(**data)
    return {
        "negotiation_id": history.negotiation_id,
        "proposal_id": history.proposal_id,
        "quote_id": history.quote_id,
        "product_id": history.product_id,
        "buyer_tier": history.buyer_tier.value,
        "status": history.status,
        "total_rounds": len(history.rounds),
        "rounds": [r.model_dump(mode="json") for r in history.rounds],
        "started_at": history.started_at.isoformat(),
        "completed_at": history.completed_at.isoformat() if history.completed_at else None,
        "package_id": history.package_id,
    }
