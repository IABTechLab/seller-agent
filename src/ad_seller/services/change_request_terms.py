"""Commercial terms a change request may change, read from and written to the deal.

The flight dates, impression count and price of a booked deal can only be
changed by a change request of the matching type. The deal's stored values
are the baseline: a diff whose ``old_value`` doesn't match is stale, and
severity is classified against the stored values, never the requester's.
"""

from datetime import date
from typing import Any, Optional

from fastapi import HTTPException

from ..models.change_request import ChangeType, FieldDiff
from .deal_lifecycle_service import CLOSED_STATUSES

FIELDS_BY_TYPE: dict[ChangeType, frozenset[str]] = {
    ChangeType.FLIGHT_DATES: frozenset({"flight_start", "flight_end"}),
    ChangeType.IMPRESSIONS: frozenset({"impressions"}),
    ChangeType.PRICING: frozenset({"final_cpm"}),
}
COMMERCIAL_FIELDS: frozenset[str] = frozenset().union(*FIELDS_BY_TYPE.values())


def ensure_deal_open(deal: dict[str, Any]) -> None:
    """Raise 409 ``deal_closed`` for a deal that has stopped trading."""
    status = deal.get("status")
    if status in CLOSED_STATUSES:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "deal_closed",
                "message": f"Deal '{deal.get('deal_id')}' is {status} and can't be changed.",
            },
        )


def _unprocessable(error: str, message: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"error": error, "message": message})


def _terms(deal: dict[str, Any]) -> dict[str, Any]:
    terms = deal.get("terms")
    return terms if isinstance(terms, dict) else {}


def _pricing(deal: dict[str, Any]) -> dict[str, Any]:
    pricing = deal.get("pricing")
    return pricing if isinstance(pricing, dict) else {}


def current_value(deal: dict[str, Any], field: str) -> Any:
    """The deal's stored value for a commercial field, whichever shape holds it."""
    if field == "final_cpm":
        for value in (
            deal.get("actual_price_cpm"),
            _pricing(deal).get("final_cpm"),
            _pricing(deal).get("total_cpm"),
            deal.get("total_cpm"),
        ):
            if value is not None:
                return value
        return None
    value = _terms(deal).get(field)
    return value if value is not None else deal.get(field)


def _coerce(field: str, value: Any) -> Any:
    """``value`` as the type ``field`` holds, or raise 422."""
    if field == "impressions":
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise _unprocessable("invalid_value", "impressions must be a positive integer.")
        return value
    if field == "final_cpm":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise _unprocessable("invalid_value", "final_cpm must be a positive number.")
        return float(value)
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise _unprocessable("invalid_value", f"{field} must be a YYYY-MM-DD date.") from None


def _same(field: str, stored: Any, supplied: Any) -> bool:
    if stored is None:
        return False
    if field == "final_cpm":
        return bool(abs(float(stored) - float(supplied)) < 1e-9)
    if field == "impressions":
        return bool(int(stored) == supplied)
    return bool(str(stored) == supplied)


def normalize_diffs(
    change_type: ChangeType,
    diffs: list[FieldDiff],
    proposed_values: Optional[dict[str, Any]],
    deal: dict[str, Any],
) -> list[FieldDiff]:
    """Validate a change request's diffs against its type and the stored deal.

    Commercial fields are only allowed under their own change type, and a
    commercial change type only accepts its own fields. ``old_value`` is
    filled from the deal when omitted and must match it when given.
    Commercial ``proposed_values`` must agree with the diffs.

    Raises:
        HTTPException: 422 for a field, value or window that isn't allowed,
            409 ``stale_change`` for an ``old_value`` the deal no longer has.
    """
    allowed = FIELDS_BY_TYPE.get(change_type)
    normalized: list[FieldDiff] = []
    for diff in diffs:
        if allowed is not None and diff.field not in allowed:
            raise _unprocessable(
                "field_not_allowed",
                f"A {change_type.value} change can only change {', '.join(sorted(allowed))}.",
            )
        if allowed is None and diff.field in COMMERCIAL_FIELDS:
            raise _unprocessable(
                "field_not_allowed",
                f"{diff.field} can only be changed by a "
                f"{_type_for(diff.field).value} change request.",
            )
        if diff.field not in COMMERCIAL_FIELDS:
            normalized.append(diff)
            continue
        new_value = _coerce(diff.field, diff.new_value)
        stored = current_value(deal, diff.field)
        if diff.old_value is not None:
            old_value = _coerce(diff.field, diff.old_value)
            if not _same(diff.field, stored, old_value):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "stale_change",
                        "message": f"{diff.field} is {stored!r} on the deal, not {diff.old_value!r}.",
                    },
                )
        normalized.append(FieldDiff(field=diff.field, old_value=stored, new_value=new_value))

    changed = {d.field: d.new_value for d in normalized if d.field in COMMERCIAL_FIELDS}
    for key, value in (proposed_values or {}).items():
        if key not in COMMERCIAL_FIELDS:
            continue
        if key not in changed or _coerce(key, value) != changed[key]:
            raise _unprocessable(
                "inconsistent_change",
                f"proposed_values.{key} must match the {key} diff's new_value.",
            )

    if change_type == ChangeType.CANCELLATION:
        cancellation_effective_date(proposed_values)
    _check_window(deal, changed)
    return normalized


