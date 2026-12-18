# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Order lifecycle service.

Extracted from ``interfaces/api/main.py`` (EP-3.1): order creation and
state transitions (both routed through the formal
``models.order_state_machine.OrderStateMachine``), audit/reporting, and
change-request orchestration.

Behavior-preserving — error semantics are expressed as ``HTTPException``
exactly as the endpoints raised them, including the
409-with-``allowed_transitions`` contract on invalid transitions.
"""

import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)


# =============================================================================
# Orders
# =============================================================================


_ORDER_FIELDS = ("deal_id", "quote_id", "created_at", "metadata", "notes")


def _new_order_id() -> str:
    return f"ORD-{uuid.uuid4().hex[:12].upper()}"


def _first(*values: Any) -> Any:
    return next((v for v in values if v is not None), None)


def _part(deal: dict[str, Any], key: str) -> dict[str, Any]:
    value = deal.get(key)
    return value if isinstance(value, dict) else {}


def order_terms(deal: Optional[dict[str, Any]], order_id: str) -> Optional[dict[str, Any]]:
    """The order's commercial terms, read from its deal in whichever shape it's stored.

    One OpenDirect-style line per order: the deal's product at its CPM
    rate for its impression quantity and flight. ``budget`` and the
    line's ``cost`` are rate x quantity / 1000, or ``None`` when the deal
    has no impression goal.
    """
    from ..config import get_settings

    if not deal:
        return None
    nested_terms = _part(deal, "terms")
    pricing = _part(deal, "pricing")
    product = _part(deal, "product")

    rate = _first(
        deal.get("actual_price_cpm"),
        pricing.get("final_cpm"),
        deal.get("total_cpm"),
        pricing.get("total_cpm"),
    )
    quantity = _first(nested_terms.get("impressions"), deal.get("impressions"))
    start = _first(nested_terms.get("flight_start"), deal.get("flight_start"))
    end = _first(nested_terms.get("flight_end"), deal.get("flight_end"))
    currency = (
        _first(deal.get("currency"), pricing.get("currency"))
        or getattr(get_settings(), "default_currency", None)
        or "USD"
    )
    cost = round(float(rate) * int(quantity) / 1000, 2) if rate and quantity else None

    return {
        "deal_status": deal.get("status"),
        "currency": currency,
        "budget": cost,
        "start_date": start,
        "end_date": end,
        "lines": [
            {
                "line_id": f"{order_id}-L1",
                "product_id": _first(product.get("product_id"), deal.get("product_id")),
                "deal_type": deal.get("deal_type"),
                "pricing_model": "cpm",
                "rate": rate,
                "quantity": quantity,
                "cost": cost,
                "start_date": start,
                "end_date": end,
            }
        ],
    }


async def _with_terms(storage: Any, order: dict[str, Any], include: bool) -> dict[str, Any]:
    """``order`` plus its deal's ``terms``, only when the caller may see them."""
    if not include:
        return order
    deal_id = order.get("deal_id")
    deal = await storage.get_deal(deal_id) if deal_id else None
    return {**order, "terms": order_terms(deal, order.get("order_id", ""))}


async def find_order_for_deal(storage: Any, deal_id: str) -> Optional[dict[str, Any]]:
    """The order a deal is traded under: the one the deal links, else the oldest naming it."""
    deal = await storage.get_deal(deal_id)
    linked = deal.get("order_id") if isinstance(deal, dict) else None
    if linked:
        order = await storage.get_order(linked)
        if isinstance(order, dict):
            return order
    candidates = [
        o
        for o in await storage.list_orders({"deal_id": deal_id})
        if isinstance(o, dict) and o.get("deal_id") == deal_id
    ]
    return min(candidates, key=lambda o: o.get("created_at") or "") if candidates else None


