"""Cancellation and makegood requests on a booked deal.

A deal can be changed by the seller's operator, or by the buyer that booked
it. Ownership is the booking buyer's full identity (``buyer_id`` on the
deal): its agency, advertiser and seat together, so two agencies buying for
the same advertiser are different owners, while a new key carrying the same
identity is the same one. A deal with no recorded owner can only be changed
by the operator.
"""

import uuid
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import HTTPException

from ..models.api_key import ApiKeyRole
from . import order_service

GRACE_DAYS = 1
CLOSED_STATUSES = frozenset({"cancelled", "deprecated", "expired", "completed", "failed"})
MAKEGOOD_INELIGIBLE_STATUSES = frozenset({"cancelled", "deprecated", "expired", "failed"})
IDEMPOTENCY_TTL_SECONDS = 86400


_OWNER_FIELDS = ("agency_id", "advertiser_id", "seat_id")


def owner_identity(identity: Any) -> Optional[str]:
    """The owner a buyer identity books under; ``None`` for an identity with no fields.

    Every identity field the buyer has, in a fixed order (for example
    ``agency:ag-2|advertiser:adv-1``), so buyers that share an advertiser
    but not an agency or seat are different owners.
    """
    parts = [
        f"{field.removesuffix('_id')}:{value}"
        for field in _OWNER_FIELDS
        if (value := getattr(identity, field, None))
    ]
    return "|".join(parts) or None


def owner_key(api_key_record: Any) -> Optional[str]:
    """The owner a buyer API key books under; ``None`` for keys with no identity."""
    return owner_identity(api_key_record.identity)


def deal_owner(deal: dict[str, Any]) -> Optional[str]:
    """The buyer that owns ``deal``, or ``None`` when no owner was recorded."""
    owner = deal.get("buyer_id")
    return str(owner) if owner else None


def _require_key(api_key_record: Any) -> None:
    """Raise 401 for a caller with no API key, before anything about the deal is read."""
    if api_key_record is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "authentication_required", "message": "API key required."},
        )


def acting_party(api_key_record: Any) -> Optional[str]:
    """``operator`` or the buyer's owner identity for a key, or raise 401 without one."""
    _require_key(api_key_record)
    if api_key_record.role == ApiKeyRole.OPERATOR:
        return "operator"
    return owner_key(api_key_record)


def _authorize(deal: dict[str, Any], api_key_record: Any) -> str:
    """The acting party (``operator`` or the owner), or raise 401/403."""
    caller = acting_party(api_key_record)
    if caller == "operator":
        return caller
    owner = deal_owner(deal)
    if owner is None:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "buyer_mismatch",
                "message": "This deal has no recorded buyer; only the seller's operator can change it.",
            },
        )
    if caller != owner:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "buyer_mismatch",
                "message": "This deal was booked by a different buyer.",
            },
        )
    return caller


def _today() -> date:
    return datetime.utcnow().date()


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _terms(deal: dict[str, Any]) -> dict[str, Any]:
    terms = deal.get("terms")
    return terms if isinstance(terms, dict) else {}


def _impressions(deal: dict[str, Any]) -> Optional[int]:
    value = _terms(deal).get("impressions")
    return value if value is not None else deal.get("impressions")


def _set_impressions(deal: dict[str, Any], impressions: int) -> None:
    if "impressions" in _terms(deal):
        deal["terms"]["impressions"] = impressions
    if "impressions" in deal:
        deal["impressions"] = impressions
    ext = (deal.get("openrtb_params") or {}).get("ext")
    if isinstance(ext, dict) and "impressions" in ext:
        ext["impressions"] = impressions


def _flight_end(deal: dict[str, Any]) -> Optional[date]:
    value = _terms(deal).get("flight_end") or deal.get("flight_end")
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _set_flight_end(deal: dict[str, Any], flight_end: date) -> None:
    terms = _terms(deal)
    if "flight_end" in terms:
        terms["flight_end"] = flight_end.isoformat()
    if "flight_end" in deal or "flight_end" not in terms:
        deal["flight_end"] = flight_end.isoformat()


def _unprocessable(error: str, message: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"error": error, "message": message})


