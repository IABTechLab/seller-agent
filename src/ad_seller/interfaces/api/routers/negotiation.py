# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Proposal submission and multi-round negotiation endpoints.

EP-12.2: the canonical negotiation surface
``POST /api/v1/negotiations/messages`` now accepts the shared
:class:`iab_agentic_primitives.protocol.NegotiationMessage` — the exact
message the buyer emits (a required ``action`` enum + ``buyer_price`` as
:class:`Money`). This is the SELLER side of the historical 422: the buyer
posted ``{"price": <float>}`` with no ``action`` while the seller's
``CounterOfferRequest`` required ``buyer_price`` and had no ``action`` at
all, so every round failed validation. Both sides now validate the same
model, so the 422 is gone by construction. The legacy
``POST /proposals/{proposal_id}/counter`` route is kept working (both URL
conventions), and the internal ``negotiation_service`` is untouched.
"""

from fastapi import APIRouter, Depends, HTTPException
from iab_agentic_primitives.protocol import NegotiationMessage, NegotiationRoundResponse
from iab_agentic_primitives.protocol.negotiation import PRICED_ACTIONS

from ....services import negotiation_service
from .. import contract_mappers as cm
from .. import deps
from ..schemas import (
    CounterOfferRequest,
    NegotiationStatusResponse,
    ProposalRequest,
    ProposalResponse,
)

router = APIRouter()


@router.post("/proposals", response_model=ProposalResponse, tags=["Proposals"])
async def submit_proposal(
    request: ProposalRequest,
    api_key_record=Depends(deps._get_optional_api_key_record),
):
    """Submit a proposal for review."""
    # Product data from the single cached catalog source (EP-3.3)
    catalog = await deps.get_product_catalog()

    # EP-5.2: verify the claimed tier against the agent registry and cap at
    # the verified ceiling (blocked agents 403; unverifiable claims floor).
    context = await deps._verified_buyer_context(
        endpoint="POST /proposals",
        buyer_tier="agency" if request.agency_id else "public",
        agency_id=request.agency_id,
        advertiser_id=request.advertiser_id,
        api_key_record=api_key_record,
        agent_url=request.agent_url,
    )

    result = await negotiation_service.submit_proposal(request, context, catalog)
    return ProposalResponse(**result)


@router.post("/proposals/{proposal_id}/counter", tags=["Negotiation"])
async def counter_proposal(
    proposal_id: str,
    request: CounterOfferRequest,
    api_key_record=Depends(deps._get_optional_api_key_record),
):
    """Submit a counter-offer in an ongoing negotiation.

    Loads or creates a NegotiationHistory, evaluates the buyer's offer,
    persists the updated history, and emits a NEGOTIATION_ROUND event.

    EP-5.2: this endpoint previously applied NO trust-tier ceiling — a
    buyer could self-assert ADVERTISER pricing by populating
    advertiser_id. The claimed tier is now verified against the agent
    registry (agent_url) or the API key; unverifiable claims floor.
    """
    buyer_context = await deps._verified_buyer_context(
        endpoint="POST /proposals/{proposal_id}/counter",
        buyer_tier=request.buyer_tier,
        agency_id=request.agency_id,
        advertiser_id=request.advertiser_id,
        api_key_record=api_key_record,
        agent_url=request.agent_url,
    )

    return await negotiation_service.counter_proposal(
        proposal_id=proposal_id,
        buyer_price=request.buyer_price,
        buyer_context=buyer_context,
    )


@router.get(
    "/proposals/{proposal_id}/negotiation",
    response_model=NegotiationStatusResponse,
    tags=["Negotiation"],
)
async def get_negotiation_status(
    proposal_id: str,
    api_key_record=Depends(deps._get_optional_api_key_record),
):
    """Get the negotiation status for a proposal.

    Information disclosure fix: this route previously had NO auth
    dependency and no ``response_model``, and answered with whatever the
    service produced — which included the seller's ``strategy``,
    ``base_price``, ``floor_price`` and ``limits.max_rounds``. Any caller
    who knew or guessed a proposal id learned the seller's floor and its
    remaining concession budget, the two things a negotiating seller must
    never reveal. The service no longer projects those fields and
    ``NegotiationStatusResponse`` pins the wire shape.

    Auth now matches the sibling negotiation routes (``POST
    /proposals/{proposal_id}/counter``, ``POST
    /api/v1/negotiations/messages``): the caller's API key is resolved and
    run through the EP-5.2 verified-buyer-context path. A GET carries no
    body identity to self-assert, so an anonymous caller cannot be verified
    as a party to the negotiation and is rejected with 401 rather than
    handed another buyer's negotiation state.
    """
    buyer_context = await deps._verified_buyer_context(
        endpoint="GET /proposals/{proposal_id}/negotiation",
        api_key_record=api_key_record,
    )
    if not buyer_context.is_authenticated:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await negotiation_service.verify_negotiation_owner(proposal_id, buyer_context)
    return await negotiation_service.get_negotiation_status(proposal_id)


@router.post("/api/v1/negotiations/messages", tags=["Negotiation"])
async def post_negotiation_message(
    message: NegotiationMessage,
    api_key_record=Depends(deps._get_optional_api_key_record),
) -> NegotiationRoundResponse:
    """Canonical negotiation surface — accepts the shared NegotiationMessage.

    The seller now validates the SAME message the buyer emits: a required
    ``action`` enum (accept/counter/reject/final_offer) plus ``buyer_price``
    as :class:`Money`. A well-formed counter no longer 422s (the historical
    bug). Priced actions (counter/final_offer) run the seller's untouched
    negotiation engine; accept/reject are recorded as terminal rounds off
    the existing history.

    **Idempotency (FD-12):** the request carries a required
    ``idempotency_key``. A replay with a key already used for an identical
    body returns the same round without consuming another one from the
    negotiation's ``max_rounds`` budget; the same key reused with a
    different body is an ``idempotency_conflict`` (HTTP 409). The key is
    scoped per buyer, same as ``/api/v1/quotes`` and ``/api/v1/deals``.
    """
    # EP-5.2: cap the claimed tier at a verified ceiling. The shared
    # NegotiationMessage carries no agent_url (lib gap — QuoteRequest has
    # one), so verification here keys off the API key; anonymous
    # self-asserted identity claims floor to PUBLIC.
    ident = message.buyer_identity
    buyer_context = await deps._verified_buyer_context(
        endpoint="POST /api/v1/negotiations/messages",
        buyer_tier=(
            "advertiser"
            if (ident and ident.advertiser_id)
            else "agency"
            if (ident and ident.agency_id)
            else "seat"
            if (ident and ident.seat_id)
            else "public"
        ),
        agency_id=ident.agency_id if ident else None,
        advertiser_id=ident.advertiser_id if ident else None,
        seat_id=ident.seat_id if ident else None,
        api_key_record=api_key_record,
    )

    # The seller keys negotiations by proposal_id; negotiation_id doubles as
    # that key for continuation, and quote-led opens key off the quote_id
    # (the service resolves the stored quote to its product). Which of those
    # is the key is resolved against the STORE rather than read off this
    # message: taking `proposal_id or negotiation_id or quote_id` made the key
    # depend on the ids a given message happened to carry, so a continuation
    # leading with a different id resolved to a different record and silently
    # restarted the negotiation.
    proposal_id = await negotiation_service.resolve_negotiation_key(
        proposal_id=message.proposal_id,
        negotiation_id=message.negotiation_id,
        quote_id=message.quote_id,
    )
    if proposal_id is None:  # unreachable: the shared model requires one key
        raise HTTPException(
            status_code=400,
            detail=cm.unsupported_capability_detail(
                [{"capability": "negotiation_context", "path": "proposal_id"}],
                message="Negotiation requires proposal_id, negotiation_id, or quote_id.",
            ),
        )

    owner = await negotiation_service.verify_negotiation_owner(proposal_id, buyer_context)

    buyer_price = cm.money_to_float(message.buyer_price)
    currency_detail = cm.foreign_currency_detail(message.buyer_price, "buyer_price")
    if currency_detail:
        raise HTTPException(status_code=400, detail=currency_detail)

    # Idempotency (FD-12): every negotiation message — priced or terminal —
    # requires idempotency_key on the wire. Scoped per buyer (mirrors
    # /api/v1/quotes and /api/v1/deals): a global namespace would let two
    # buyers collide on the same client-chosen key. Checked before either
    # branch below runs, since a replayed "counter" must return the
    # original round rather than append a second one to a budget-limited
    # negotiation (max_rounds), and a replayed "accept"/"reject" must not
    # re-apply a terminal move.
    from ....storage.factory import get_storage

    idem_storage_key = f"idempotency:negotiation:{owner}:{message.idempotency_key}"
    payload_hash = cm.request_payload_hash(
        message.model_dump(mode="json", exclude={"idempotency_key"})
    )
    storage = await get_storage()
    try:
        prior = await storage.get(idem_storage_key)
    except Exception:
        prior = None
    if isinstance(prior, dict) and prior.get("response"):
        if prior.get("payload_hash") != payload_hash:
            raise HTTPException(
                status_code=409,
                detail=cm.idempotency_conflict_detail(
                    f"idempotency_key '{message.idempotency_key}' was already used "
                    "for a different negotiation message."
                ),
            )
        return NegotiationRoundResponse(**prior["response"])

    if message.action in PRICED_ACTIONS:
        result = await negotiation_service.counter_proposal(
            proposal_id=proposal_id,
            buyer_price=buyer_price,
            buyer_context=buyer_context,
            quote_id=message.quote_id,
        )
        response = cm.negotiation_round_to_response(result)
    else:
        # accept / reject — terminal moves off the recorded history; the
        # price engine is not run (it stays untouched). The move is
        # PERSISTED onto the stored negotiation so downstream booking sees
        # the agreed state, and an accept indexes the negotiation by its
        # quote so booking that quote can find the agreed price.
        status_data = await negotiation_service.apply_terminal_action(
            proposal_id,
            message.action.value,
            buyer_price,
            quote_id=message.quote_id,
            buyer_context=buyer_context,
        )
        response = cm.terminal_round_response(status_data, message.action, buyer_price)

    try:
        await storage.set(
            idem_storage_key,
            {"response": response.model_dump(mode="json"), "payload_hash": payload_hash},
            ttl=86400,
        )
    except Exception:
        pass

    return response
