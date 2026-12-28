# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Human-in-the-loop approval service.

Extracted from ``interfaces/api/main.py`` (EP-3.1): approval listing,
decision submission, and flow resumption after a decision.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

logger = logging.getLogger(__name__)

# A claimed approval younger than this may still have its SSP create in flight.
RELEASE_MIN_AGE = timedelta(minutes=5)


async def list_pending_approvals() -> dict[str, Any]:
    """List all pending approval requests."""
    from ..events.approval import ApprovalGate
    from ..storage.factory import get_storage

    storage = await get_storage()
    gate = ApprovalGate(storage)
    pending = await gate.list_pending()
    return {"approvals": [r.model_dump(mode="json") for r in pending]}


async def get_approval(approval_id: str) -> dict[str, Any]:
    """Get a specific approval request and its response (if any)."""
    from ..events.approval import ApprovalGate
    from ..storage.factory import get_storage

    storage = await get_storage()
    gate = ApprovalGate(storage)
    request = await gate.get_request(approval_id)
    if not request:
        raise HTTPException(status_code=404, detail="Approval not found")
    response = await gate.get_response(approval_id)
    return {
        "request": request.model_dump(mode="json"),
        "response": response.model_dump(mode="json") if response else None,
    }


async def decide_approval(
    approval_id: str,
    decision: str,
    decided_by: str = "anonymous",
    reason: str = "",
    modifications: dict[str, Any] | None = None,
    decided_by_principal: str = "",
) -> dict[str, Any]:
    """Submit a human decision for a pending approval.

    ``decided_by`` is a free-text display label. ``decided_by_principal`` is
    the VERIFIED approver identity derived from the authenticated credential
    by the caller (the REST router); it is stamped into the audit record so
    the trail cannot be forged via the request body.
    """
    from ..events.approval import ApprovalGate
    from ..storage.factory import get_storage

    storage = await get_storage()
    gate = ApprovalGate(storage)

    # Reject a bad dsp_resolution decision while the approval is still pending, so it
    # can be corrected instead of surfacing as a 400 on resume.
    pending_request = await gate.get_request(approval_id)
    if (
        pending_request
        and pending_request.status.value == "pending"
        and decision == "approve"
        and pending_request.flow_type == "ssp_distribution"
        and pending_request.gate_name == "dsp_resolution"
    ):
        _build_dsp_resolution_create_request(pending_request, modifications or {})

    try:
        response = await gate.submit_decision(
            approval_id=approval_id,
            decision=decision,
            decided_by=decided_by,
            reason=reason,
            modifications=modifications if modifications is not None else {},
            decided_by_principal=decided_by_principal,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return response.model_dump(mode="json")


async def resume_flow(approval_id: str) -> dict[str, Any]:
    """Resume a flow after an approval decision has been submitted.

    Loads the flow state snapshot, applies the decision, and returns
    the final result without re-running expensive crew evaluations.
    """
    from ..events.approval import ApprovalGate
    from ..storage.factory import get_storage

    storage = await get_storage()
    gate = ApprovalGate(storage)

    request = await gate.get_request(approval_id)
    if not request:
        raise HTTPException(status_code=404, detail="Approval not found")

    if request.status.value == "pending":
        raise HTTPException(
            status_code=400,
            detail="Approval has not been decided yet. Call /decide first.",
        )

    response = await gate.get_response(approval_id)
    if not response:
        raise HTTPException(status_code=400, detail="No decision found")

    # Route based on flow_type and gate_name
    if request.flow_type == "proposal_handling" and request.gate_name == "proposal_decision":
        return await _resume_proposal_flow(request, response)

    if request.flow_type == "ssp_distribution" and request.gate_name == "dsp_resolution":
        return await _resume_ssp_distribution(request, response)

    raise HTTPException(
        status_code=400,
        detail=f"Unknown flow_type/gate_name: {request.flow_type}/{request.gate_name}",
    )


async def release_approval(approval_id: str) -> dict[str, Any]:
    """Release an approval whose resume claimed it and never finished.

    The approval moves to ``outcome_unknown``, not ``approved``: the next resume
    looks the deal up in the SSP and only allows a new create if it is absent.
    """
    from ..events.approval import ApprovalGate
    from ..events.models import ApprovalStatus
    from ..storage.factory import get_storage

    request = await ApprovalGate(await get_storage()).get_request(approval_id)
    if not request:
        raise HTTPException(status_code=404, detail="Approval not found")
    if request.status != ApprovalStatus.CONSUMED:
        raise HTTPException(
            status_code=409,
            detail=f"Only a consumed approval can be released, not '{request.status.value}'",
        )
    if request.ssp_deal_id:
        raise HTTPException(
            status_code=409,
            detail=f"Approval already created SSP deal {request.ssp_deal_id}",
        )
    if request.consumed_at and datetime.utcnow() - request.consumed_at < RELEASE_MIN_AGE:
        raise HTTPException(
            status_code=409,
            detail="The SSP create may still be running; try again in a few minutes",
        )
    released = await _transition_approval(request, ApprovalStatus.OUTCOME_UNKNOWN)
    return released.model_dump(mode="json")


async def _transition_approval(request, status, *, resume_token=None, **fields):
    """Update only the exact approval attempt this caller owns."""
    from ..events.models import ApprovalRequest
    from ..storage.factory import get_storage

    storage = await get_storage()
    key = f"approval:{request.approval_id}"
    current = await storage.get(key)
    if current is None or ApprovalRequest.model_validate(current) != request:
        raise HTTPException(status_code=409, detail="Approval changed or has already been resumed")
    updated = request.model_copy(
        update={"status": status, "resume_token": resume_token or request.resume_token, **fields}
    )
    if not await storage.compare_and_set(key, current, updated.model_dump(mode="json")):
        raise HTTPException(status_code=409, detail="Approval changed or has already been resumed")
    return updated


_DECISION_TIME_FIELDS = frozenset(
    {
        "name",
        "cpm",
        "account_id",
        "advertiser",
        "targeting",
        "start_date",
        "end_date",
        "impressions_goal",
    }
)


def _build_dsp_resolution_create_request(request, modifications: dict[str, Any]):
    """Validate a dsp_resolution decision's modifications and build the create request.

    Raises HTTPException(400) for a missing/unknown selected_dsp_id, unknown or
    disallowed keys, or values that fail SSPDealCreateRequest validation.
    """
    from ..clients.ssp_base import SSPDealCreateRequest

    selected_dsp_id = modifications.get("selected_dsp_id")
    if selected_dsp_id is None:
        raise HTTPException(
            status_code=400,
            detail='Approving a dsp_resolution gate requires modifications={"selected_dsp_id": <id>}',
        )

    unknown_keys = sorted(set(modifications) - _DECISION_TIME_FIELDS - {"selected_dsp_id"})
    if unknown_keys:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported modifications {unknown_keys}; allowed: "
                f"{sorted(_DECISION_TIME_FIELDS | {'selected_dsp_id'})}"
            ),
        )

    candidate_dsp_ids = {str(c.get("dsp_id")) for c in request.context.get("candidates", [])}
    if str(selected_dsp_id) not in candidate_dsp_ids:
        raise HTTPException(
            status_code=400,
            detail=(
                f"selected_dsp_id {selected_dsp_id} is not one of the candidate DSPs "
                f"for this approval: {sorted(candidate_dsp_ids)}"
            ),
        )

    supplied = {k: v for k, v in modifications.items() if k in _DECISION_TIME_FIELDS}
    try:
        return SSPDealCreateRequest.model_validate(
            {
                **request.flow_state_snapshot["create_request"],
                **supplied,
                "dsp_id": selected_dsp_id,
            }
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid modifications: {exc.errors(include_url=False)}"
        ) from exc