async def open_order_for_deal(
    storage: Any,
    deal: dict[str, Any],
    *,
    actor: str = "system",
    reason: str = "",
) -> dict[str, Any]:
    """Persist the approved order for a deal being booked and link it on ``deal``.

    Booking is the buyer's acceptance and the seller's commitment, so the
    order is recorded as submitted and approved in one step. It stays
    ``approved`` until an ad server confirms the booking. The caller
    stores ``deal`` after this returns, so a failed order write leaves no
    deal behind.
    """
    from ..models.order_state_machine import OrderStateMachine, OrderStatus

    order_id = _new_order_id()
    machine = OrderStateMachine(order_id=order_id)
    machine.transition(OrderStatus.SUBMITTED, actor=actor, reason=reason or "Deal booked")
    machine.transition(OrderStatus.APPROVED, actor=actor, reason="Booked terms accepted")

    order: dict[str, Any] = machine.to_dict()
    order["deal_id"] = deal["deal_id"]
    order["quote_id"] = deal.get("quote_id")
    order["created_at"] = datetime.utcnow().isoformat() + "Z"
    order["metadata"] = {}
    await storage.set_order(order_id, order)
    deal["order_id"] = order_id
    return order


async def close_order_for_deal(
    storage: Any,
    deal_id: str,
    *,
    reason: str,
    actor: str = "system",
) -> Optional[dict[str, Any]]:
    """Cancel the order of a deal that has stopped trading.

    An already cancelled order is left as it is. One the state machine
    can't cancel (completed, or confirmed by an ad server) keeps its
    status and gets a note, so the deal's change is still visible on it.
    Returns the stored order, or ``None`` when the deal has none.
    """
    from ..models.order_state_machine import OrderStateMachine, OrderStatus

    order = await find_order_for_deal(storage, deal_id)
    if not order:
        return None
    machine = OrderStateMachine.from_dict(order)
    if machine.status == OrderStatus.CANCELLED:
        return order
    if machine.can_transition(OrderStatus.CANCELLED):
        machine.transition(OrderStatus.CANCELLED, actor=actor, reason=reason)
        updated = {**order, **machine.to_dict()}
    else:
        note = {
            "at": datetime.utcnow().isoformat() + "Z",
            "actor": actor,
            "message": f"Deal stopped trading while order was '{machine.status.value}': {reason}",
        }
        updated = {**order, "notes": [*(order.get("notes") or []), note]}
    await storage.set_order(updated["order_id"], updated)
    return updated


async def create_order(
    deal_id: Optional[str] = None,
    quote_id: Optional[str] = None,
    metadata: Optional[dict] = None,
    include_terms: bool = False,
) -> dict[str, Any]:
    """Create a new order and persist its state machine.

    ``deal_id`` and ``quote_id`` may be omitted (an order can be drafted
    before commercial terms exist). A provided id must already be in
    storage; unknown ids 404 with the same structured errors as GET deal
    and GET quote. A deal has one order: when it already has one, that
    order is returned unchanged. The deal's ``terms`` are added only when
    ``include_terms`` is set (the caller may see the deal's prices).
    """
    from ..models.order_state_machine import OrderStateMachine
    from ..storage.factory import get_storage

    storage = await get_storage()

    deal = None
    if deal_id:
        deal = await storage.get_deal(deal_id)
        if not deal:
            raise HTTPException(
                status_code=404,
                detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
            )
    if quote_id:
        quote = await storage.get_quote(quote_id)
        if not quote:
            raise HTTPException(
                status_code=404,
                detail={"error": "quote_not_found", "message": f"Quote '{quote_id}' not found."},
            )

    if deal_id:
        existing = await find_order_for_deal(storage, deal_id)
        if existing:
            return await _with_terms(storage, existing, include_terms)

    order_id = _new_order_id()
    machine = OrderStateMachine(order_id=order_id)

    order_data: dict[str, Any] = machine.to_dict()
    order_data["deal_id"] = deal_id or ""
    order_data["quote_id"] = quote_id
    order_data["created_at"] = datetime.utcnow().isoformat() + "Z"
    order_data["metadata"] = metadata or {}

    await storage.set_order(order_id, order_data)
    if deal is not None:
        deal["order_id"] = order_id
        await storage.set_deal(deal_id, deal)

    if not include_terms:
        return order_data
    return {**order_data, "terms": order_terms(deal, order_id)}


async def list_orders(
    status: Optional[str] = None,
    deal_id: Optional[str] = None,
    include_terms: bool = False,
) -> dict[str, Any]:
    """List orders, optionally filtered by status or deal, with terms when ``include_terms``."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    filters = {}
    if status:
        filters["status"] = status
    if deal_id:
        filters["deal_id"] = deal_id
    orders = await storage.list_orders(filters if filters else None)
    orders = [await _with_terms(storage, o, include_terms) for o in orders]
    return {"orders": orders, "count": len(orders)}


async def get_order(order_id: str, include_terms: bool = False) -> dict[str, Any]:
    """Get order current status and audit trail, and its deal's terms when ``include_terms``."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    order = await storage.get_order(order_id)

    if not order:
        raise HTTPException(
            status_code=404,
            detail={"error": "order_not_found", "message": f"Order '{order_id}' not found."},
        )

    return await _with_terms(storage, order, include_terms)