def cancellation_effective_date(proposed_values: Optional[dict[str, Any]]) -> Optional[str]:
    """The ``effective_date`` a cancellation request asks for, or ``None`` for the apply date."""
    value = (proposed_values or {}).get("effective_date")
    return None if value is None else _coerce("effective_date", value)


async def ensure_not_below_floor(deal: dict[str, Any], price: float) -> None:
    """Raise 422 ``below_floor_price`` for a price under the deal's floor.

    The floor is the product's ``floor_cpm`` when the deal's product is in
    the catalog, and never lower than the seller's global floor.
    """
    from ..models.currency import format_price, seller_currency
    from ..models.pricing_tiers import TieredPricingConfig
    from . import catalog_service

    product_id = deal.get("product_id") or (deal.get("product") or {}).get("product_id")
    product = None
    if product_id:
        product = (await catalog_service.get_static_product_catalog())["products"].get(product_id)
    floor = max(
        float(getattr(product, "floor_cpm", None) or 0),
        TieredPricingConfig(seller_organization_id="default").global_floor_cpm,
    )
    if price < floor:
        currency = deal.get("currency") or _pricing(deal).get("currency") or seller_currency()
        raise HTTPException(
            status_code=422,
            detail={
                "error": "below_floor_price",
                "message": f"final_cpm {format_price(price, currency)} is below the "
                f"floor of {format_price(floor, currency)} for this deal.",
                "floor_cpm": floor,
                "final_cpm": price,
            },
        )


def _type_for(field: str) -> ChangeType:
    return next(t for t, fields in FIELDS_BY_TYPE.items() if field in fields)


def _check_window(deal: dict[str, Any], changed: dict[str, Any]) -> None:
    if "flight_start" not in changed and "flight_end" not in changed:
        return
    start = changed.get("flight_start") or current_value(deal, "flight_start")
    end = changed.get("flight_end") or current_value(deal, "flight_end")
    if start and end and str(start) > str(end):
        raise _unprocessable(
            "invalid_flight_window", f"flight_end {end} would be before flight_start {start}."
        )


def stale_fields(deal: dict[str, Any], diffs: list[dict[str, Any]]) -> list[str]:
    """Commercial fields whose stored value no longer matches a diff's ``old_value``."""
    return [
        diff["field"]
        for diff in diffs
        if diff.get("field") in COMMERCIAL_FIELDS
        and not _same(diff["field"], current_value(deal, diff["field"]), diff.get("old_value"))
    ]


def apply_diffs(deal: dict[str, Any], diffs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Write commercial diffs into the deal in whichever shape it stores them.

    Returns the applied changes. OpenRTB ``bidfloor`` follows a price change
    and ``ext.impressions`` follows an impression change.
    """
    applied = []
    stored_openrtb = deal.get("openrtb_params")
    openrtb: dict[str, Any] = stored_openrtb if isinstance(stored_openrtb, dict) else {}
    for diff in diffs:
        field, value = diff.get("field"), diff.get("new_value")
        if field not in COMMERCIAL_FIELDS:
            continue
        if field == "final_cpm":
            if "actual_price_cpm" in deal or not _pricing(deal):
                deal["actual_price_cpm"] = value
            for key in ("final_cpm", "total_cpm"):
                if key in _pricing(deal):
                    deal["pricing"][key] = value
            if "bidfloor" in openrtb:
                openrtb["bidfloor"] = value
        else:
            terms = _terms(deal)
            if field in terms:
                terms[field] = value
            if field in deal or field not in terms:
                deal[field] = value
            ext = openrtb.get("ext")
            if field == "impressions" and isinstance(ext, dict) and "impressions" in ext:
                ext["impressions"] = value
        applied.append({"field": field, "old_value": diff.get("old_value"), "new_value": value})
    return applied