async def _resume_ssp_distribution(request, response):
    """Resume an SSP distribution after a dsp_resolution approval decision.

    Unlike _resume_proposal_flow, there's no CrewAI flow/state machine to
    re-hydrate here. distribute_deal_via_ssp is a plain service call, so the
    snapshot is just the SSP name and the SSPDealCreateRequest that was
    waiting on a dsp_id. On approval, the human's selected_dsp_id
    (response.modifications) is applied and create_deal() finally runs.
    """
    from ..clients.ssp_base import SSPDealOutcomeUnknownError
    from ..clients.ssp_factory import build_ssp_registry
    from ..events.models import ApprovalStatus

    if request.status == ApprovalStatus.CONSUMED:
        raise HTTPException(
            status_code=409,
            detail=f"Approval {request.approval_id} has already been resumed",
        )

    if response.decision != "approve":
        return {
            "deal_id": request.deal_id,
            "status": response.decision,
            "resumed_from_approval": request.approval_id,
        }

    create_request = _build_dsp_resolution_create_request(request, response.modifications)

    registry = build_ssp_registry()
    ssp = registry.get_client(request.flow_state_snapshot["ssp_name"])

    def _success(result) -> dict[str, Any]:
        return {
            "deal_id": result.deal_id,
            "external_deal_id": result.external_deal_id,
            "ssp": result.ssp_name,
            "ssp_type": result.ssp_type.value,
            "status": result.status.value,
            "deal": result.model_dump(exclude={"raw"}),
            "resumed_from_approval": request.approval_id,
        }

    if request.status not in {ApprovalStatus.APPROVED, ApprovalStatus.OUTCOME_UNKNOWN}:
        raise HTTPException(status_code=409, detail="Approval is not ready to resume")
    previous_status = request.status
    request = await _transition_approval(
        request,
        ApprovalStatus.CONSUMED,
        resume_token=str(uuid.uuid4()),
        consumed_at=datetime.utcnow(),
    )

    async def _record(result) -> dict[str, Any]:
        # The deal exists in the SSP by now, so a failed write must not hide it.
        try:
            await _transition_approval(
                request,
                ApprovalStatus.CONSUMED,
                ssp_deal_id=result.deal_id,
                external_deal_id=result.external_deal_id or "",
            )
        except Exception:
            logger.exception(
                "Approval %s created SSP deal %s but could not record it",
                request.approval_id,
                result.deal_id,
            )
        return _success(result)

    if previous_status == ApprovalStatus.OUTCOME_UNKNOWN:
        # A previous create may or may not have landed. Only look the deal up here; never
        # POST, so this cannot create a second deal.
        try:
            async with ssp:
                existing = await ssp.find_deal_by_external_id(
                    create_request.external_deal_id, create_request.account_id
                )
        except SSPDealOutcomeUnknownError as exc:
            await _transition_approval(request, ApprovalStatus.OUTCOME_UNKNOWN)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (Exception, asyncio.CancelledError):
            await _transition_approval(request, ApprovalStatus.OUTCOME_UNKNOWN)
            raise
        if existing is not None:
            return await _record(existing)
        await _transition_approval(request, ApprovalStatus.APPROVED)
        raise HTTPException(
            status_code=409,
            detail=(
                f"No deal with externalDealID {create_request.external_deal_id} exists in the "
                "SSP; the approval was restored to 'approved'. Resume again to create it."
            ),
        )

    # The atomic claim above excludes simultaneous creates and reconciliation.
    # A crash leaves consumed in place; it never automatically retries an uncertain POST.
    try:
        async with ssp:
            result = await ssp.create_deal(create_request)
    except SSPDealOutcomeUnknownError as exc:
        # The deal may exist in the SSP; resuming again re-checks it instead of re-creating.
        await _transition_approval(request, ApprovalStatus.OUTCOME_UNKNOWN)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except asyncio.CancelledError:
        await _transition_approval(request, ApprovalStatus.OUTCOME_UNKNOWN)
        raise
    except Exception:
        await _transition_approval(request, ApprovalStatus.APPROVED)
        raise

    return await _record(result)


