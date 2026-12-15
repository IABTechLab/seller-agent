# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Quote and deal booking models for the IAB Deals API v1.0.

Implements the two-phase quote-then-book flow:
- Phase 1: Buyer requests non-binding pricing quotes from sellers
- Phase 2: Buyer books a deal by referencing an accepted quote

See: docs/api/deal-creation-api-contract.md
"""

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field

from .currency import seller_currency
from .pricing_type import PricingType


class QuoteStatus(str, Enum):
    """Status of a price quote."""

    AVAILABLE = "available"
    BOOKED = "booked"
    EXPIRED = "expired"
    DECLINED = "declined"


class DealBookingStatus(str, Enum):
    """Status of a booked deal."""

    PROPOSED = "proposed"
    # "confirmed" was always a real domain status (deal export/push logic
    # compares against the literal), but the member was missing — so
    # deal_service.create_deal_from_template / bulk create raised
    # AttributeError (500) on every call. Surfaced by the EP-5.2 tests.
    CONFIRMED = "confirmed"
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


# =============================================================================
# Request Models
# =============================================================================


class QuoteBuyerIdentity(BaseModel):
    """Buyer identity included in a quote request."""

    seat_id: Optional[str] = None
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    dsp_platform: Optional[str] = None


class QuoteRequest(BaseModel):
    """Request for a non-binding price quote."""

    product_id: str
    deal_type: str  # "PG", "PD", or "PA"
    impressions: Optional[int] = None
    flight_start: Optional[str] = None  # YYYY-MM-DD
    flight_end: Optional[str] = None  # YYYY-MM-DD
    target_cpm: Optional[float] = None
    buyer_identity: Optional[QuoteBuyerIdentity] = None


class DealBookingRequest(BaseModel):
    """Request to book a deal from a quote."""

    quote_id: str
    buyer_identity: Optional[QuoteBuyerIdentity] = None
    notes: Optional[str] = None


# =============================================================================
# Response Models
# =============================================================================


class QuoteProductInfo(BaseModel):
    """Product summary in a quote response."""

    product_id: str
    name: str
    inventory_type: str


class QuotePricing(BaseModel):
    """Pricing breakdown in a quote response."""

    pricing_type: PricingType = PricingType.FIXED
    base_cpm: Optional[float] = None
    tier_discount_pct: float = 0.0
    volume_discount_pct: float = 0.0
    final_cpm: float
    currency: str = Field(default_factory=seller_currency)
    pricing_model: str = "cpm"
    rationale: str = ""


class QuoteTerms(BaseModel):
    """Deal terms in a quote response."""

    impressions: Optional[int] = None
    flight_start: str
    flight_end: str
    guaranteed: bool = False


class QuoteAvailability(BaseModel):
    """Availability info in a quote response.

    Honest-availability policy (mirroring the avails endpoint):
    ``inventory_available`` is derived from the product's declared capacity
    vs the requested volume (see ``quote_service.create_quote``);
    ``estimated_fill_rate`` and ``competing_demand`` have no data source in
    the reference implementation and stay ``None`` — never fabricated.
    """

    inventory_available: bool = True
    estimated_fill_rate: Optional[float] = None
    competing_demand: Optional[str] = None


def _configured_seller_id() -> str:
    from ..config import get_settings, seller_id_or_default

    return seller_id_or_default(get_settings())


class QuoteResponse(BaseModel):
    """Non-binding price quote from the seller."""

    quote_id: str
    status: QuoteStatus = QuoteStatus.AVAILABLE
    product: QuoteProductInfo
    pricing: QuotePricing
    terms: QuoteTerms
    availability: QuoteAvailability = Field(default_factory=QuoteAvailability)
    deal_type: str
    buyer_tier: str
    expires_at: str  # ISO 8601
    seller_id: str = Field(default_factory=_configured_seller_id)
    created_at: str  # ISO 8601
    deal_id: Optional[str] = None  # Set when quote is booked


class DealBookingResponse(BaseModel):
    """Confirmed deal booked from a quote."""

    deal_id: str
    deal_type: str
    status: DealBookingStatus = DealBookingStatus.PROPOSED
    quote_id: str
    product: QuoteProductInfo
    pricing: QuotePricing
    terms: QuoteTerms
    buyer_tier: str
    expires_at: str  # ISO 8601 — acceptance window
    activation_instructions: dict[str, str] = Field(default_factory=dict)
    openrtb_params: dict[str, Any] = Field(default_factory=dict)
    created_at: str  # ISO 8601
