# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Conversational chat interface for buyer interactions.

Enables natural language conversations with buyers for:
- Discovery and inquiry
- Deal negotiation
- Non-agentic DSP workflows
"""

from datetime import datetime, timedelta
from typing import Any, Optional

from ...flows import DealRequestFlow
from ...models.buyer_identity import AccessTier, BuyerContext, BuyerIdentity
from ...models.currency import format_price, format_price_range, seller_currency
from ...models.session import Session, SessionStatus


class ChatInterface:
    """Chat interface for conversational buyer interactions.

    Supports:
    - Natural language inventory queries
    - Pricing inquiries with tiered responses
    - Deal creation for non-agentic DSPs
    - Negotiation workflows
    - Persistent multi-turn sessions (when storage is provided)

    Example (stateless):
        chat = ChatInterface()
        response = chat.process_message(
            "What CTV inventory do you have available?",
            buyer_context=context,
        )

    Example (session-persistent):
        chat = ChatInterface(storage=storage)
        await chat.initialize()
        session = await chat.start_session(buyer_context=context)
        response = await chat.process_message_async(
            "What CTV inventory do you have?",
            session_id=session.session_id,
        )
    """

    def __init__(self, storage: Any = None) -> None:
        """Initialize the chat interface.

        Args:
            storage: Optional storage backend for session persistence.
                     When None, operates in stateless mode (backward compatible).
        """
        self._products: dict[str, Any] = {}
        self._conversation_history: list[dict[str, str]] = []
        self._buyer_context: Optional[BuyerContext] = None
        self._storage = storage
        self._current_session: Optional[Session] = None

    async def initialize(self) -> None:
        """Initialize products and resources.

        Reads the catalog from the single cached ``catalog_service`` source
        (the same one the REST layer uses) instead of running ProductSetupFlow
        per interface — EP-3.2 thin-adapter rewiring.
        """
        from ...services import catalog_service

        catalog = await catalog_service.get_static_product_catalog()
        self._products = catalog["products"]

    def set_buyer_context(self, context: BuyerContext) -> None:
        """Set the buyer context for the conversation.

        Args:
            context: Buyer identity and authentication context
        """
        self._buyer_context = context

    # =========================================================================
    # Session management
    # =========================================================================

    async def start_session(
        self,
        buyer_context: Optional[BuyerContext] = None,
        owner_key_id: Optional[str] = None,
    ) -> Session:
        """Create a new persistent session.

        Args:
            buyer_context: Buyer context for the session.
            owner_key_id: key_id of the API key opening the session, if any.

        Returns:
            The created Session.

        Raises:
            RuntimeError: If no storage backend is configured.
        """
        if not self._storage:
            raise RuntimeError("Storage backend required for session persistence")

        from ...config import get_settings

        settings = get_settings()

        session = Session(
            buyer_identity=buyer_context.identity if buyer_context else BuyerIdentity(),
            buyer_context=buyer_context,
            owner_key_id=owner_key_id,
            expires_at=datetime.utcnow() + timedelta(seconds=settings.session_ttl_seconds),
        )
        self._current_session = session
        self._buyer_context = buyer_context

        await self._save_session(session)

        # Index by buyer
        await self._storage.add_session_to_buyer_index(
            session.session_id, session.get_buyer_pricing_key()
        )

        # Emit event
        from ...events.helpers import emit_event
        from ...events.models import EventType

        await emit_event(
            event_type=EventType.SESSION_CREATED,
            session_id=session.session_id,
            payload={
                "buyer_pricing_key": session.get_buyer_pricing_key(),
                "expires_at": session.expires_at.isoformat() if session.expires_at else None,
            },
        )

        return session

    async def resume_session(self, session_id: str) -> Session:
        """Resume an existing session.

        Args:
            session_id: The session to resume.

        Returns:
            The loaded Session.

        Raises:
            RuntimeError: If no storage backend is configured.
            ValueError: If session is not found, expired, or closed.
        """
        if not self._storage:
            raise RuntimeError("Storage backend required for session persistence")

        data = await self._storage.get_session(session_id)
        if not data:
            raise ValueError(f"Session not found: {session_id}")

        session = Session(**data)

        if session.is_expired():
            session.status = SessionStatus.EXPIRED
            await self._save_session(session)
            raise ValueError(f"Session expired: {session_id}")

        if session.status == SessionStatus.CLOSED:
            raise ValueError(f"Session closed: {session_id}")

        # Restore in-memory state
        self._current_session = session
        self._buyer_context = session.buyer_context
        self._conversation_history = [
            {"role": m.role, "content": m.content} for m in session.messages
        ]

        # Emit event
        from ...events.helpers import emit_event
        from ...events.models import EventType

        await emit_event(
            event_type=EventType.SESSION_RESUMED,
            session_id=session.session_id,
            payload={"message_count": len(session.messages)},
        )

        return session

    async def close_session(self, session_id: Optional[str] = None) -> None:
        """Close a session.

        Args:
            session_id: Session to close. Uses current session if None.
        """
        sid = session_id or (self._current_session.session_id if self._current_session else None)
        if not sid or not self._storage:
            return

        data = await self._storage.get_session(sid)
        if data:
            session = Session(**data)
            session.status = SessionStatus.CLOSED
            session.closed_at = datetime.utcnow()
            await self._save_session(session)

            from ...events.helpers import emit_event
            from ...events.models import EventType

            await emit_event(
                event_type=EventType.SESSION_CLOSED,
                session_id=sid,
                payload={"total_messages": len(session.messages)},
            )

        if self._current_session and self._current_session.session_id == sid:
            self._current_session = None

    async def _save_session(self, session: Session) -> None:
        """Persist a session to storage with TTL."""
        if not self._storage:
            return

        from ...config import get_settings

        settings = get_settings()

        await self._storage.set_session(
            session.session_id,
            session.model_dump(mode="json"),
            ttl=settings.session_ttl_seconds,
        )

    # =========================================================================
    # Message processing
    # =========================================================================

    def process_message(
        self,
        message: str,
        buyer_context: Optional[BuyerContext] = None,
    ) -> dict[str, Any]:
        """Process a chat message from a buyer.

        Args:
            message: The buyer's message
            buyer_context: Optional buyer context (uses session context if not provided)

        Returns:
            Response dict with text and any structured data
        """
        context = buyer_context or self._buyer_context or self._default_context()

        # Add to conversation history
        self._conversation_history.append(
            {
                "role": "user",
                "content": message,
            }
        )

        # Determine message intent
        message_lower = message.lower()
        response: dict[str, Any]

        if self._is_deal_request(message_lower):
            response = self._handle_deal_request(message, context)
        elif self._is_counter_offer(message_lower):
            response = self._handle_counter_offer(message, context)
        elif self._is_pricing_inquiry(message_lower):
            response = self._handle_pricing_inquiry(message, context)
        elif self._is_availability_inquiry(message_lower):
            response = self._handle_availability_inquiry(message, context)
        else:
            response = self._handle_general_inquiry(message, context)

        # Add response to history
        self._conversation_history.append(
            {
                "role": "assistant",
                "content": response.get("text", ""),
            }
        )

        return response

    async def process_message_async(
        self,
        message: str,
        buyer_context: Optional[BuyerContext] = None,
        session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Process a chat message, optionally within a persistent session.

        Args:
            message: The buyer's message.
            buyer_context: Optional buyer context.
            session_id: Optional session ID for persistence.

        Returns:
            Response dict with text and structured data.
        """
        # Load session if specified
        if session_id and self._storage:
            if not self._current_session or self._current_session.session_id != session_id:
                await self.resume_session(session_id)

        # Delegate to existing synchronous logic
        response = self.process_message(message, buyer_context=buyer_context)

        # Persist to session if active
        if self._current_session and self._storage:
            self._current_session.add_message(
                role="user",
                content=message,
                message_type=response.get("type"),
            )
            self._current_session.add_message(
                role="assistant",
                content=response.get("text", ""),
                message_type=response.get("type"),
            )

            # Update negotiation state based on response type
            resp_type = response.get("type")
            if resp_type == "pricing":
                self._current_session.negotiation.stage = "pricing"
                self._current_session.negotiation.last_intent = "pricing_inquiry"
            elif resp_type == "availability":
                self._current_session.negotiation.last_intent = "availability_inquiry"
            elif resp_type == "deal":
                self._current_session.negotiation.stage = "deal"
                self._current_session.negotiation.last_intent = "deal_request"
                deal_id = response.get("deal", {}).get("deal_id") if response.get("deal") else None
                if deal_id:
                    self._current_session.negotiation.active_deal_ids.append(deal_id)
            elif resp_type == "negotiation":
                self._current_session.negotiation.stage = "negotiation"
                self._current_session.negotiation.last_intent = "counter_offer"
                neg_data = response.get("negotiation")
                if neg_data:
                    self._current_session.negotiation.negotiation_id = neg_data.get(
                        "negotiation_id"
                    )
                    self._current_session.negotiation.counter_round = neg_data.get(
                        "round_number", 0
                    )
                    self._current_session.negotiation.last_counter_result = neg_data

            await self._save_session(self._current_session)

        return response

    # =========================================================================
    # Intent detection and handlers (unchanged)
    # =========================================================================

    def _default_context(self) -> BuyerContext:
        """Create default anonymous buyer context."""
        return BuyerContext(
            identity=BuyerIdentity(),
            is_authenticated=False,
        )

    def _is_deal_request(self, message: str) -> bool:
        """Check if message is a deal creation request."""
        deal_keywords = [
            "create a deal",
            "create deal",
            "book",
            "buy inventory",
            "want to buy",
            "make a deal",
        ]
        return any(keyword in message for keyword in deal_keywords)

    def _is_pricing_inquiry(self, message: str) -> bool:
        """Check if message is a pricing inquiry."""
        pricing_keywords = ["price", "cost", "cpm", "rate", "how much"]
        return any(keyword in message for keyword in pricing_keywords)

    def _is_counter_offer(self, message: str) -> bool:
        """Check if message is a counter-offer or negotiation attempt."""
        counter_keywords = [
            "counter",
            "lower",
            "negotiate",
            "how about",
            "would you accept",
            "can you do",
            "what about",
            "best price",
            "too high",
            "too expensive",
        ]
        return any(keyword in message for keyword in counter_keywords)

    def _is_availability_inquiry(self, message: str) -> bool:
        """Check if message is an availability inquiry."""
        avail_keywords = ["available", "inventory", "impressions", "capacity", "product", "catalog"]
        return any(keyword in message for keyword in avail_keywords)

    def _handle_deal_request(
        self,
        message: str,
        context: BuyerContext,
    ) -> dict[str, Any]:
        """Handle a deal creation request."""
        flow = DealRequestFlow()
        result = flow.process_request(
            request_text=message,
            buyer_context=context,
        )

        return {
            "text": result["response"],
            "type": "deal",
            "deal": result.get("deal"),
            "status": result["status"],
        }

    def _handle_counter_offer(
        self,
        message: str,
        context: BuyerContext,
    ) -> dict[str, Any]:
        """Handle a counter-offer or negotiation request."""
        buyer_price = self._extract_price(message)

        if buyer_price is None:
            return {
                "text": (
                    "I'd be happy to negotiate! "
                    "Please include the price you'd like to offer "
                    f'(e.g., "How about {format_price(25, seller_currency(), 0)} CPM?").'
                ),
                "type": "negotiation",
            }

        # NegotiationEngine wiring is owned by the service layer (single source)
        # so chat, REST, and MCP all negotiate identically — EP-3.2.
        from ...services import negotiation_service

        neg_engine = negotiation_service.build_negotiation_engine()

        # Try to resume existing negotiation from session
        history = None
        if (
            self._current_session
            and self._current_session.negotiation.negotiation_id
            and self._storage
        ):
            import asyncio

            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    # We're in a sync context called from process_message
                    # Use the cached last_counter_result to reconstruct
                    pass
            except RuntimeError:
                pass

        # Start a new negotiation if none active
        if history is None:
            # Use the first discussed product, or default to first CTV product
            product_ids = (
                self._current_session.negotiation.product_ids_discussed
                if self._current_session
                else []
            )
            if product_ids:
                product_id = product_ids[0]
            else:
                # Pick the first CTV product if available, otherwise first product
                ctv_id = next(
                    (
                        pid
                        for pid, p in self._products.items()
                        if getattr(p, "inventory_type", "") == "ctv"
                    ),
                    None,
                )
                product_id = ctv_id or next(iter(self._products), "display")

            # Get product price info
            product = self._products.get(product_id)
            base_price = getattr(product, "base_cpm", 35.0) if product else 35.0
            floor_price = getattr(product, "floor_cpm", 10.0) if product else 10.0

            history = neg_engine.start_negotiation(
                proposal_id=f"chat-{id(self)}",
                product_id=product_id,
                buyer_context=context,
                base_price=base_price,
                floor_price=floor_price,
            )

        round_result = neg_engine.evaluate_buyer_offer(history, buyer_price, context)
        history = neg_engine.record_round(history, round_result)

        text = self._format_negotiation_response(round_result, history)

        return {
            "text": text,
            "type": "negotiation",
            "negotiation": {
                "negotiation_id": history.negotiation_id,
                "round_number": round_result.round_number,
                "action": round_result.action.value,
                "buyer_price": round_result.buyer_price,
                "seller_price": round_result.seller_price,
                "status": history.status,
            },
        }

    @staticmethod
    def _extract_price(message: str) -> Optional[float]:
        """Extract a price from a message string, in the seller currency."""
        import re

        # Match patterns like "$25", "$25.50", "25 CPM", "25.50 cpm"
        patterns = [
            r"\$(\d+(?:\.\d+)?)",  # $25 or $25.50
            r"(\d+(?:\.\d+)?)\s*(?:cpm|CPM)",  # 25 CPM
            r"(\d+(?:\.\d+)?)\s*(?:dollars?)",  # 25 dollars
            # "25 GBP": how this chat writes prices on a non-USD seller
            rf"(\d+(?:\.\d+)?)\s*(?i:{seller_currency()})\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, message)
            if match:
                return float(match.group(1))
        return None

    @staticmethod
    def _format_negotiation_response(
        round_result: Any,
        history: Any,
    ) -> str:
        """Format a negotiation round result as human-readable text.

        This text goes straight to the counterparty, so it is an outbound
        surface: ``history`` carries the seller's internal guardrails
        (``floor_price``, ``base_price``, ``strategy``, ``limits.max_rounds``)
        and none of them may be interpolated into what is returned here. The
        shared ``Negotiation`` primitive excludes those same four fields
        deliberately, for the same reason.
        """
        from ...models.negotiation import NegotiationAction

        currency = seller_currency()
        buyer_price = format_price(round_result.buyer_price, currency)
        seller_price = format_price(round_result.seller_price, currency)

        action = round_result.action
        if action == NegotiationAction.ACCEPT:
            return (
                f"**Deal!** We accept your offer of **{buyer_price} CPM**.\n\n"
                f"Would you like me to generate a Deal ID for DSP activation?"
            )
        elif action == NegotiationAction.REJECT:
            # Information disclosure fix: this branch used to state the
            # seller's floor outright -- "Our floor for this inventory is
            # $X CPM" -- formatted from history.floor_price, mid-negotiation,
            # to the counterparty. A buyer who knows the floor concedes
            # nothing above it, so the walk-away now discloses no number at
            # all. The engine's REJECT rationale is not interpolated either:
            # its max-rounds variant reads "Maximum N rounds reached", which
            # publishes the concession budget in prose.
            return (
                "I'm sorry, but we can't make that work for this inventory.\n\n"
                "We've gone as far as we can on price here. "
                "Would you like to explore other packages that might fit your budget?"
            )
        elif action == NegotiationAction.FINAL_OFFER:
            # buyer_rationale, never rationale: the internal rationale labels
            # the price as the floor and states the concession cap.
            return (
                f"Here's our **best and final offer**: **{seller_price} CPM**.\n\n"
                f"{round_result.buyer_rationale}\n\n"
                f"This is the lowest we can go. Would you like to accept?"
            )
        else:
            # COUNTER
            # buyer_rationale, never rationale: the internal rationale names
            # the strategy, the round budget and (below floor) the floor.
            rounds_left = history.limits.max_rounds - round_result.round_number
            return (
                f"We appreciate your offer of {buyer_price} CPM. "
                f"How about **{seller_price} CPM**?\n\n"
                f"{round_result.buyer_rationale}\n\n"
                f"{'We have room for further discussion.' if rounds_left > 1 else 'This is close to our limit.'}"
            )

    def _handle_pricing_inquiry(
        self,
        message: str,
        context: BuyerContext,
    ) -> dict[str, Any]:
        """Handle a pricing inquiry."""
        tier = context.effective_tier
        currency = seller_currency()

        # Build pricing response based on tier
        if tier == AccessTier.PUBLIC:
            text = f"""
Here are our typical pricing ranges:

| Inventory Type | Price Range |
|----------------|-------------|
| Display        | {format_price_range(10, 15, currency)} CPM  |
| Video          | {format_price_range(20, 30, currency)} CPM  |
| CTV            | {format_price_range(28, 42, currency)} CPM  |
| Mobile App     | {format_price_range(15, 22, currency)} CPM  |
| Native         | {format_price_range(8, 12, currency)} CPM   |

For exact pricing, please authenticate with your agency credentials.
"""
        else:
            discount = 10 if tier == AccessTier.AGENCY else 15
            text = f"""
As a {tier.value} tier buyer, you receive a {discount}% discount from our standard rates:

| Inventory Type | Your Rate |
|----------------|-----------|
| Display        | {format_price(12 * (1 - discount / 100), currency)} CPM |
| Video          | {format_price(25 * (1 - discount / 100), currency)} CPM |
| CTV            | {format_price(35 * (1 - discount / 100), currency)} CPM |
| Mobile App     | {format_price(18 * (1 - discount / 100), currency)} CPM |
| Native         | {format_price(10 * (1 - discount / 100), currency)} CPM |

Volume discounts are available for orders over 5M impressions.
Ready to create a deal? Just let me know!
"""

        return {
            "text": text.strip(),
            "type": "pricing",
            "tier": tier.value,
        }

    def _handle_availability_inquiry(
        self,
        message: str,
        context: BuyerContext,
    ) -> dict[str, Any]:
        """Handle an availability inquiry."""
        tier = context.effective_tier

        if tier == AccessTier.PUBLIC:
            text = """
We have inventory available across all channels:

- **Display**: High availability
- **Video**: Moderate availability
- **CTV**: Premium availability
- **Mobile App**: High availability
- **Native**: Moderate availability

For specific impression counts and dates, please authenticate.
"""
        else:
            text = """
Current inventory availability (next 30 days):

| Inventory Type | Available Impressions | Fill Rate |
|----------------|----------------------|-----------|
| Display        | 15M+                 | 72%       |
| Video          | 8M+                  | 85%       |
| CTV            | 5M+                  | 78%       |
| Mobile App     | 12M+                 | 68%       |
| Native         | 10M+                 | 75%       |

What inventory type and volume are you interested in?
"""

        return {
            "text": text.strip(),
            "type": "availability",
            "tier": tier.value,
        }

    def _handle_general_inquiry(
        self,
        message: str,
        context: BuyerContext,
    ) -> dict[str, Any]:
        """Handle a general inquiry."""
        text = """
I can help you with:

1. **Inventory Discovery** - Ask about available inventory types
2. **Pricing** - Get pricing for specific products or ranges
3. **Availability** - Check impression availability
4. **Deal Creation** - Create deals for DSP activation

What would you like to know?

Example questions:
- "What CTV inventory do you have?"
- "How much does video inventory cost?"
- "I want to create a deal for 5M display impressions"
"""

        return {
            "text": text.strip(),
            "type": "general",
        }

    def get_conversation_history(self) -> list[dict[str, str]]:
        """Get the conversation history."""
        return self._conversation_history.copy()

    def clear_history(self) -> None:
        """Clear the conversation history."""
        self._conversation_history = []