async def _resume_proposal_flow(request, response):
    """Resume a proposal handling flow after approval decision."""
    from ..events.helpers import emit_event
    from ..events.models import EventType
    from ..flows.proposal_handling_flow import ProposalHandlingFlow, ProposalState
    from ..models.flow_state import ExecutionStatus

    snapshot = request.flow_state_snapshot

    # Re-hydrate state from snapshot. CrewAI 1.15 made ``Flow.state`` a
    # read-only property; assigning it raises AttributeError (HTTP 500).
    # ``_state`` is the PrivateAttr the property reads.
    flow = ProposalHandlingFlow()
    flow._state = ProposalState(**(snapshot or {}))

    # Apply the human decision
    if response.decision == "approve":
        flow.state.accepted_proposals.append(flow.state.proposal_id)
        flow.state.status = ExecutionStatus.ACCEPTED
    elif response.decision == "reject":
        flow.state.rejected_proposals.append(flow.state.proposal_id)
        flow.state.status = ExecutionStatus.REJECTED
    elif response.decision == "counter":
        if response.modifications:
            flow.state.counter_terms = response.modifications
        flow.state.status = ExecutionStatus.COUNTER_PENDING

    flow.state.completed_at = datetime.utcnow()

    # Emit event for the decision
    event_map = {
        "approve": EventType.PROPOSAL_ACCEPTED,
        "reject": EventType.PROPOSAL_REJECTED,
        "counter": EventType.PROPOSAL_COUNTERED,
    }
    await emit_event(
        event_type=event_map.get(response.decision, EventType.PROPOSAL_REJECTED),
        flow_id=flow.state.flow_id,
        flow_type="proposal_handling",
        proposal_id=flow.state.proposal_id,
        payload={
            "decision": response.decision,
            "decided_by": response.decided_by,
            "reason": response.reason,
        },
    )

    return {
        "proposal_id": flow.state.proposal_id,
        "status": flow.state.status.value,
        "recommendation": response.decision,
        "counter_terms": flow.state.counter_terms,
        "resumed_from_approval": request.approval_id,
    }