async def resolve_change_request_order(order_id: Optional[str], deal_id: Optional[str]) -> str:
    """The order a change request targets, from its ``order_id``, its ``deal_id``, or both.

    Raises:
        HTTPException: 404 when the deal has no order, 422 when the
            order and deal named don't belong together.
    """
    from ..storage.factory import get_storage

    if order_id and not deal_id:
        return order_id
    storage = await get_storage()
    if order_id:
        order = await storage.get_order(order_id)
        if order and order.get("deal_id") != deal_id:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "order_deal_mismatch",
                    "message": f"Order '{order_id}' is not the order of deal '{deal_id}'.",
                },
            )
        return order_id
    order = await find_order_for_deal(storage, deal_id or "")
    if not order:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "order_not_found",
                "message": f"Deal '{deal_id}' has no order.",
            },
        )
    return str(order["order_id"])


async def get_order_history(order_id: str) -> dict[str, Any]:
    """Get the full transition history for an order."""
    order = await get_order(order_id)

    audit_log = order.get("audit_log", {})
    transitions = audit_log.get("transitions", [])

    return {
        "order_id": order_id,
        "current_status": order.get("status"),
        "transitions": transitions,
        "transition_count": len(transitions),
    }


async def transition_order(
    order_id: str,
    to_status: str,
    actor: str = "system",
    reason: str = "",
    metadata: Optional[dict] = None,
) -> dict[str, Any]:
    """Transition an order to a new state via the formal state machine.

    Raises 400 for an unknown status, 404 for a missing order, and 409
    (with ``allowed_transitions``) when the state machine rejects the move.
    """
    from ..models.order_state_machine import (
        InvalidTransitionError,
        OrderStateMachine,
        OrderStatus,
    )
    from ..storage.factory import get_storage

    storage = await get_storage()
    order = await storage.get_order(order_id)

    if not order:
        raise HTTPException(
            status_code=404,
            detail={"error": "order_not_found", "message": f"Order '{order_id}' not found."},
        )

    # Validate target status
    try:
        to_status_enum = OrderStatus(to_status)
    except ValueError:
        valid = [s.value for s in OrderStatus]
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_status",
                "message": f"'{to_status}' is not a valid order status.",
                "valid_statuses": valid,
            },
        )

    # Restore state machine from stored data
    machine = OrderStateMachine.from_dict(order)

    try:
        record = machine.transition(
            to_status_enum,
            actor=actor,
            reason=reason,
            metadata=metadata,
        )
    except InvalidTransitionError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "invalid_transition",
                "message": str(e),
                "current_status": machine.status.value,
                "allowed_transitions": [s.value for s in machine.allowed_transitions()],
            },
        )

    # Persist updated state
    updated = machine.to_dict()
    # Preserve extra fields not managed by the state machine
    for key in _ORDER_FIELDS:
        if key in order:
            updated[key] = order[key]

    await storage.set_order(order_id, updated)

    return {
        "order_id": order_id,
        "status": machine.status.value,
        "transition": record.model_dump(mode="json"),
        "allowed_next": [s.value for s in machine.allowed_transitions()],
    }


