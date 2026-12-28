# Change Requests

Change requests handle post-deal modifications to orders. Each request is validated against the current order state, assigned a severity level, and routed through the appropriate approval path.

## Severity Levels

Severity is auto-classified from the change type and the size of the change, measured against the deal's stored terms (never the requester's `old_value`):

| Severity | Approval | Description |
|----------|----------|-------------|
| `minor` | Auto-approved | Low-impact changes (e.g., creative swap, flight date shift of 3 days or less) |
| `material` | Human review required | Significant changes (e.g., impression adjustment, targeting change) |
| `critical` | Senior review required | High-impact changes (e.g., pricing change >20%, cancellation) |

### Default Severity by Change Type

| Change Type | Default Severity | Notes |
|-------------|-----------------|-------|
| `flight_dates` | `material` | Downgraded to `minor` only if every changed date moves 3 days or less |
| `impressions` | `material` | |
| `pricing` | `critical` | |
| `creative` | `minor` | Auto-approved |
| `targeting` | `material` | |
| `cancellation` | `critical` | |
| `other` | `material` | |

### Commercial fields

A deal's commercial terms can only change through a change request of the matching type:

| Change type | Fields it may change |
|---|---|
| `flight_dates` | `flight_start`, `flight_end` (`YYYY-MM-DD`; the flight can't end before it starts) |
| `impressions` | `impressions` (positive integer) |
| `pricing` | `final_cpm` (positive number, in the deal's currency) |

These fields are rejected under any other change type (HTTP 422 `field_not_allowed`), and a commercial change type rejects any other field. `creative`, `targeting` and `other` changes may carry any non-commercial field. `cancellation` takes no commercial diffs.

For commercial fields, `old_value` is optional. When omitted it is filled from the deal; when given it must equal the deal's current value, otherwise the request is refused with HTTP 409 `stale_change`, because the requester isn't looking at the current terms. Commercial keys in `proposed_values` must match the diffs (HTTP 422 `inconsistent_change`). An invalid value gets HTTP 422 `invalid_value` and no change request is created.

## Create a Change Request

**POST** `/api/v1/change-requests`

Requires an API key: the seller's operator, or the buyer that booked the order's deal (the same rule as `POST /api/v1/deals/{deal_id}/cancel`). No key → 401 `authentication_required`. Another buyer's key, or any buyer key on a deal with no recorded buyer (deals booked before buyers were recorded, and curated deals), → 403 `buyer_mismatch`, and no change request is created.

### Request Body

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `idempotency_key` | string | **Yes** | Requester-minted opaque key (UUID recommended). A replay with the same key and body returns the original change request instead of creating a second one; the same key reused with a different body is an `idempotency_conflict` (HTTP 409). Keys are scoped per order and caller, so another caller's key never returns your request. Required since [#64](https://github.com/IABTechLab/seller-agent/pull/64). |
| `order_id` | string | One of `order_id`, `deal_id` | The order to modify |
| `deal_id` | string | One of `order_id`, `deal_id` | The deal to modify; resolves to the deal's order. When both are sent they must belong together (`422 order_deal_mismatch`), and a deal with no order is `404 order_not_found` |
| `change_type` | string | Yes | One of: `flight_dates`, `impressions`, `pricing`, `creative`, `targeting`, `cancellation`, `other` |
| `diffs` | array | No | List of field-level changes: `{field, old_value, new_value}` |
| `proposed_values` | object | No | Key-value pairs of proposed new values. A `cancellation` may carry `effective_date` (`YYYY-MM-DD`); without it the cancellation takes effect the day it is applied |
| `reason` | string | No | Explanation for the change |
| `requested_by` | string | No | Who requested (default: `system`) |

A `flight_start` or `flight_end` diff is checked against the deal's current flight with the [flight date rules](quotes.md#flight-dates): the resulting window can't end before it starts or end in the past, and a changed start can't be in the past (an unchanged start of a running flight can). A window that ends before it starts fails with HTTP 422 `invalid_flight_window`; a date in the past fails with HTTP 422 `validation_failed` and the reason in `validation_errors`.

### Example: Shift Flight Dates (Minor --- Auto-Approved)

```bash
curl -X POST http://localhost:8000/api/v1/change-requests \
  -H "Content-Type: application/json" \
  -d '{
    "idempotency_key": "<idempotency_key>",
    "order_id": "ORD-A1B2C3D4E5F6",
    "change_type": "flight_dates",
    "diffs": [
      {"field": "flight_start", "old_value": "2026-04-01", "new_value": "2026-04-03"},
      {"field": "flight_end", "old_value": "2026-04-30", "new_value": "2026-05-02"}
    ],
    "reason": "Campaign launch delayed by 2 days",
    "requested_by": "agent:buyer-001"
  }'
```

Because the date shift is 2 days (within the 3-day threshold), this is classified as `minor` and auto-approved.

### Example: Modify Pricing (Critical --- Requires Review)

```bash
curl -X POST http://localhost:8000/api/v1/change-requests \
  -H "Content-Type: application/json" \
  -d '{
    "idempotency_key": "<idempotency_key>",
    "order_id": "ORD-A1B2C3D4E5F6",
    "change_type": "pricing",
    "diffs": [
      {"field": "final_cpm", "old_value": 10.00, "new_value": 8.50}
    ],
    "proposed_values": {"final_cpm": 8.50},
    "reason": "Buyer requested discount after volume commitment",
    "requested_by": "human:ops-jane"
  }'
```

Every pricing change is classified as `critical` and enters `pending_approval` status. `old_value` must equal the deal's current price. A new price below the deal's floor (the product's `floor_cpm`, never lower than the seller's global floor) is refused with HTTP 422 `below_floor_price` and no change request is created. The floor is checked again on apply.

### Validation Errors (422)

The system validates change requests against the current order state:

- Cannot modify orders in `completed`, `cancelled`, or `failed` status
- Cannot change a deal that has stopped trading (`cancelled`, `deprecated`, `expired`, `completed` or `failed`): HTTP 409 `deal_closed`, and no change request is created. A `proposed` deal past its `expires_at` counts as `expired` here (and is stored as such), as on `GET /api/v1/deals/{deal_id}`. A quote-booked deal is stored `proposed` with an `expires_at` 30 days after booking, so until quote bookings are recorded as booked (#170), a quote-booked deal more than 30 days old refuses change requests
- Cancellation is only allowed from active states (`draft`, `submitted`, `pending_approval`, `approved`, `in_progress`, `booked`)
- Impression changes must be positive integers

Failed validation returns HTTP 422 with the change request ID and error list.

## List Change Requests

**GET** `/api/v1/change-requests`

| Query Param | Type | Description |
|-------------|------|-------------|
| `order_id` | string | Filter by order |
| `status` | string | Filter by status |

```bash
curl "http://localhost:8000/api/v1/change-requests?order_id=ORD-A1B2C3D4E5F6&status=pending_approval"
```

## Get Change Request

**GET** `/api/v1/change-requests/{cr_id}`

```bash
curl http://localhost:8000/api/v1/change-requests/CR-A1B2C3D4E5F6
```

## Review a Change Request

**POST** `/api/v1/change-requests/{cr_id}/review`

Approve or reject a change request that is in `pending_approval` status. Requires an **operator** credential — the decision is the seller's, not the requesting buyer's (anonymous → 401, buyer key → 403).

### Request Body

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `decision` | string | Yes | `approve` or `reject` |
| `decided_by` | string | No | Reviewer identity (default: `system`) |
| `reason` | string | No | Reason for the decision |

```bash
curl -X POST http://localhost:8000/api/v1/change-requests/CR-A1B2C3D4E5F6/review \
  -H "Authorization: Bearer <operator_api_key>" \
  -H "Content-Type: application/json" \
  -d '{
    "decision": "approve",
    "decided_by": "human:ops-manager",
    "reason": "Approved per client relationship policy"
  }'
```

Returns **409** if the change request is not in `pending_approval` status.

## Apply a Change Request

**POST** `/api/v1/change-requests/{cr_id}/apply`

Applies an approved change request. Requires an **operator** credential (order mutation) — anonymous → 401, buyer key → 403.

- Commercial diffs are written to the **deal**, in whichever shape it stores them: `terms` and `pricing.final_cpm` for quote-booked deals, flat `flight_*`, `impressions` and `actual_price_cpm` for template and migrated deals. OpenRTB `bidfloor` follows a price change, and `ext.impressions` follows an impression change. The change is appended to the deal's `change_history`.
- A `cancellation` request cancels the whole deal the same way as `POST /api/v1/deals/{deal_id}/cancel` by the operator: on its `effective_date`, or the day it is applied, with the deal's notice window enforced. It records a cancellation on the deal and publishes `deal.cancelled`. An effective date after today shortens the flight to end the day before. A refused cancellation (for example HTTP 422 `cancellation_window` or `effective_date_in_past`) changes nothing and the request stays `approved`. A deal that is already cancelled is left as it is and the request is marked `applied`.
- A `pricing` request below the deal's current floor is refused with HTTP 422 `below_floor_price`, and the request stays `approved`.
- If the deal has stopped trading since the request was approved (cancelled, migrated, expired), the request is refused with HTTP 409 `deal_closed`, nothing changes and the request stays `approved`. A `cancellation` request on a cancelled deal is the exception above.
- If the deal no longer has the values the request was made against (for example, it was partly cancelled after approval), the request is refused with HTTP 409 `stale_change` and nothing changes.
- Proposed values and diffs are also recorded on the order's metadata, as before.
- The request is marked `applied` last. If an apply is interrupted after the deal was written, calling apply again finishes the order and the request without changing the deal a second time.

```bash
curl -X POST http://localhost:8000/api/v1/change-requests/CR-A1B2C3D4E5F6/apply \
  -H "Authorization: Bearer <operator_api_key>"
```

Returns **409** if the change request is not in `approved` status, or `deal_closed` / `stale_change` as above.

Response:

```json
{
  "change_request_id": "CR-A1B2C3D4E5F6",
  "status": "applied",
  "order_id": "ORD-A1B2C3D4E5F6",
  "deal_id": "DEMO-A1B2C3D4E5F6",
  "deal_changes": [
    {"field": "impressions", "old_value": 5000000, "new_value": 8000000}
  ]
}
```

## Change Request Lifecycle

See [Change Request Flow](../state-machines/change-request-flow.md) for the full state diagram.

1. **pending** --- Created, awaiting validation
2. **validating** --- Being validated against order state
3. **pending_approval** --- Material/critical changes awaiting human review
4. **approved** --- Approved (auto or manual), ready to apply
5. **rejected** --- Rejected by reviewer
6. **applied** --- Changes applied to the order
7. **failed** --- Validation failed
