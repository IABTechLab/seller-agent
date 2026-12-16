"""Cancellation and makegood requests on a booked deal (buyer owner or operator)."""

from typing import Any

from fastapi import APIRouter, Depends

from ....services import deal_lifecycle_service
from .. import deps
from ..schemas import DealCancellationRequest, DealMakegoodRequest

router = APIRouter()


@router.post("/api/v1/deals/{deal_id}/cancel", tags=["Deal Booking"])
async def cancel_deal(
    deal_id: str,
    request: DealCancellationRequest,
    api_key_record: Any = Depends(deps._get_optional_api_key_record),
) -> dict[str, Any]:
    """Cancel all (``cancel_pct`` 1.0) or part of a booked deal.

    Allowed for the buyer that booked the deal and for the seller's
    operator. A full cancellation effective today ends the deal; one with a
    later ``effective_date`` shortens the flight to end the day before. A
    partial cancellation reduces the remaining impressions by
    ``cancel_pct``. A notice period on the deal (``cancellation_window_days``)
    is enforced with HTTP 422 ``cancellation_window``. Repeating a full
    cancellation returns the existing one; ``idempotency_key`` makes any
    retry return the original result.
    """
    return await deal_lifecycle_service.cancel_deal(deal_id, request, api_key_record)


@router.post("/api/v1/deals/{deal_id}/makegoods", tags=["Deal Booking"], status_code=202)
async def request_makegood(
    deal_id: str,
    request: DealMakegoodRequest,
    api_key_record: Any = Depends(deps._get_optional_api_key_record),
) -> dict[str, Any]:
    """Record a makegood request for the seller's operator to review.

    Returns the request with ``status: "pending_review"``; replacement
    inventory is offered by the seller separately.
    """
    return await deal_lifecycle_service.request_makegood(deal_id, request, api_key_record)


@router.get("/api/v1/deals/{deal_id}/makegoods", tags=["Deal Booking"])
async def list_makegoods(
    deal_id: str,
    api_key_record: Any = Depends(deps._get_optional_api_key_record),
) -> dict[str, Any]:
    """Makegood requests recorded against a deal (buyer owner or operator)."""
    return await deal_lifecycle_service.list_makegoods(deal_id, api_key_record)