async def get_orders_report(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> dict[str, Any]:
    """Summary report across all orders."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    all_orders = await storage.list_orders()

    # Filter by date range if specified
    if from_date or to_date:
        filtered_orders = []
        for o in all_orders:
            created = o.get("created_at", "")
            if from_date and created < from_date:
                continue
            if to_date and created > to_date + "T23:59:59":
                continue
            filtered_orders.append(o)
        all_orders = filtered_orders

    # Counts by status
    status_counts: dict[str, int] = {}
    for o in all_orders:
        s = o.get("status", "unknown")
        status_counts[s] = status_counts.get(s, 0) + 1

    # Transition frequency by actor type
    actor_counts: dict[str, int] = {}
    total_transitions = 0
    for o in all_orders:
        transitions = o.get("audit_log", {}).get("transitions", [])
        total_transitions += len(transitions)
        for t in transitions:
            actor_type = t.get("actor", "system").split(":")[0]
            actor_counts[actor_type] = actor_counts.get(actor_type, 0) + 1

    # Average transitions per order
    order_count = len(all_orders)
    avg_transitions = round(total_transitions / order_count, 1) if order_count else 0

    # Change request summary
    all_crs = await storage.list_change_requests()
    cr_status_counts: dict[str, int] = {}
    for cr in all_crs:
        s = cr.get("status", "unknown")
        cr_status_counts[s] = cr_status_counts.get(s, 0) + 1

    return {
        "total_orders": order_count,
        "status_counts": status_counts,
        "total_transitions": total_transitions,
        "avg_transitions_per_order": avg_transitions,
        "actor_type_counts": actor_counts,
        "change_requests": {
            "total": len(all_crs),
            "by_status": cr_status_counts,
        },
    }


async def get_order_audit(
    order_id: str,
    actor: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> dict[str, Any]:
    """Detailed audit log for an order with optional filters."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    order = await storage.get_order(order_id)

    if not order:
        raise HTTPException(
            status_code=404,
            detail={"error": "order_not_found", "message": f"Order '{order_id}' not found."},
        )

    transitions = order.get("audit_log", {}).get("transitions", [])

    # Also include change requests for this order
    change_requests = await storage.list_change_requests({"order_id": order_id})

    # Filter transitions
    filtered = []
    for t in transitions:
        if actor and not t.get("actor", "").startswith(actor):
            continue
        ts = t.get("timestamp", "")
        if from_date and ts < from_date:
            continue
        if to_date and ts > to_date + "T23:59:59":
            continue
        filtered.append(t)

    return {
        "order_id": order_id,
        "current_status": order.get("status"),
        "created_at": order.get("created_at"),
        "transitions": filtered,
        "transition_count": len(filtered),
        "change_requests": change_requests,
        "change_request_count": len(change_requests),
    }


# =============================================================================
# Change requests
# =============================================================================


async def create_change_request(request: Any, api_key_record: Any) -> dict[str, Any]:
    """Submit a change request for an existing order.

    Only the seller's operator or the buyer that booked the deal may file
    one, as for a cancellation. Validates the change against the current
    order state, classifies severity, and routes to approval if needed.
    """
    from ..models.change_request import (
        ChangeRequest,
        ChangeRequestStatus,
        ChangeSeverity,
        ChangeType,
        FieldDiff,
        classify_severity,
        validate_change_request,
    )
    from ..storage.factory import get_storage
    from .deal_lifecycle_service import _authorize, _require_key

    _require_key(api_key_record)
    storage = await get_storage()

    # Validate change_type
    try:
        change_type = ChangeType(request.change_type)
    except ValueError:
        valid = [t.value for t in ChangeType]
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_change_type",
                "message": f"'{request.change_type}' is not a valid change type.",
                "valid_types": valid,
            },
        )

    order_id = await resolve_change_request_order(
        request.order_id, getattr(request, "deal_id", None)
    )

    # Verify order exists
    order = await storage.get_order(order_id)
    if not order:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "order_not_found",
                "message": f"Order '{order_id}' not found.",
            },
        )

    deal_id = order.get("deal_id")
    if not deal_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "deal_id_required",
                "message": f"Order '{order_id}' has no deal_id and cannot be changed.",
            },
        )

    from . import deal_service
    from .change_request_terms import ensure_deal_open, ensure_not_below_floor, normalize_diffs

    # A non-empty deal_id on the order must still resolve.
    deal = await deal_service.get_deal(deal_id)
    _authorize(deal, api_key_record)

    ensure_deal_open(deal)

    # Build diffs, checked against the change type and the stored deal
    diffs = normalize_diffs(
        change_type,
        [
            FieldDiff(field=d.field, old_value=d.old_value, new_value=d.new_value)
            for d in request.diffs
        ],
        request.proposed_values,
        deal,
    )
    for diff in diffs:
        if diff.field == "final_cpm":
            await ensure_not_below_floor(deal, diff.new_value)

    # Classify severity
    severity = classify_severity(change_type, diffs)

    # Create the change request
    cr = ChangeRequest(
        order_id=order_id,
        deal_id=deal_id,
        change_type=change_type,
        severity=severity,
        requested_by=request.requested_by,
        reason=request.reason,
        diffs=diffs,
        proposed_values=request.proposed_values or {},
        rollback_snapshot=order.copy(),
    )

    # Validate against order state
    from .flight_dates import flight_change_errors

    terms = deal.get("terms") or {}
    errors = validate_change_request(cr, order) + flight_change_errors(
        diffs,
        deal.get("flight_start") or terms.get("flight_start"),
        deal.get("flight_end") or terms.get("flight_end"),
    )
    if errors:
        cr.status = ChangeRequestStatus.FAILED
        cr.validation_errors = errors
        cr_data = cr.model_dump(mode="json")
        await storage.set_change_request(cr.change_request_id, cr_data)
        raise HTTPException(
            status_code=422,
            detail={
                "error": "validation_failed",
                "change_request_id": cr.change_request_id,
                "validation_errors": errors,
            },
        )

    # Auto-approve minor changes, route material/critical to approval
    if severity == ChangeSeverity.MINOR:
        cr.status = ChangeRequestStatus.APPROVED
        cr.approved_by = "system:auto-approve"
        cr.approved_at = datetime.utcnow()
    else:
        cr.status = ChangeRequestStatus.PENDING_APPROVAL

    cr_data = cr.model_dump(mode="json")
    await storage.set_change_request(cr.change_request_id, cr_data)

    return cr_data


