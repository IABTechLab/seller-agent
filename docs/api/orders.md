# Orders

Orders track the execution lifecycle of a deal. Each order has a formal state machine with 12 states and 21 allowed transitions. See [Order Lifecycle](../state-machines/order-lifecycle.md) for the full state diagram.

## Orders Opened at Booking

Every booking path opens the deal's order: quote booking (`POST /api/v1/deals`), template booking, curated deals, bulk `create` and migration. The order is recorded as `draft → submitted → approved`, links the deal (`deal_id`) and the deal links it back (`order_id` on the stored deal). It stays `approved` until an ad server confirms the booking (`in_progress → syncing → booked`).

The quote booking response is the shared deal envelope, which has no order field, so a buyer finds its order with `GET /api/v1/orders?deal_id=<deal_id>`. Template booking and curated deals return `order_id` directly. A change request can also name the deal instead of the order.

When a deal stops trading, its order is cancelled: a full cancellation effective today (`POST /api/v1/deals/{deal_id}/cancel`, or bulk `cancel`), deprecation, migration (the replaced deal's order), and a booking that expires before it is activated all do this. A partial cancellation, or a full one with a later `effective_date`, leaves the order open while the deal still trades. An order the state machine can't cancel (`completed`, or confirmed by an ad server as `booked`) keeps its status and gets an entry in `notes` instead.

## Order Terms

`GET /api/v1/orders`, `GET /api/v1/orders/{order_id}` and `POST /api/v1/orders` return a `terms` object read from the order's deal, so the terms follow any change to the deal. It is `null` for an order without a deal.

`terms` carry the buyer's negotiated rate and budget, so they are returned **only to the seller's operator** (operator API key). For a buyer key or no key the `terms` field is left out, and so it is from the MCP `list_orders` and `create_order` tools. The booking buyer will see its own deals' terms once deal ownership (#185) is in place.

| Field | Description |
|-------|-------------|
| `deal_status` | Current status of the deal |
| `currency` | ISO 4217 currency of the deal |
| `budget` | Rate x quantity / 1000, or `null` when the deal has no impression goal |
| `start_date`, `end_date` | The deal's flight |
| `lines` | One line: `line_id`, `product_id`, `deal_type`, `pricing_model` (`cpm`), `rate`, `quantity`, `cost`, `start_date`, `end_date` |

```json
"terms": {
  "deal_status": "proposed",
  "currency": "USD",
  "budget": 141300.0,
  "start_date": "2026-04-01",
  "end_date": "2026-04-30",
  "lines": [
    {
      "line_id": "ORD-A1B2C3D4E5F6-L1",
      "product_id": "ctv-premium-sports",
      "deal_type": "PD",
      "pricing_model": "cpm",
      "rate": 28.26,
      "quantity": 5000000,
      "cost": 141300.0,
      "start_date": "2026-04-01",
      "end_date": "2026-04-30"
    }
  ]
}
```

## Create an Order

**POST** `/api/v1/orders`

Creates a new order in `draft` status and persists its state machine. A deal has one order: when `deal_id` names a deal that already has one (every booked deal does), that order is returned unchanged instead of a second one. An order created here for a deal without one is linked from the deal.

### Request Body

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `deal_id` | string | No | Associated deal ID |
| `quote_id` | string | No | Associated quote ID |
| `metadata` | object | No | Arbitrary key-value metadata |

```bash
curl -X POST http://localhost:8000/api/v1/orders \
  -H "Content-Type: application/json" \
  -d '{
    "deal_id": "DEMO-A1B2C3D4E5F6",
    "quote_id": "qt-a1b2c3d4e5f6",
    "metadata": {"campaign": "Q2 Brand Awareness"}
  }'
```

Response:

```json
{
  "order_id": "ORD-A1B2C3D4E5F6",
  "status": "draft",
  "audit_log": {"order_id": "ORD-A1B2C3D4E5F6", "transitions": []},
  "deal_id": "DEMO-A1B2C3D4E5F6",
  "quote_id": "qt-a1b2c3d4e5f6",
  "created_at": "2026-04-01T12:00:00Z",
  "metadata": {"campaign": "Q2 Brand Awareness"},
  "terms": {"currency": "USD", "budget": 141300.0, "lines": ["..."]}
}
```

## List Orders

**GET** `/api/v1/orders`

| Query Param | Type | Description |
|-------------|------|-------------|
| `status` | string | Filter by order status (e.g., `draft`, `approved`, `booked`) |
| `deal_id` | string | Only the order of this deal |

```bash
curl "http://localhost:8000/api/v1/orders?status=in_progress"
curl "http://localhost:8000/api/v1/orders?deal_id=DEMO-A1B2C3D4E5F6"
```

## Get Order

**GET** `/api/v1/orders/{order_id}`

Returns the current order state including status, audit log, deal/quote IDs, metadata, notes and the deal's `terms`.

```bash
curl http://localhost:8000/api/v1/orders/ORD-A1B2C3D4E5F6
```

## Transition an Order

**POST** `/api/v1/orders/{order_id}/transition`

Validates the transition against the state machine rules and records it in the audit log. Requires an **operator** credential — state transitions drive billing-relevant lifecycle (anonymous → 401, buyer key → 403).

### Request Body

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `to_status` | string | Yes | Target status (see [Order Lifecycle](../state-machines/order-lifecycle.md)) |
| `actor` | string | No | Who initiated: `system`, `human:<user_id>`, or `agent:<agent_id>` |
| `reason` | string | No | Why the transition happened |
| `metadata` | object | No | Additional context |

### Valid Statuses

`draft`, `submitted`, `pending_approval`, `approved`, `rejected`, `in_progress`, `syncing`, `completed`, `failed`, `cancelled`, `booked`, `unbooked`

```bash
curl -X POST http://localhost:8000/api/v1/orders/ORD-A1B2C3D4E5F6/transition \
  -H "Authorization: Bearer <operator_api_key>" \
  -H "Content-Type: application/json" \
  -d '{
    "to_status": "submitted",
    "actor": "agent:buyer-001",
    "reason": "Ready for review"
  }'
```

Response:

```json
{
  "order_id": "ORD-A1B2C3D4E5F6",
  "status": "submitted",
  "transition": {
    "transition_id": "...",
    "from_status": "draft",
    "to_status": "submitted",
    "timestamp": "2026-04-01T12:05:00",
    "actor": "agent:buyer-001",
    "reason": "Ready for review",
    "metadata": {}
  },
  "allowed_next": ["pending_approval", "approved", "cancelled", "failed"]
}
```

**Error (409)** --- Invalid transition:

```json
{
  "error": "invalid_transition",
  "message": "Cannot transition order ORD-... from draft to booked: no matching transition rule",
  "current_status": "draft",
  "allowed_transitions": ["submitted", "cancelled"]
}
```

## Get Transition History

**GET** `/api/v1/orders/{order_id}/history`

Returns the full ordered list of state transitions.

```bash
curl http://localhost:8000/api/v1/orders/ORD-A1B2C3D4E5F6/history
```

Response:

```json
{
  "order_id": "ORD-A1B2C3D4E5F6",
  "current_status": "approved",
  "transitions": [
    {"from_status": "draft", "to_status": "submitted", "actor": "agent:buyer-001", "...": "..."},
    {"from_status": "submitted", "to_status": "approved", "actor": "human:ops-jane", "...": "..."}
  ],
  "transition_count": 2
}
```

## Get Order Audit

**GET** `/api/v1/orders/{order_id}/audit`

Detailed audit log including transitions and associated change requests. Supports filters:

| Query Param | Type | Description |
|-------------|------|-------------|
| `actor` | string | Filter by actor (exact or prefix match) |
| `from_date` | string | ISO date, transitions on or after |
| `to_date` | string | ISO date, transitions on or before |

```bash
curl "http://localhost:8000/api/v1/orders/ORD-A1B2C3D4E5F6/audit?actor=human&from_date=2026-04-01"
```

## Orders Report

**GET** `/api/v1/orders/report`

Aggregate statistics across all orders.

| Query Param | Type | Description |
|-------------|------|-------------|
| `from_date` | string | ISO date, filter orders created on or after |
| `to_date` | string | ISO date, filter orders created on or before |

```bash
curl http://localhost:8000/api/v1/orders/report
```

Response:

```json
{
  "total_orders": 42,
  "status_counts": {"draft": 5, "booked": 20, "completed": 15, "cancelled": 2},
  "total_transitions": 168,
  "avg_transitions_per_order": 4.0,
  "actor_type_counts": {"system": 100, "human": 50, "agent": 18},
  "change_requests": {
    "total": 12,
    "by_status": {"applied": 8, "rejected": 2, "pending_approval": 2}
  }
}
```
