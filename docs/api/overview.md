# API Overview

The Ad Seller System API exposes **87 endpoints** across **25 tags**. All endpoints are served from a single FastAPI application. The complete auto-generated route inventory is in the [REST Endpoints reference](../reference/endpoints.md).

**Base URL:** `http://localhost:8000`
**OpenAPI docs:** `http://localhost:8000/docs`

---

## Core

| Method | Path | Summary |
|--------|------|---------|
| GET | `/` | API root |
| GET | `/health` | Health check endpoint |

## Products

| Method | Path | Summary |
|--------|------|---------|
| GET | `/products` | List all products in the catalog |
| POST | `/products/avails` | OpenDirect availability check for a product (shared `iab_agentic_primitives.protocol` avails contract). Availability is derived from the catalog (`requestedImpressions`, else budget-derived at the product CPM, else `minimum_impressions`; capped by `maximum_impressions` when set); unpriceable products are a 422, `deliveryConfidence` is omitted (no forecast data source), and `guaranteedImpressions` appears only for PG-capable products — nothing is fabricated, nothing is null-padded |
| GET | `/products/{product_id}` | Get a specific product |

## Pricing

| Method | Path | Summary |
|--------|------|---------|
| POST | `/pricing` | Get pricing for a product based on buyer context |

## Proposals

| Method | Path | Summary |
|--------|------|---------|
| POST | `/proposals` | Submit a proposal for review |