async def list_change_requests(
    order_id: Optional[str] = None,
    status: Optional[str] = None,
) -> dict[str, Any]:
    """List change requests, optionally filtered by order or status."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    filters = {}
    if order_id:
        filters["order_id"] = order_id
    if status:
        filters["status"] = status
    results = await storage.list_change_requests(filters if filters else None)
    return {"change_requests": results, "count": len(results)}


async def get_change_request(cr_id: str) -> dict[str, Any]:
    """Get a change request by ID."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    cr = await storage.get_change_request(cr_id)
    if not cr:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "change_request_not_found",
                "message": f"Change request '{cr_id}' not found.",
            },
        )
    return cr


async def review_change_request(
    cr_id: str,
    decision: str,
    decided_by: str = "system",
    reason: str = "",
) -> dict[str, Any]:
    """Approve or reject a pending change request."""
    from ..models.change_request import ChangeRequestStatus
    from ..storage.factory import get_storage

    storage = await get_storage()
    cr = await storage.get_change_request(cr_id)

    if not cr:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "change_request_not_found",
                "message": f"Change request '{cr_id}' not found.",
            },
        )

    if cr.get("status") != ChangeRequestStatus.PENDING_APPROVAL.value:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "not_pending_approval",
                "message": f"Change request is in '{cr.get('status')}' status, not 'pending_approval'.",
            },
        )

    if decision not in ("approve", "reject"):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_decision",
                "message": "Decision must be 'approve' or 'reject'.",
            },
        )

    now = datetime.utcnow().isoformat() + "Z"

    if decision == "approve":
        cr["status"] = ChangeRequestStatus.APPROVED.value
        cr["approved_by"] = decided_by
        cr["approved_at"] = now
    else:
        cr["status"] = ChangeRequestStatus.REJECTED.value
        cr["rejection_reason"] = reason
        cr["approved_by"] = decided_by
        cr["approved_at"] = now

    await storage.set_change_request(cr_id, cr)
    return cr


