# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Deal Request Flow - Support deal creation for any buyer workflow.

This flow enables the seller agent to create deals via direct request:
- Human buyer or agency requests deal via chat/API
- Seller agent validates, prices, creates Deal ID
- Deal ID shared with buyer for DSP activation
- Full seller agent value for both agentic and traditional buyers

Compatible with traditional DSPs (TTD, Amazon DSP, DV360) and
agentic buyer workflows (Deal Library sub-agent).
"""

import re
import uuid
from datetime import datetime
from typing import Any, Optional

from crewai.flow.flow import Flow, listen, start

from ..config import get_settings
from ..models.buyer_identity import AccessTier, BuyerContext, BuyerIdentity
from ..models.core import DealType, PricingModel
from ..models.flow_state import (
    DealOutput,
    ExecutionStatus,
    PricingDecision,
    SellerFlowState,
)

_DEAL_TYPES = {
    "PG": DealType.PROGRAMMATIC_GUARANTEED,
    "PD": DealType.PREFERRED_DEAL,
    "PA": DealType.PRIVATE_AUCTION,
}

_DEAL_TYPE_LABELS = {
    DealType.PROGRAMMATIC_GUARANTEED: "Programmatic Guaranteed (PG)",
    DealType.PREFERRED_DEAL: "Preferred Deal (PD)",
    DealType.PRIVATE_AUCTION: "Private Auction (PA)",
}

_NUMBER = r"(\d+(?:[.,]\d+)*)"
_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "million": 1_000_000,
}


def _parse_request_text(text: str) -> dict[str, Any]:
    """Pull product type, deal type, volume and flight out of a chat request."""
    lower = text.lower()
    parsed: dict[str, Any] = {"product_type": "display", "deal_type": "PD", "impressions": None}

    if "linear" in lower or "broadcast" in lower:
        parsed["product_type"] = "linear_tv"
    elif (
        "ctv" in lower
        or "streaming" in lower
        or "connected tv" in lower
        or re.search(r"\btv\b", lower)
    ):
        parsed["product_type"] = "ctv"
    elif "video" in lower:
        parsed["product_type"] = "video"
    elif "mobile" in lower or re.search(r"\bapp\b", lower):
        parsed["product_type"] = "mobile_app"
    elif "native" in lower:
        parsed["product_type"] = "native"

    # "non-guaranteed" describes a preferred deal, not PG.
    guaranteed_text = re.sub(r"\bnon[-\s]?guaranteed\b", "", lower)
    if "guaranteed" in guaranteed_text or re.search(r"\bpg\b", lower):
        parsed["deal_type"] = "PG"
    elif "private auction" in lower or re.search(r"\bpa\b", lower):
        parsed["deal_type"] = "PA"

    volume = re.search(
        _NUMBER + r"\s*(k|thousand|mm|m|million)?\s*(?:impressions|imps|impr)\b", lower
    ) or re.search(
        # A bare "2m" is a volume; "$50k" or "50k budget" is money, not impressions.
        r"(?<![\d.,$])(?<!\$ )"
        + _NUMBER
        + r"\s*(k|thousand|mm|m|million)\b(?!\s*(?:usd|dollars?|budget|spend)\b)",
        lower,
    )
    if volume:
        value = float(volume.group(1).replace(",", ""))
        parsed["impressions"] = int(value * _MULTIPLIERS.get(volume.group(2) or "", 1))

    dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if dates:
        parsed["flight_start"] = dates[0]
    if len(dates) > 1:
        parsed["flight_end"] = dates[1]
    return parsed


def _match_product(products: dict[str, Any], text: str, parsed: dict[str, Any]) -> Any:
    """The catalog product a chat request means.

    A product named (or whose ID appears) in the text wins; otherwise the
    first catalog product of the requested inventory type.
    """
    lower = text.lower()
    named = [
        p
        for p in products.values()
        if (p.name and p.name.lower() in lower) or p.product_id.lower() in lower
    ]
    if named:
        return max(named, key=lambda p: len(p.name or ""))
    for product in products.values():
        inventory_type = getattr(product, "inventory_type", "")
        inventory_type = getattr(inventory_type, "value", inventory_type)
        if str(inventory_type).lower() == parsed["product_type"]:
            return product
    return None


def _fail(state: Any, message: str) -> None:
    """Record a user-facing failure on the flow state."""
    state.errors.append(message)
    state.response_text = message
    state.status = ExecutionStatus.FAILED


def _detail_message(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("error") or detail)
    return str(detail or exc)


class DealRequestState(SellerFlowState):
    """State for deal request flow."""

    # Request details (from human/chat)
    request_type: str = "deal_request"  # deal_request, inquiry, negotiation
    request_text: str = ""
    buyer_context: Optional[BuyerContext] = None

    # Parsed request
    parsed_request: dict[str, Any] = {}

    # Response
    response_text: str = ""
    deal_output: Optional[DealOutput] = None


class DealRequestFlow(Flow[DealRequestState]):
    """Flow for processing deal requests from buyers.

    Workflow:
    1. Receive request from buyer (via chat, API, agent)
    2. Parse and understand the request
    3. Validate buyer identity and access tier
    4. Apply tiered pricing
    5. Check availability
    6. Generate Deal ID
    7. Provide activation instructions for DSP

    The seller agent provides full value for any buyer workflow:
    - Automated pricing and validation
    - Deal ID generation
    - Clear activation instructions
    """

    def __init__(self) -> None:
        """Initialize the deal request flow."""
        super().__init__()
        self._settings = get_settings()

    @start()
    async def receive_request(self) -> None:
        """Receive and categorize the buyer's request."""
        self.state.flow_id = str(uuid.uuid4())
        self.state.flow_type = "deal_request"
        self.state.started_at = datetime.utcnow()
        self.state.status = ExecutionStatus.PROPOSAL_RECEIVED

        # Parse the natural language request
        request_lower = self.state.request_text.lower()

        if any(word in request_lower for word in ["deal", "create", "book", "buy"]):
            self.state.request_type = "deal_request"
        elif any(word in request_lower for word in ["price", "cost", "rate", "cpm"]):
            self.state.request_type = "inquiry"
        elif any(word in request_lower for word in ["counter", "negotiate", "lower"]):
            self.state.request_type = "negotiation"
        else:
            self.state.request_type = "inquiry"

    @listen(receive_request)
    async def validate_buyer(self) -> None:
        """Validate buyer identity and determine access tier."""
        if not self.state.buyer_context:
            # Create anonymous buyer context
            self.state.buyer_context = BuyerContext(
                identity=BuyerIdentity(),
                is_authenticated=False,
            )

        tier = self.state.buyer_context.effective_tier
        self.state.parsed_request["access_tier"] = tier.value

        # Check if buyer can create deals
        if tier == AccessTier.PUBLIC and self.state.request_type == "deal_request":
            self.state.response_text = (
                "To create a deal, please authenticate with your agency or advertiser credentials. "
                "You can browse our catalog and pricing as a guest."
            )
            self.state.status = ExecutionStatus.FAILED
            return

    @listen(validate_buyer)
    async def parse_deal_requirements(self) -> None:
        """Parse the request and resolve it to a real catalog product."""
        if self.state.status == ExecutionStatus.FAILED:
            return

        if self.state.request_type not in ["deal_request", "inquiry"]:
            return

        if self.state.request_type == "deal_request":
            self.state.status = ExecutionStatus.EVALUATING

        parsed = _parse_request_text(self.state.request_text)

        from ..services import catalog_service

        catalog = await catalog_service.get_static_product_catalog()
        product = _match_product(catalog.get("products", {}), self.state.request_text, parsed)
        if product is None:
            _fail(
                self.state,
                f"No {parsed['product_type'].replace('_', ' ')} product is available in the "
                "catalog. Ask about our inventory to see what we sell.",
            )
            return
        parsed["product_id"] = product.product_id
        parsed["product_name"] = product.name

        self.state.parsed_request.update(parsed)

    @listen(parse_deal_requirements)
    async def apply_tiered_pricing(self) -> None:
        """Price the matched product with the seller's real pricing engine.

        Same source as REST ``/pricing`` and quotes: the operator rate card
        or the product's catalog CPM, tier and volume discounts applied.
        """
        if self.state.status == ExecutionStatus.FAILED:
            return

        if self.state.request_type not in ["deal_request", "inquiry"]:
            return

        from fastapi import HTTPException

        from ..services import catalog_service, quote_service

        product_id = self.state.parsed_request["product_id"]
        catalog = await catalog_service.get_static_product_catalog()
        product = catalog["products"][product_id]
        tier = AccessTier(self.state.parsed_request.get("access_tier", "public"))
        try:
            pricing = await quote_service.get_pricing(
                product_id,
                product,
                self.state.buyer_context,
                volume=self.state.parsed_request.get("impressions") or 0,
            )
        except HTTPException as exc:
            _fail(self.state, f"Pricing isn't available for {product.name}: {_detail_message(exc)}")
            return

        self.state.pricing_decisions[product_id] = PricingDecision(
            product_id=product_id,
            deal_type=_DEAL_TYPES[self.state.parsed_request.get("deal_type", "PD")],
            buyer_tier=tier.value,
            base_price=pricing["base_price"],
            tier_discount=pricing.get("tier_discount", 0.0),
            volume_discount=pricing.get("volume_discount", 0.0),
            final_price=pricing["final_price"],
            currency=pricing.get("currency", "USD"),
            rationale=pricing.get("rationale", ""),
        )

    @listen(apply_tiered_pricing)
    async def create_deal_for_dsp(self) -> None:
        """Quote and book the deal through the seller's booking services.

        Uses the same ``quote_service.create_quote`` -> ``deal_service.book_deal``
        path as ``POST /api/v1/quotes`` + ``POST /api/v1/deals``, so the
        deal is stored, priced by the pricing engine, honours the requested
        volume and flight, and can be fetched by its Deal ID.
        """
        if self.state.status == ExecutionStatus.FAILED:
            return

        if self.state.request_type != "deal_request":
            return

        from types import SimpleNamespace

        from fastapi import HTTPException

        from ..services import catalog_service, deal_service, quote_service

        parsed = self.state.parsed_request
        try:
            catalog = await catalog_service.get_static_product_catalog()
            quote = await quote_service.create_quote(
                SimpleNamespace(
                    product_id=parsed["product_id"],
                    deal_type=parsed.get("deal_type", "PD"),
                    impressions=parsed.get("impressions"),
                    flight_start=parsed.get("flight_start"),
                    flight_end=parsed.get("flight_end"),
                    target_cpm=None,
                    buyer_identity=None,
                ),
                self.state.buyer_context,
                catalog,
            )
            deal = await deal_service.book_deal(
                SimpleNamespace(
                    quote_id=quote["quote_id"],
                    buyer_identity=None,
                    notes="Booked via seller chat",
                    audience_plan=None,
                )
            )
        except HTTPException as exc:
            _fail(self.state, f"The deal couldn't be created: {_detail_message(exc)}")
            return

        if deal.get("status") == "pending_approval" or "deal_id" not in deal:
            # The seller's approval gate held the booking: no Deal ID yet.
            parsed["quote_id"] = quote["quote_id"]
            parsed["approval_id"] = deal.get("approval_id")
            self.state.response_text = (
                f"This deal needs seller approval before a Deal ID is issued. "
                f"Quote `{quote['quote_id']}` is held"
                + (f" under approval `{deal['approval_id']}`" if deal.get("approval_id") else "")
                + ". Ask again once it has been approved."
            )
            self.state.status = ExecutionStatus.PENDING_APPROVAL
            return

        identity = self.state.buyer_context.identity
        self.state.deal_output = DealOutput(
            deal_id=deal["deal_id"],
            deal_type=_DEAL_TYPES[deal.get("deal_type", parsed.get("deal_type", "PD"))],
            proposal_id=f"quote:{quote['quote_id']}",
            product_id=deal["product"]["product_id"],
            price=deal["pricing"]["final_cpm"],
            pricing_model=PricingModel.CPM,
            currency=deal["pricing"].get("currency") or "USD",
            guaranteed_impressions=(
                deal["terms"].get("impressions") if deal["terms"].get("guaranteed") else None
            ),
            buyer_organization_id=(
                identity.agency_id or identity.advertiser_id or identity.seat_id or "buyer"
            ),
            seller_organization_id=self.state.seller_organization_id or "default-seller",
            flight_start=deal["terms"]["flight_start"],
            flight_end=deal["terms"]["flight_end"],
            activation_type="traditional_dsp",
            dsp_compatible=True,
        )
        if self.state.deal_output.deal_type == DealType.PRIVATE_AUCTION:
            self.state.deal_output.floor_price = self.state.deal_output.price
        self.state.parsed_request["booked_impressions"] = deal["terms"].get("impressions")
        self.state.parsed_request["quote_id"] = quote["quote_id"]

        self.state.deals[deal["deal_id"]] = self.state.deal_output
        self.state.status = ExecutionStatus.DEAL_CREATED

    @listen(create_deal_for_dsp)
    async def generate_response(self) -> None:
        """Generate human-readable response with activation instructions."""
        if self.state.request_type == "deal_request" and self.state.deal_output:
            deal = self.state.deal_output

            parsed = self.state.parsed_request
            impressions = parsed.get("booked_impressions")
            volume = f"{impressions:,} impressions" if impressions else "open volume"

            self.state.response_text = f"""
**Deal Created**

**Deal ID**: `{deal.deal_id}`
**Deal Type**: {_DEAL_TYPE_LABELS.get(deal.deal_type, deal.deal_type.value)}
**Product**: {parsed.get("product_name", deal.product_id)} (`{deal.product_id}`)
**Price**: ${deal.price:.2f} CPM ({deal.currency})
**Volume**: {volume}
**Flight**: {deal.flight_start} to {deal.flight_end}

**Activation Instructions**:

1. **The Trade Desk**:
   - Go to Inventory > Private Marketplace
   - Enter Deal ID: `{deal.deal_id}`

2. **Amazon DSP**:
   - Navigate to Supply > Deals
   - Add Deal ID: `{deal.deal_id}`

3. **DV360**:
   - Go to Inventory > My Inventory > Deals
   - Enter Deal ID: `{deal.deal_id}`

**Important**: The budget is controlled in your DSP. This deal provides access and pricing only.

Need help? Contact your account manager or reply to this message.
"""
        elif self.state.request_type == "inquiry" and self.state.status != ExecutionStatus.FAILED:
            product_id = self.state.parsed_request.get("product_id", "")
            pricing = self.state.pricing_decisions.get(product_id)

            if pricing:
                product_name = self.state.parsed_request.get("product_name", product_id)
                self.state.response_text = f"""
**Pricing Information**

**Product**: {product_name} (`{product_id}`)
**Your Rate**: ${pricing.final_price:.2f} CPM
**Pricing Tier**: {pricing.buyer_tier.title()}

{pricing.rationale}

Ready to create a deal? Just let me know and I'll generate a Deal ID for you.
"""
            else:
                self.state.response_text = "Please specify what inventory you're interested in."

        self.state.completed_at = datetime.utcnow()
        if self.state.status not in (ExecutionStatus.FAILED, ExecutionStatus.PENDING_APPROVAL):
            self.state.status = ExecutionStatus.COMPLETED

    def process_request(
        self,
        request_text: str,
        buyer_context: Optional[BuyerContext] = None,
        seller_organization_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Process a request from a buyer.

        Args:
            request_text: Natural language request
            buyer_context: Buyer identity context
            seller_organization_id: Seller organization ID

        Returns:
            Response with deal info or inquiry response
        """
        self.state.request_text = request_text
        self.state.buyer_context = buyer_context
        self.state.seller_organization_id = (
            seller_organization_id or self._settings.seller_organization_id or ""
        )

        # Run the flow
        self.kickoff()

        return {
            "request_type": self.state.request_type,
            "response": self.state.response_text,
            "deal": self.state.deal_output.model_dump() if self.state.deal_output else None,
            "status": self.state.status.value,
            "errors": self.state.errors,
        }


# Backward-compatibility aliases
NonAgenticState = DealRequestState
NonAgenticDSPFlow = DealRequestFlow