`pricing_verified` on the response is quote-anchored: it requires a quote
previously issued for the same buyer and product. Proposing without a prior
quote returns `pricing_verified: false` by design. See
[Price Verification](../guides/pricing-rules.md#price-verification-quote-anchored).

## Deals

| Method | Path | Summary |
|--------|------|---------|
| POST | `/deals` | Generate a deal from an accepted proposal |

## Discovery

| Method | Path | Summary |
|--------|------|---------|
| POST | `/discovery` | Process a discovery query about inventory |

## Events

| Method | Path | Summary |
|--------|------|---------|
| GET | `/events` | List events, optionally filtered by flow_id, event_type, or session_id |
| GET | `/events/{event_id}` | Get a specific event by ID |

## Approvals

| Method | Path | Summary |
|--------|------|---------|
| GET | `/approvals` | List all pending approval requests |
| GET | `/approvals/{approval_id}` | Get a specific approval request and its response |
| POST | `/approvals/{approval_id}/decide` | Submit a human decision for a pending approval |
| POST | `/approvals/{approval_id}/resume` | Resume a flow after an approval decision has been submitted |
| POST | `/approvals/{approval_id}/release` | Release a consumed SSP approval whose create never finished (operator only) |

## Sessions

| Method | Path | Summary |
|--------|------|---------|
| POST | `/sessions` | Create a new buyer conversation session |
| GET | `/sessions` | List your own sessions (API key required); operators see all and can filter by buyer |
| GET | `/sessions/{session_id}` | Get session details and conversation history |
| POST | `/sessions/{session_id}/messages` | Send a message within a session and get a response |
| POST | `/sessions/{session_id}/close` | Close a session |

## Negotiation

| Method | Path | Summary |
|--------|------|---------|
| POST | `/proposals/{proposal_id}/counter` | Submit a counter-offer in an ongoing negotiation |
| GET | `/proposals/{proposal_id}/negotiation` | Get full negotiation history for a proposal |

## Media Kit

| Method | Path | Summary |
|--------|------|---------|
| GET | `/media-kit` | Public media kit catalog overview |
| GET | `/media-kit/packages` | List packages with public view (price ranges, no exact pricing) |
| GET | `/media-kit/packages/{package_id}` | Get a single package with public view |
| POST | `/media-kit/search` | Search packages by keyword |

## Packages

Package reads are public / tier-gated; mutations require an operator credential.

| Method | Path | Summary |
|--------|------|---------|
| GET | `/packages` | List packages with tier-gated view |
| GET | `/packages/{package_id}` | Get a single package with tier-gated view |
| POST | `/packages` | Create a curated package (Layer 2; operator auth required) |
| PUT | `/packages/{package_id}` | Update an existing package (operator auth required) |
| DELETE | `/packages/{package_id}` | Archive a package (soft delete; operator auth required) |
| POST | `/packages/assemble` | Assemble a dynamic package (Layer 3; operator auth required) |
| POST | `/packages/sync` | Trigger ad server inventory sync (Layer 1; operator auth required) |

## Authentication

All `/auth/api-keys*` routes require an **operator** credential. Bootstrap the first operator key with `ad-seller create-operator-key` (see [Authentication](authentication.md)).

| Method | Path | Summary |
|--------|------|---------|
| POST | `/auth/api-keys` | Create a new **buyer** API key (operator auth required) |
| POST | `/auth/api-keys/operator` | Create a new **operator** API key (operator auth required) |
| GET | `/auth/api-keys` | List all API keys (metadata only, no secrets) |
| GET | `/auth/api-keys/{key_id}` | Get details for a specific API key |
| DELETE | `/auth/api-keys/{key_id}` | Revoke an API key |

## Agent Registry

Registry reads are public; mutations require an operator credential.

| Method | Path | Summary |
|--------|------|---------|
| GET | `/.well-known/agent.json` | Serve this seller agent's card for A2A discovery |
| GET | `/registry/agents` | List agents in the local registry |
| GET | `/registry/agents/{agent_id}` | Get details for a specific registered agent |
| POST | `/registry/agents/discover` | Discover an agent by URL (operator auth required) |
| PUT | `/registry/agents/{agent_id}/trust` | Update an agent's trust status (operator auth required) |
| DELETE | `/registry/agents/{agent_id}` | Remove an agent from the local registry (operator auth required) |

## Quotes

| Method | Path | Summary |
|--------|------|---------|
| POST | `/api/v1/quotes` | Request a non-binding price quote from the seller |
| GET | `/api/v1/quotes/{quote_id}` | Retrieve a previously issued quote |

## Deal Booking

| Method | Path | Summary |
|--------|------|---------|
| POST | `/api/v1/deals` | Book a deal from a previously issued quote |
| GET | `/api/v1/deals` | List stored deals (operator; optional wire-status filter) |
| GET | `/api/v1/deals/{deal_id}` | Get the current status of a deal |
| POST | `/api/v1/deals/{deal_id}/migrate` | Replace a deal, keeping lineage (operator only: no key 401, buyer key 403). The agreed price carries over when product, deal type and impressions are unchanged and it clears the product floor; otherwise the replacement is re-priced at the caller's verified tier, which for the operator is the public list price. A curated deal is re-priced as it was created, base price plus the curator's fee. `max_cpm` is only a cap (422 `below_floor_price`) |
| POST | `/api/v1/deals/{deal_id}/cancel` | Cancel all or part of a deal (booking buyer or operator) |
| POST | `/api/v1/deals/{deal_id}/makegoods` | Request makegood inventory (booking buyer or operator) |
| GET | `/api/v1/deals/{deal_id}/makegoods` | List a deal's makegood requests (booking buyer or operator) |

### Cancellation and makegoods

Only the buyer that booked a deal, or the seller's operator, can cancel it or request makegoods. The booking buyer is recorded on the deal, as the full identity of the API key it booked with (agency, advertiser and seat), when the deal is booked from a quote or a template. Two agencies buying for the same advertiser are therefore different buyers, while another key with the same identity is the same buyer. A deal with no recorded buyer (curated deals, and deals booked before the buyer was recorded) can only be changed by the operator. Anyone else gets 403 `buyer_mismatch`; no key gets 401, checked before the deal is looked up.

The buyer is matched on its exact identity, so keep the same agency, advertiser and seat when rotating a buyer's key: a key that adds or drops a seat, or carries only the agency, is a different buyer and can't change earlier deals. Deals booked before this release record no buyer, so only the operator can cancel them or request makegoods on them. A deal replaced by migration keeps its buyer, so the booking buyer can still cancel the replacement. A `cancel` operation in `POST /api/v1/deals/bulk` (or the MCP `bulk_deal_operations` tool) works only for the operator; buyers cancel through `POST /api/v1/deals/{deal_id}/cancel`.

`POST /api/v1/deals/{deal_id}/cancel` takes `{"cancel_pct": 0-1, "reason": "...", "effective_date": "YYYY-MM-DD", "idempotency_key": "..."}` (the last two optional; `effective_date` defaults to today, UTC):

- `cancel_pct: 1.0` effective today sets the deal to `cancelled`, and the response reports `remaining_impressions: 0`. The deal's `terms.impressions` keeps the booked volume as the contract record; the cancellation record carries `impressions_before` and `impressions_after: 0`. With a later `effective_date` the deal stays live and its flight ends the day before.
- A smaller `cancel_pct` reduces the deal's remaining impressions by that share.
- A deal's `cancellation_window_days` notice period is enforced: an earlier `effective_date` gets 422 `cancellation_window`.
- A deal already closed (`deprecated`, `expired`, `completed`, `failed`) or whose flight has ended gets 409. Repeating a full cancellation returns the existing one; an `idempotency_key` makes any retry return the original result.

`POST /api/v1/deals/{deal_id}/makegoods` takes `{"shortfall_grps", "original_daypart", "target_demo", "preferred_dayparts", "notes", "idempotency_key"}` and returns 202 with the recorded request (`status: "pending_review"`) for the operator to act on. Replacement inventory is offered separately. Cancelled, deprecated, expired and failed deals get 409.

### OpenRTB `ext` on PG deals

A PG deal's OpenRTB parameters carry `ext: {"guaranteed": true, "impressions": N}`,
with `impressions` taken from the quote, proposal or pushed deal when it sets a count.
PD and PA deals have no `ext`.

Where `ext` appears:

| Output | `ext` |
|--------|-------|
| Stored deal record | Yes |
| `GET /api/v1/deals/export?format=generic` (and the MCP `export_deals` tool) | Yes |
| Legacy `POST /deals` response | Yes |
| `POST /api/v1/deals/from-template` response (and the MCP `create_deal_from_template` tool) | Yes |
| `POST /api/v1/deals/push` (IAB Deal object `openrtb_params`) | Yes |
| `POST /api/v1/deals` booking response | No |
| `GET /api/v1/deals` and `GET /api/v1/deals/{deal_id}` | No |

The last two use the shared `DealBookingResponse` from `iab-agentic-primitives`,
whose `OpenRTBParams` has no `ext` field, so `ext` is dropped there. The
guaranteed count is still on those responses as `deal.terms.impressions`.
Carrying `ext` there needs an `ext` field on the shared `OpenRTBParams`.

Deals booked from a template, and deals replaced by migration, store their
OpenRTB parameters and a `guaranteed` flag like quote-booked deals; a migrated
deal's parameters follow its new type, price, impressions and seats. Template
or migrated deals stored before that get parameters and `terms.guaranteed`
derived from their deal type and price on `GET /api/v1/deals/{deal_id}` and in
the generic export; the stored record is not rewritten.

## Orders

| Method | Path | Summary |
|--------|------|---------|
| POST | `/api/v1/orders` | Create a new order and persist its state machine |
| GET | `/api/v1/orders` | List orders, optionally filtered by status |
| GET | `/api/v1/orders/report` | Summary report across all orders |
| GET | `/api/v1/orders/{order_id}` | Get order current status and audit trail |
| GET | `/api/v1/orders/{order_id}/history` | Get the full transition history for an order |
| POST | `/api/v1/orders/{order_id}/transition` | Transition an order to a new state |

## Change Requests

| Method | Path | Summary |
|--------|------|---------|
| POST | `/api/v1/change-requests` | Submit a change request for an existing order |
| GET | `/api/v1/change-requests` | List change requests, optionally filtered by order or status |
| GET | `/api/v1/change-requests/{cr_id}` | Get a change request by ID |
| POST | `/api/v1/change-requests/{cr_id}/review` | Approve or reject a pending change request |
| POST | `/api/v1/change-requests/{cr_id}/apply` | Apply an approved change request to the order |

## Audit

| Method | Path | Summary |
|--------|------|---------|
| GET | `/api/v1/orders/{order_id}/audit` | Detailed audit log for an order with optional filters |