async def apply_change_request(cr_id: str, api_key_record: Any) -> dict[str, Any]:
    """Apply an approved change request to its deal and order.

    Commercial diffs (flight dates, impressions, price) are written to the
    deal, provided it still has the values the request was made against and
    a new price is not below the floor. A cancellation request cancels the
    deal through ``deal_lifecycle_service.cancel_deal``, on the request's
    ``effective_date`` or the day it is applied. Proposed values are kept on
    the order's metadata as before. The change request is marked applied
    last, and a retry after the deal was already written finishes the order
    and request without writing the deal again.
    """
    from ..models.change_request import ChangeRequestStatus, ChangeType
    from ..storage.factory import get_storage

    storage = await get_storage()
    cr = await storage.get_change_request(cr_id)

    if not cr:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "change_request_not_found",
                "message": f"Change request '{cr_id}' not found.",
            },
        )

    if cr.get("status") != ChangeRequestStatus.APPROVED.value:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "not_approved",
                "message": f"Change request is in '{cr.get('status')}' status, not 'approved'.",
            },
        )

    # Load the order
    order_id = cr.get("order_id")
    order = await storage.get_order(order_id)
    if not order:
        raise HTTPException(
            status_code=404,
            detail={"error": "order_not_found", "message": f"Order '{order_id}' not found."},
        )

    from . import deal_service
    from .change_request_terms import (
        apply_diffs,
        ensure_deal_open,
        ensure_not_below_floor,
        stale_fields,
    )

    deal_id: str = cr.get("deal_id") or order.get("deal_id") or ""
    if not deal_id:
        raise HTTPException(
            status_code=404,
            detail={"error": "deal_not_found", "message": f"Deal '{deal_id}' not found."},
        )
    deal = await deal_service.get_deal(deal_id)
    written = next(
        (
            entry
            for entry in deal.get("change_history", [])
            if entry.get("change_request_id") == cr_id
        ),
        None,
    )
    cancelling = cr.get("change_type") == ChangeType.CANCELLATION.value
    if written is None:
        if not (cancelling and deal.get("status") == "cancelled"):
            ensure_deal_open(deal)
        stale = stale_fields(deal, cr.get("diffs", []))
        if stale:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stale_change",
                    "message": f"The deal's {', '.join(stale)} changed after this request was made.",
                },
            )
        for diff in cr.get("diffs", []):
            if diff.get("field") == "final_cpm":
                await ensure_not_below_floor(deal, diff.get("new_value"))

    now = datetime.utcnow().isoformat() + "Z"
    if written is not None:
        applied = written.get("changes", [])
    elif cancelling:
        applied = await _cancel_for_change_request(storage, deal, cr, api_key_record, now)
        order = await storage.get_order(order_id) or order
    else:
        applied = apply_diffs(deal, cr.get("diffs", []))
        if applied:
            deal.setdefault("change_history", []).append(
                {"change_request_id": cr_id, "changes": applied, "applied_at": now}
            )
            deal["updated_at"] = now
            await storage.set_deal(deal_id, deal)

    # Apply proposed values to order metadata
    proposed = cr.get("proposed_values", {})
    order_meta = order.get("metadata", {})
    order_meta.update(proposed)
    order["metadata"] = order_meta

    # Apply diffs directly to order where applicable
    for diff in cr.get("diffs", []):
        field = diff.get("field", "")
        new_val = diff.get("new_value")
        if field and new_val is not None:
            order_meta[f"_changed_{field}"] = new_val

    await storage.set_order(order_id, order)

    # Mark change request as applied
    cr["status"] = ChangeRequestStatus.APPLIED.value
    cr["applied_at"] = now
    cr["applied_by"] = "system"
    await storage.set_change_request(cr_id, cr)

    return {
        "change_request_id": cr_id,
        "status": "applied",
        "order_id": order_id,
        "deal_id": deal_id,
        "deal_changes": applied,
    }


async def _cancel_for_change_request(
    storage: Any,
    deal: dict[str, Any],
    cr: dict[str, Any],
    api_key_record: Any,
    now: str,
) -> list[dict[str, Any]]:
    """Cancel the deal for an approved cancellation request and record it on the deal."""
    from ..interfaces.api.schemas import DealCancellationRequest
    from . import deal_lifecycle_service
    from .change_request_terms import cancellation_effective_date, current_value

    cr_id = cr["change_request_id"]
    deal_id = deal["deal_id"]
    before = {"status": deal.get("status"), "flight_end": current_value(deal, "flight_end")}
    result = await deal_lifecycle_service.cancel_deal(
        deal_id,
        DealCancellationRequest(
            cancel_pct=1.0,
            reason=(cr.get("reason") or "").strip()[:1000] or f"Change request {cr_id}",
            effective_date=cancellation_effective_date(cr.get("proposed_values")),
            idempotency_key=f"change-request:{cr_id}",
        ),
        api_key_record,
    )
    applied = [
        {"field": field, "old_value": before[field], "new_value": result[field]}
        for field in ("status", "flight_end")
        if result[field] != before[field]
    ]
    cancelled = await storage.get_deal(deal_id) or deal
    cancelled.setdefault("change_history", []).append(
        {"change_request_id": cr_id, "changes": applied, "applied_at": now}
    )
    cancelled["updated_at"] = now
    await storage.set_deal(deal_id, cancelled)
    return applied