def _conflict(error: str, message: str) -> HTTPException:
    return HTTPException(status_code=409, detail={"error": error, "message": message})


async def _replay(storage: Any, key: Optional[str], payload: dict[str, Any]) -> Optional[dict]:
    """The stored result for a replayed idempotency key, or ``None``."""
    if not key:
        return None
    from ..interfaces.api import contract_mappers as cm

    prior = await storage.get(key)
    if not isinstance(prior, dict) or "result" not in prior:
        return None
    if prior.get("payload_hash") != cm.request_payload_hash(payload):
        raise HTTPException(
            status_code=409,
            detail=cm.idempotency_conflict_detail(
                "idempotency_key was already used for a different request on this deal."
            ),
        )
    result: dict[str, Any] = prior["result"]
    return result


async def _remember(storage: Any, key: Optional[str], payload: dict, result: dict) -> None:
    if not key:
        return
    from ..interfaces.api import contract_mappers as cm

    await storage.set(
        key,
        {"payload_hash": cm.request_payload_hash(payload), "result": result},
        ttl=IDEMPOTENCY_TTL_SECONDS,
    )


def _cancellation_result(deal: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    flight_end = _flight_end(deal)
    return {
        "deal_id": deal["deal_id"],
        "status": deal.get("status"),
        "remaining_impressions": 0 if deal.get("status") == "cancelled" else _impressions(deal),
        "flight_end": flight_end.isoformat() if flight_end else None,
        "cancellation": record,
    }


async def cancel_deal(deal_id: str, request: Any, api_key_record: Any) -> dict[str, Any]:
    """Cancel all (``cancel_pct`` 1.0) or part of a booked deal.

    A full cancellation effective today ends the deal; one effective later
    shortens the flight to end the day before. A partial cancellation
    reduces the remaining impressions by ``cancel_pct``. Notice periods
    (``cancellation_window_days`` on the deal) are enforced.
    """
    from ..events.helpers import emit_event
    from ..events.models import EventType
    from ..storage.factory import get_storage
    from . import deal_service

    storage = await get_storage()
    _require_key(api_key_record)
    deal = await deal_service.get_deal(deal_id)
    actor = _authorize(deal, api_key_record)

    payload = {"deal_id": deal_id, **request.model_dump(exclude={"idempotency_key"})}
    idem_key = (
        f"idempotency:deal_cancel:{actor}:{request.idempotency_key}"
        if request.idempotency_key
        else None
    )
    replayed = await _replay(storage, idem_key, payload)
    if replayed is not None:
        return replayed

    full = request.cancel_pct == 1
    status = deal.get("status")
    if status == "cancelled" and full:
        previous = (deal.get("cancellations") or [None])[-1] or {
            "cancel_pct": 1.0,
            "reason": deal.get("cancel_reason"),
            "recorded_at": deal.get("cancelled_at"),
        }
        return _cancellation_result(deal, previous)
    if status in CLOSED_STATUSES:
        raise _conflict("deal_not_cancellable", f"A deal in '{status}' status can't be cancelled.")

    today = _today()
    flight_end = _flight_end(deal)
    if flight_end and flight_end < today - timedelta(days=GRACE_DAYS):
        raise _conflict("flight_ended", f"The flight ended on {flight_end.isoformat()}.")

    if request.effective_date:
        try:
            effective = date.fromisoformat(request.effective_date)
        except ValueError:
            raise _unprocessable(
                "invalid_effective_date", "effective_date must be a YYYY-MM-DD date."
            ) from None
    else:
        effective = today
    if effective < today - timedelta(days=GRACE_DAYS):
        raise _unprocessable("effective_date_in_past", "effective_date is in the past.")
    if flight_end and effective > flight_end:
        raise _unprocessable(
            "effective_date_after_flight",
            f"effective_date is after the flight ends on {flight_end.isoformat()}.",
        )
    notice_days = int(deal.get("cancellation_window_days") or 0)
    if notice_days and effective < today + timedelta(days=notice_days):
        raise _unprocessable(
            "cancellation_window",
            f"This deal requires {notice_days} days' notice; the earliest effective date is "
            f"{(today + timedelta(days=notice_days)).isoformat()}.",
        )

    impressions_before = _impressions(deal)
    record: dict[str, Any] = {
        "cancel_pct": request.cancel_pct,
        "reason": request.reason,
        "effective_date": effective.isoformat(),
        "impressions_before": impressions_before,
        "requested_by": actor,
        "recorded_at": _now(),
    }
    if full and effective <= today:
        deal["status"] = "cancelled"
        deal["cancelled_at"] = record["recorded_at"]
        deal["cancel_reason"] = request.reason
        record["impressions_after"] = 0
    elif full:
        _set_flight_end(deal, effective - timedelta(days=1))
        record["impressions_after"] = impressions_before
        record["flight_end_after"] = (effective - timedelta(days=1)).isoformat()
    else:
        if impressions_before is None:
            raise _unprocessable(
                "impressions_unknown", "This deal has no impression count to cancel part of."
            )
        impressions_after = round(impressions_before * (1 - request.cancel_pct))
        if impressions_after in (0, impressions_before):
            raise _unprocessable(
                "invalid_cancel_pct",
                "cancel_pct must remove some but not all impressions; use 1.0 to cancel fully.",
            )
        _set_impressions(deal, impressions_after)
        record["impressions_after"] = impressions_after

    deal.setdefault("cancellations", []).append(record)
    deal["updated_at"] = record["recorded_at"]
    await storage.set_deal(deal_id, deal)
    if deal["status"] == "cancelled":
        await order_service.close_order_for_deal(
            storage, deal_id, reason=f"Deal cancelled: {request.reason}", actor=actor
        )
    await emit_event(
        event_type=EventType.DEAL_CANCELLED,
        deal_id=deal_id,
        payload={
            "cancel_pct": request.cancel_pct,
            "effective_date": record["effective_date"],
            "impressions_before": impressions_before,
            "impressions_after": record["impressions_after"],
            "status": deal.get("status"),
            "requested_by": actor,
        },
    )

    result = _cancellation_result(deal, record)
    await _remember(storage, idem_key, payload, result)
    return result


async def request_makegood(deal_id: str, request: Any, api_key_record: Any) -> dict[str, Any]:
    """Record a buyer's makegood request against a deal for the operator to review."""
    from ..events.helpers import emit_event
    from ..events.models import EventType
    from ..storage.factory import get_storage
    from . import deal_service

    storage = await get_storage()
    _require_key(api_key_record)
    deal = await deal_service.get_deal(deal_id)
    actor = _authorize(deal, api_key_record)

    payload = {"deal_id": deal_id, **request.model_dump(exclude={"idempotency_key"})}
    idem_key = (
        f"idempotency:deal_makegood:{actor}:{request.idempotency_key}"
        if request.idempotency_key
        else None
    )
    replayed = await _replay(storage, idem_key, payload)
    if replayed is not None:
        return replayed

    status = deal.get("status")
    if status in MAKEGOOD_INELIGIBLE_STATUSES:
        raise _conflict(
            "deal_not_eligible", f"A deal in '{status}' status can't receive makegoods."
        )

    record = {
        "makegood_id": f"mg-{uuid.uuid4().hex[:12]}",
        "deal_id": deal_id,
        "status": "pending_review",
        **request.model_dump(exclude={"idempotency_key"}),
        "requested_by": actor,
        "requested_at": _now(),
    }
    deal.setdefault("makegood_requests", []).append(record)
    deal["updated_at"] = record["requested_at"]
    await storage.set_deal(deal_id, deal)
    await emit_event(
        event_type=EventType.DEAL_MAKEGOOD_REQUESTED,
        deal_id=deal_id,
        payload={
            "makegood_id": record["makegood_id"],
            "shortfall_grps": request.shortfall_grps,
            "requested_by": actor,
        },
    )

    await _remember(storage, idem_key, payload, record)
    return record


async def list_makegoods(deal_id: str, api_key_record: Any) -> dict[str, Any]:
    """Makegood requests recorded against a deal (owner or operator only)."""
    from . import deal_service

    _require_key(api_key_record)
    deal = await deal_service.get_deal(deal_id)
    _authorize(deal, api_key_record)
    requests = deal.get("makegood_requests") or []
    return {"deal_id": deal_id, "makegood_requests": requests, "count": len(requests)}
