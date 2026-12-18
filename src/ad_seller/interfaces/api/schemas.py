# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Request/response models for the REST API.

Extracted verbatim from ``interfaces/api/main.py`` (EP-3.1). Wire shapes
are unchanged — these are the same Pydantic models the endpoints have
always used.

The avails models (legacy ``AvailsRequest``/``AvailsResponse`` and the
OpenDirect 2.1 spec-dialect ``ProductAvailsSearch``/``Avails``/
``AvailsStatus``/``AvailsCollection``) are the shared contract classes
from ``iab_agentic_primitives.protocol``, re-exported here so existing
imports keep working (EP-12 adoption: one canonical home for the avails
wire contract, no per-repo drift). Same wire dialect; the
only behavior change is policy-conformant emission — optionals with no
value are omitted, never null-padded (see
``tests/unit/test_avails_contract_adoption.py``).
"""

from typing import Any, Optional

from iab_agentic_primitives.protocol import (
    Avails as Avails,  # noqa: PLC0414 — explicit re-export
)
from iab_agentic_primitives.protocol import (
    AvailsCollection as AvailsCollection,  # noqa: PLC0414 — explicit re-export
)
from iab_agentic_primitives.protocol import (
    AvailsRequest as AvailsRequest,  # noqa: PLC0414 — explicit re-export
)
from iab_agentic_primitives.protocol import (
    AvailsResponse as AvailsResponse,  # noqa: PLC0414 — explicit re-export
)
from iab_agentic_primitives.protocol import (
    AvailsStatus as AvailsStatus,  # noqa: PLC0414 — explicit re-export
)
from iab_agentic_primitives.protocol import DealBookingResponse
from iab_agentic_primitives.protocol import (
    ProductAvailsSearch as ProductAvailsSearch,  # noqa: PLC0414 — explicit re-export
)
from pydantic import BaseModel, Field, field_validator, model_validator

from ...models.currency import normalize_currency_code, seller_currency
from ...models.linear_tv import DEMO_PATTERN, DaypartName


class PricingRequest(BaseModel):
    """Request for pricing information."""

    product_id: str
    buyer_tier: str = "public"
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    volume: int = 0
    agent_url: Optional[str] = None


class PricingResponse(BaseModel):
    """Pricing response."""

    product_id: str
    base_price: float
    final_price: float
    currency: str
    tier_discount: float
    volume_discount: float
    rationale: str


class ProposalRequest(BaseModel):
    """Request to submit a proposal."""

    product_id: str
    deal_type: str
    price: float
    impressions: int
    start_date: str
    end_date: str
    buyer_id: Optional[str] = None
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    agent_url: Optional[str] = None


class ProposalErrorDetail(BaseModel):
    """Causeful machine-readable proposal error (seller issue #34).

    FD-6 structured-error house style: a stable snake_case ``code`` names
    the cause (``missing_required_fields``, ``product_not_found``,
    ``audience_validation``, ``pricing``, ``availability``,
    ``crew_evaluation_error``, ``internal``), ``stage`` names the
    ProposalHandlingFlow stage that failed the proposal, and ``detail``
    carries the human-readable explanation.
    """

    stage: str
    code: str
    detail: str = ""


class ProposalResponse(BaseModel):
    """Proposal submission response.

    Wire-compat note: a failed evaluation still answers HTTP 200 with
    ``status="failed"`` — but ``errors[]`` is now guaranteed non-empty and
    causeful whenever the status is ``failed`` (seller issue #34).
    """

    proposal_id: str
    recommendation: str
    status: str
    counter_terms: Optional[dict[str, Any]] = None
    approval_id: Optional[str] = None
    pricing_verified: bool = False
    pricing_verification_reason: str = ""
    errors: list[ProposalErrorDetail] = []


class DealRequest(BaseModel):
    """Request to generate a deal."""

    proposal_id: str
    dsp_platform: Optional[str] = None


class DealResponse(BaseModel):
    """Deal generation response."""

    deal_id: str
    deal_type: str
    price: float
    pricing_model: str
    openrtb_params: dict[str, Any]
    activation_instructions: dict[str, str]
    # The proposal terms the deal was built from (None on a deal generated
    # before they were returned).
    product_id: Optional[str] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None


class DiscoveryRequest(BaseModel):
    """Discovery query request."""

    query: str
    buyer_tier: str = "public"
    agency_id: Optional[str] = None
    agent_url: Optional[str] = None


class PackageCreateRequest(BaseModel):
    """Request to create a curated package.

    Accepts the new typed `audience_capabilities` shape (proposal §5.7).
    Legacy callers may still send `audience_segment_ids: list[str]` as
    flat input -- the field is retained as deprecated and will be folded
    into `audience_capabilities.standard_segment_ids` (with implicit
    AT 1.1) by `create_package`.
    """

    name: str
    description: Optional[str] = None
    product_ids: list[str] = []
    cat: list[str] = []
    cattax: int = 2
    # New typed shape. Optional so legacy callers that only send
    # audience_segment_ids do not break. When None and audience_segment_ids
    # is present, create_package builds the capabilities dict from the
    # legacy field.
    audience_capabilities: Optional[dict] = None
    # Deprecated; retained for backward compat. Folded into
    # audience_capabilities.standard_segment_ids when audience_capabilities
    # is None.
    audience_segment_ids: list[str] = []
    device_types: list[int] = []
    ad_formats: list[str] = []
    geo_targets: list[str] = []
    base_price: float
    floor_price: float
    tags: list[str] = []
    is_featured: bool = False
    seasonal_label: Optional[str] = None


class DynamicPackageRequest(BaseModel):
    """Request to assemble a dynamic package from product IDs."""

    name: str
    product_ids: list[str]


class AudienceFilterModel(BaseModel):
    """Optional audience filter sub-object on `POST /media-kit/search`.

    Mirrors the query-param triple on `GET /packages`: type + id + version.
    When present, search results are restricted to packages whose
    `audience_capabilities` match. See proposal §5.7.
    """

    audience_type: Optional[str] = None
    audience_id: Optional[str] = None
    taxonomy_version: Optional[str] = None


class MediaKitSearchRequest(BaseModel):
    """Request to search packages."""

    query: str
    buyer_tier: str = "public"
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    audience_filter: Optional[AudienceFilterModel] = None


class CounterOfferRequest(BaseModel):
    """Request to submit a counter-offer in a negotiation."""

    buyer_price: float
    buyer_tier: str = "public"
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    # EP-5.2: buyer agent URL for registry trust verification. Without it
    # (and without an API key) self-asserted tier claims floor to PUBLIC.
    agent_url: Optional[str] = None


class NegotiationRoundView(BaseModel):
    """A single negotiation round as the counterparty is allowed to see it.

    A whitelist, NOT a dump of the internal ``NegotiationRound``. Two of the
    internal round fields undo the very redaction ``NegotiationStatusResponse``
    exists to enforce, so they are excluded here:

    - ``concession_pct`` / ``cumulative_concession_pct``: the engine computes
      the cumulative figure as ``(base_price - counter) / base_price``, so
      ``seller_price / (1 - cumulative_concession_pct)`` reconstructs the
      seller's ``base_price`` EXACTLY. Serializing it hands back the anchor
      the top level just dropped.
    - ``rationale``: on a below-floor offer the engine's rationale states the
      floor price in prose ("Countering at the floor price $X CPM ...").

    Excluding ``rationale`` here is boundary filtering on this read endpoint
    only; whether the engine should put the floor in rationale text at all is
    a separate, still-open decision.
    """

    round_number: int
    buyer_price: float
    seller_price: float
    action: str
    timestamp: Optional[str] = None


class NegotiationStatusResponse(BaseModel):
    """Buyer-facing negotiation status for ``GET /proposals/{id}/negotiation``.

    Deliberately NOT a dump of the internal ``NegotiationHistory``. The
    seller's ``strategy``, ``base_price``, ``floor_price`` and
    ``NegotiationLimits`` (``max_rounds``) are internal guardrails and must
    never cross the wire — the shared ``Negotiation`` primitive excludes all
    four for exactly that reason. Pinning the wire shape here also keeps a
    later addition to the service's history dict from silently re-leaking
    them.

    ``rounds`` is typed (``NegotiationRoundView``) rather than passed through
    as raw dicts: the internal round dumps carry ``cumulative_concession_pct``
    (which reconstructs ``base_price`` exactly) and ``rationale`` (which can
    state the floor in prose). The service keeps projecting full rounds — its
    internal consumer (``terminal_round_response``) needs them — and this
    model drops the unsafe fields at the wire.
    """

    negotiation_id: str
    proposal_id: str
    # Projected by the service once quote-led negotiations record their
    # quote id on the history; None until then. Declared here so the
    # response model passes it through instead of silently stripping it.
    quote_id: Optional[str] = None
    product_id: str
    buyer_tier: str
    status: str
    total_rounds: int
    rounds: list[NegotiationRoundView] = []
    started_at: str
    completed_at: Optional[str] = None
    package_id: Optional[str] = None


class QuoteBuyerIdentityModel(BaseModel):
    """Buyer identity in a quote request."""

    seat_id: Optional[str] = None
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    dsp_platform: Optional[str] = None


class QuoteRequestModel(BaseModel):
    """API request model for POST /api/v1/quotes."""

    product_id: str
    deal_type: str
    impressions: Optional[int] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None
    target_cpm: Optional[float] = None
    buyer_identity: Optional[QuoteBuyerIdentityModel] = None


class DealBookingRequestModel(BaseModel):
    """API request model for POST /api/v1/deals.

    `audience_plan` is optional and follows the wire shape documented at
    `docs/api/audience_plan_wire_format.md`. When present the seller
    pre-flights it against its own `audience_capabilities` and rejects
    with a structured `audience_plan_unsupported` error if any part
    cannot be honored (proposal §5.7 layer 3).
    """

    quote_id: str
    buyer_identity: Optional[QuoteBuyerIdentityModel] = None
    notes: Optional[str] = None
    audience_plan: Optional[dict] = None


class AgenticAudienceMatchRequest(BaseModel):
    """API request model for POST /agentic-audience/match (proposal §5.7).

    Accepts a single `AudienceRef` (must be `type=agentic`) and an optional
    package_id scope. Returns a deterministic mock-quality match score and
    quality bucket. Real model is Epic 2 / E2-2.
    """

    audience_ref: dict
    package_id: Optional[str] = None


class CreateSessionRequest(BaseModel):
    """Request to create a new session."""

    seat_id: Optional[str] = None
    agency_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    is_authenticated: bool = False
    agent_url: Optional[str] = None


class SessionMessageRequest(BaseModel):
    """Request to send a message within a session."""

    message: str


class ApprovalDecisionRequest(BaseModel):
    """Request to submit an approval decision."""

    decision: str  # "approve", "reject", or "counter"
    decided_by: str = "anonymous"
    reason: str = ""
    modifications: dict[str, Any] = {}


class CreateApiKeyRequest(BaseModel):
    """Request to create a new BUYER-role API key.

    Operator keys are created via POST /auth/api-keys/operator
    (CreateOperatorApiKeyRequest) — they carry no buyer identity.
    """

    seat_id: Optional[str] = None
    seat_name: Optional[str] = None
    dsp_platform: Optional[str] = None
    agency_id: Optional[str] = None
    agency_name: Optional[str] = None
    agency_holding_company: Optional[str] = None
    advertiser_id: Optional[str] = None
    advertiser_name: Optional[str] = None
    # OpenRTB deal allow-lists stamped on this buyer's deals
    seat_ids: list[str] = Field(default_factory=list)
    advertiser_domains: list[str] = Field(default_factory=list)
    label: str = ""
    expires_in_days: Optional[int] = None


class CreateOperatorApiKeyRequest(BaseModel):
    """Request to create a new OPERATOR-role API key (no buyer identity)."""

    label: str = ""
    expires_in_days: Optional[int] = None


class DiscoverAgentRequest(BaseModel):
    """Request to discover an agent by URL."""

    agent_url: str


class UpdateTrustRequest(BaseModel):
    """Request to update an agent's trust status."""

    trust_status: str  # TrustStatus value
    notes: Optional[str] = None


class CreateOrderRequest(BaseModel):
    """Request to create a new order."""

    deal_id: Optional[str] = None
    quote_id: Optional[str] = None
    metadata: Optional[dict] = None


class TransitionOrderRequest(BaseModel):
    """Request to transition an order to a new state."""

    to_status: str
    actor: str = "system"
    reason: str = ""
    metadata: Optional[dict] = None


class FieldDiffModel(BaseModel):
    field: str
    old_value: Any = None
    new_value: Any = None


class CreateChangeRequestModel(BaseModel):
    """Request to create a change request for an order."""

    idempotency_key: str = Field(min_length=1)
    order_id: Optional[str] = None
    deal_id: Optional[str] = None
    change_type: str
    diffs: list[FieldDiffModel] = []
    proposed_values: Optional[dict] = None
    reason: str = ""
    requested_by: str = "system"

    @model_validator(mode="after")
    def _names_order_or_deal(self) -> "CreateChangeRequestModel":
        if not self.order_id and not self.deal_id:
            raise ValueError("A change request needs an order_id or a deal_id.")
        return self


class ReviewChangeRequestModel(BaseModel):
    """Approve or reject a change request."""

    decision: str  # "approve" or "reject"
    decided_by: str = "system"
    reason: str = ""


class DealFromTemplateRequest(BaseModel):
    """Request model for POST /api/v1/deals/from-template."""

    deal_type: str  # PG, PD, PA
    product_id: str
    impressions: Optional[int] = None
    max_cpm: Optional[float] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None
    buyer_identity: Optional[QuoteBuyerIdentityModel] = None
    notes: Optional[str] = None
    # EP-5.2: buyer agent URL for registry trust verification. When present,
    # the registry-verified ceiling caps even the API key's identity tier.
    agent_url: Optional[str] = None


class DealFromTemplateResponse(BaseModel):
    """Response for template-based deal creation."""

    deal_id: str
    order_id: Optional[str] = None
    status: str
    deal_type: str
    product_id: str
    actual_price_cpm: float
    currency: str = "USD"
    impressions: Optional[int] = None
    flight_start: str
    flight_end: str
    buyer_tier: str
    activation_instructions: dict[str, str]
    guaranteed: bool = False
    openrtb_params: Optional[dict[str, Any]] = None
    schain: Optional[dict[str, Any]] = None
    created_at: str


class DealListResponse(BaseModel):
    """Page of stored deals in the shared booking-response shape."""

    deals: list[DealBookingResponse]
    count: int
    # deal_ids of stored rows that could not be mapped to the wire shape; a
    # bad row is reported here instead of taking the whole list down.
    skipped: list[str] = []


class DealRejectionDetail(BaseModel):
    """Rejection detail when max_cpm is below seller floor."""

    error: str
    message: str
    seller_minimum_cpm: float
    buyer_max_cpm: float
    product_id: str
    deal_type: str


class SupplyChainNodeModel(BaseModel):
    """A node in the supply chain (sellers.json format)."""

    asi: str  # Account System Identifier (domain)
    sid: str  # Seller ID within the exchange
    name: Optional[str] = None
    domain: Optional[str] = None
    seller_type: Optional[str] = None  # PUBLISHER, INTERMEDIARY, BOTH; None = not known
    is_direct: bool
    comment: Optional[str] = None


class SupplyChainResponse(BaseModel):
    """Supply chain transparency response (sellers.json-like self-description)."""

    seller_id: str
    seller_name: Optional[str] = None
    seller_type: Optional[str] = None  # PUBLISHER, INTERMEDIARY, BOTH; None = not known
    domain: Optional[str] = None
    is_direct: bool
    supported_deal_types: list[str]
    contact_email: Optional[str] = None
    schain: list[SupplyChainNodeModel]
    version: str = "1.0"


class DealPerformanceResponse(BaseModel):
    """Deal delivery and performance metrics."""

    deal_id: str
    impressions_available: int
    impressions_served: int
    fill_rate: float
    win_rate: float
    avg_cpm_actual: float
    delivery_pacing: str  # ahead, on_track, behind, not_started
    last_updated: str


class BulkDealOperation(BaseModel):
    """A single operation in a bulk deal request."""

    action: str  # create, update, cancel
    deal_id: Optional[str] = None  # required for update/cancel
    quote_id: Optional[str] = None  # required for create
    buyer_identity: Optional[QuoteBuyerIdentityModel] = None
    notes: Optional[str] = None


class BulkDealRequest(BaseModel):
    """Batch of deal operations."""

    operations: list[BulkDealOperation]


class BulkDealOperationResult(BaseModel):
    """Result of a single bulk operation."""

    index: int
    action: str
    success: bool
    deal_id: Optional[str] = None
    error: Optional[str] = None


class BulkDealResponse(BaseModel):
    """Batch results for bulk deal operations."""

    total: int
    succeeded: int
    failed: int
    results: list[BulkDealOperationResult]


class InventoryTypeOverride(BaseModel):
    """Override inventory type classification for a product."""

    product_id: str
    inventory_type: str  # display, video, ctv, mobile_app, native, audio
    reason: Optional[str] = None


class InventoryTypeOverrideResponse(BaseModel):
    """Response confirming the override."""

    product_id: str
    previous_type: Optional[str] = None
    new_type: str
    applied_at: str


class RateCardEntry(BaseModel):
    """Rate card entry mapping inventory type to base CPM."""

    inventory_type: str  # display, video, ctv, mobile_app, native, audio
    base_cpm: float = Field(gt=0)  # a rate card entry can never price at or below zero
    currency: str = Field(default_factory=seller_currency)
    effective_date: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, value: object) -> str:
        return normalize_currency_code(value)


class RateCardResponse(BaseModel):
    """Full rate card for the seller.

    ``source`` distinguishes an operator-stored rate card ("stored") from
    the generic reference defaults returned when none has ever been set
    ("defaults") — issue #69: the unset-state response used to return the
    same shape as a real stored card with no way to tell them apart.
    ``updated_at`` is ``None`` for the unset ("defaults") case; a stored
    card always carries the ISO timestamp of its last PUT.
    """

    entries: list[RateCardEntry]
    updated_at: Optional[str] = None
    source: str = "stored"


class DealPushRequest(BaseModel):
    """Request to push a deal to buyer(s)."""

    deal_id: str
    buyer_urls: list[str]  # Buyer deal receiving endpoints
    buyer_api_keys: Optional[list[str]] = None  # Optional per-buyer API keys
    # Deal data (if not already stored — allows ad-hoc push)
    deal_type: Optional[str] = None
    price: Optional[float] = None
    name: Optional[str] = None
    impressions: Optional[int] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None
    buyer_seat_ids: Optional[list[str]] = None


class SSPDealDistributeRequest(BaseModel):
    """Request to distribute a deal through configured SSPs."""

    deal_id: str
    deal_type: Optional[str] = "PMP"
    name: Optional[str] = None
    advertiser: Optional[str] = None
    cpm: Optional[float] = None
    buyer_seat_ids: Optional[list[str]] = None
    account_id: Optional[int] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    targeting: Optional[dict[str, Any] | list[dict[str, Any]]] = None
    # Routing hint — if set, routes to this SSP. Otherwise uses routing rules.
    ssp_name: Optional[str] = None
    inventory_type: Optional[str] = None  # for routing: ctv, display, video, etc.


class CuratorRegistrationRequest(BaseModel):
    """Request to register a new curator."""

    curator_id: str
    name: str
    domain: str
    curator_type: str = "full_service"  # audience, content, package, optimization, full_service
    description: Optional[str] = None
    fee_type: str = "percent"  # cpm_flat, percent, fixed, none
    fee_value: float = 0.0
    contact_email: Optional[str] = None
    api_key: Optional[str] = None
    audience_segments: list[str] = []
    content_categories: list[str] = []
    supported_deal_types: list[str] = ["pmp", "preferred", "pg"]


class CuratedDealRequest(BaseModel):
    """Request to create a curated deal."""

    curator_id: str
    deal_type: str = "PMP"
    product_id: Optional[str] = None
    max_cpm: Optional[float] = None  # Buyer's max CPM (curator fee included)
    impressions: Optional[int] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None
    buyer_seat_ids: list[str] = []
    # Curator targeting overlay
    audience_segments: list[str] = []
    content_categories: list[str] = []


class DealMigrationRequest(BaseModel):
    """Request to migrate (replace) an existing deal."""

    old_deal_id: str
    # New deal params
    deal_type: Optional[str] = None  # PG, PD, PA — defaults to old deal's type
    product_id: Optional[str] = None  # defaults to old deal's product
    max_cpm: Optional[float] = None
    impressions: Optional[int] = None
    flight_start: Optional[str] = None
    flight_end: Optional[str] = None
    buyer_seat_ids: Optional[list[str]] = None
    reason: Optional[str] = None  # Why migrating (e.g., "better supply path")
    buyer_identity: Optional[QuoteBuyerIdentityModel] = None


class DealDeprecationRequest(BaseModel):
    """Request to deprecate a deal."""

    reason: str
    replacement_deal_id: Optional[str] = None  # If replaced by another deal


class DealCancellationRequest(BaseModel):
    """Buyer or operator request to cancel all or part of a booked deal."""

    cancel_pct: float = Field(gt=0, le=1, strict=True)  # 1.0 = full cancellation
    reason: str = Field(min_length=1, max_length=1000)
    effective_date: Optional[str] = None  # ISO date; defaults to today (UTC)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason must not be blank")
        return value.strip()


class DealMakegoodRequest(BaseModel):
    """Buyer request for makegood inventory after an audience shortfall."""

    shortfall_grps: float = Field(gt=0, strict=True)
    original_daypart: DaypartName
    target_demo: str
    preferred_dayparts: Optional[list[DaypartName]] = None
    notes: Optional[str] = Field(default=None, max_length=1000)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=200)

    @field_validator("target_demo")
    @classmethod
    def _demo_code(cls, value: str) -> str:
        if not DEMO_PATTERN.match(value):
            raise ValueError("target_demo must be a demographic code such as A25-54, W18+ or HH")
        return value
