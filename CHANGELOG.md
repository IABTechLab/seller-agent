# Changelog

All notable changes to the IAB Tech Lab Seller Agent are documented here.

## [Unreleased]

### Added

- `POST /api/v1/deals/{deal_id}/cancel`, `POST /api/v1/deals/{deal_id}/makegoods`
  and `GET /api/v1/deals/{deal_id}/makegoods`, for the booking buyer or the
  operator. The booking buyer is recorded on the deal as the full identity of
  its API key (agency, advertiser and seat) and is kept when the deal is
  migrated. Deals booked before this release record no buyer, so only the
  operator can cancel them or request makegoods; keep a buyer's agency,
  advertiser and seat unchanged when rotating its key.

- MCP `create_order` tool (AI-11), mirroring `POST /api/v1/orders`. An
  MCP-only flow could previously book and distribute a deal but had no
  tool to turn it into an order, dead-ending at "distributed." `metadata`
  is now rejected with `invalid_metadata` when the parsed JSON isn't an
  object (matching REST, which types it `Optional[dict]`) — a bare
  string or array previously parsed fine and was stored as-is, only
  surfacing later as an uncaught `AttributeError` in
  `apply_change_request`'s `order_meta.update(proposed)`, a 500 with no
  way to repair the order.
- `GET /api/v1/deals` lists stored deals (operator key; optional
  wire-status filter; unserializable rows reported in `skipped`), and
  `GET /api/v1/deals/export` now reads stored deals instead of an index
  nothing wrote.
- `deal.created` is now published from every booking path (quote,
  template, curated, bulk, migration) with a `source` field; the event
  is audit-class, so a bus failure falls back to the audit log and the
  booking still succeeds.

### Changed

- Flight dates are validated on every booking path (#178). A flight date is a
  `YYYY-MM-DD` date or a date-time at midnight; a time of day is rejected. The
  start and end may be no earlier than yesterday (UTC), the end must be on or
  after the start, and there is no maximum length. A migrated deal that keeps a
  running flight may keep its past start, but not a past end.
  - `POST /api/v1/quotes` and the MCP `request_quote` tool, template, curated
    and migrate bookings (REST and MCP) return 400 with `invalid_flight_dates`,
    `flight_start_in_past`, `flight_end_before_start` or `flight_end_in_past`
    for a window that breaks these rules. Previously a past or inverted window
    was booked. On `POST /api/v1/quotes` a value that isn't a date, or has a
    time of day, is still rejected by request validation with 422.
  - A change request that moves a flight into the past gets 422
    `validation_failed`; one that inverts it gets 422 `invalid_flight_window`.
  - A proposal with such a window fails when it is received, before pricing
    or deal generation.
- The seller publishes its configured identity in its supply chain, never a
  placeholder (#180). **Upgrade note:**
  - `SELLER_DOMAIN` (the selling system's canonical domain, the schain `asi`)
    and `SELLER_TYPE` (`PUBLISHER`, `INTERMEDIARY` or `BOTH`) are new and
    optional. An invalid value for either stops the seller at startup.
  - Without both `SELLER_DOMAIN` and `SELLER_ORGANIZATION_ID`, deals carry no
    `schain`, `/api/v1/supply-chain` returns an empty `schain`, and a warning is
    logged at startup.
  - The chain claims `complete: 1` only for a `PUBLISHER`. A configured seller
    with no sellers.json and no `SELLER_TYPE` now reports `complete: 0`.
  - With `SELLERS_JSON_PATH`, the chain has one node for this seller, from its
    own entry, instead of one node for every seller in the file.
  - Products and quotes carry `SELLER_ORGANIZATION_ID` as the seller id instead
    of `seller-premium-pub-001`.
  - Deals booked before this release stored a placeholder seller
    (`demo-publisher.example.com`). Their chain is left out of
    `GET /api/v1/deals/{deal_id}`, deal lists, the generic DSP export and a
    migrated replacement, so they show no `supply_chain` rather than a false
    one. Stored records are not rewritten.
- **Breaking for consumers of `openrtb_params.at`:** OpenRTB `at` follows the
  deal type everywhere (#158). PG and PD deals are fixed price (`at=3`,
  `bidfloor` is the deal price) and PA deals are first-price auctions
  (`at=1`, `bidfloor` is the floor). Quote booking previously emitted the
  reverse. One builder now serves quote booking, proposal deal generation, the
  Deals API push and AgentCore direct deals, so `wseat` and `wadomain` are
  always present (empty means unrestricted) and PG deals carry
  `ext.guaranteed` and `ext.impressions`. Stored deals are not rewritten:
  `GET /api/v1/deals/{deal_id}` and the generic DSP export report the `at`
  their deal type implies, so a stored PA deal that said `at=3` now reads
  back `at=1`. The push rejects an unknown deal type with 422
  `invalid_deal_type`. **Upgrade:** a buyer that saved PA deals as fixed
  price sees them as first-price auctions once it reads them again; refresh
  stored deal parameters after upgrading.
- Template and migrated deals carry `guaranteed` and OpenRTB `openrtb_params`
  (#182). `POST /api/v1/deals/from-template` and the MCP
  `create_deal_from_template` tool return both, and they are stored with the
  deal. PG deals report `terms.guaranteed: true`. A migrated deal's parameters
  are rebuilt from its new type, price, currency, impressions and seats.
  Template and migrated deals stored before this release get both derived from
  their deal type and price on `GET /api/v1/deals/{deal_id}`; the generic DSP
  export derives their `openrtb_params` (PG with `ext.guaranteed`) but not the
  top-level `guaranteed`. Storage is not rewritten. A flat deal's `buyer_seat_ids` are
  its `wseat`, as in the Deals API push.
- Booking a deal opens its order (#189). Quote booking, template booking,
  curated deals, bulk `create` and migration open an `approved` order
  (recorded as `draft` → `submitted` → `approved`), and the deal and order
  link each other through `order_id` and `deal_id`.
  - For quote booking and bulk `create`, the order is written only after the
    quote is claimed (#192), so a booking that loses a race opens no order.
    If a later write fails, the quote is released and the order and deal are
    removed.
  - Order responses gain `terms` (deal status, currency, budget, flight and
    one line with product, deal type, rate and quantity), read from the deal,
    for the operator only. They are `null` for an order without a deal.
  - When a deal stops trading, its order is cancelled: a full cancellation
    effective today (`POST /api/v1/deals/{deal_id}/cancel` or bulk `cancel`),
    deprecation, migration (the replaced deal) and expiry of a booking never
    activated. An order already confirmed by an ad server, or completed, keeps
    its status and gets a `notes` entry instead.
  - **New behaviour:** `POST /api/v1/orders` (and MCP `create_order`) for a
    deal that already has an order returns that order instead of a new
    `draft`.
  - `GET /api/v1/orders?deal_id=` and MCP `list_orders(deal_id=)` find a
    deal's order; template and curated bookings also return `order_id`.
  - `POST /api/v1/change-requests` accepts `deal_id` instead of `order_id`.
    A `deal_id` and `order_id` that don't match get 422
    `order_deal_mismatch`, and a deal without an order gets 404.
- Callers without an API key are priced at the public tier (#191). Naming an
  approved or preferred agent's `agent_url` no longer lifts a keyless caller
  above public, whatever identity the body claims, and a body-claimed
  registered seat is public too. For example, an advertiser claim with an
  approved agent URL is now quoted at the public $35.00 instead of $29.75. A
  blocked agent still gets 403. Callers with a key are unchanged. This applies to quotes, `/pricing`, quote and template
  booking, negotiation and migrate; `/discovery` and `/sessions` follow once
  #154 merges.
- `POST /api/v1/deals/{deal_id}/migrate` changes (#191):
  - It is operator-only: no key gets 401, a buyer key 403.
  - `max_cpm` is only the buyer's cap, never the price. A price above it gets
    422 `below_floor_price` and nothing is stored.
  - The agreed price carries over when product, deal type and impressions
    are unchanged and it clears the product floor. Otherwise the replacement
    is re-priced at the caller's verified tier (the operator gets the public
    list price) and is in the seller currency.
  - The replacement records `migration_pricing` (`basis`: `carried_over` or
    `repriced`, and `previous_cpm`).
  - Curated deals stay curated: with new terms they are re-priced as they
    were created (the product's base price, or the stored base when the deal
    has no product, plus the curator's current fee) and keep their deal type,
    curator and targeting. An unknown or inactive curator gets 404 or 403.
  - With unchanged terms, a deal with no catalog product (a curated deal
    without one, or a product since removed) carries its price against the
    global floor.
  - An invalid deal type or a PG deal without impressions gets 400. New terms
    on a product no longer in the catalog get 404.
  - The MCP `migrate_deal` tool follows the same pricing rules at the public
    tier.
- Change requests now check commercial terms against the deal itself:
  - A field must match its change type: flight dates only on a
    `flight_dates` change, impressions on `impressions`, price on
    `pricing`. Any other field gets 422 `field_not_allowed`.
  - `old_value` is filled from the deal when left out. When given, it
    must match the deal, or the request gets 409 `stale_change`.
    Severity is classified against the deal's stored values, not the
    caller's.
  - A date change is minor only when every date moves within 3 days.
  - A deal that has stopped trading (`cancelled`, `deprecated`, `expired`,
    `completed`, `failed`, or `proposed` past its `expires_at`) gets 409
    `deal_closed` on create and apply.
  - Applying an approved change now updates the deal (price, impressions,
    flight dates, OpenRTB `bidfloor`) and records it in the deal's
    `change_history`. Previously only the order metadata changed.
  - Apply refuses with 409 `stale_change` if the deal changed after the
    request was made.
  - A retry after an interrupted apply finishes the order and the request
    without writing the deal twice.
- `POST /api/v1/deals/bulk` and the MCP `bulk_deal_operations` tool cancel a
  deal only for an operator key (or an in-process MCP call). A buyer's or keyless
  caller's `cancel` operation now fails and leaves the deal unchanged, with
  an error pointing to `POST /api/v1/deals/{deal_id}/cancel`. Previously any
  caller could cancel any deal this way. Create and update operations are
  unchanged.
- SSP approval resumes now claim an attempt atomically. `GET /approvals/{id}` responses include
  `resume_token`, an attempt identifier that is not a resume credential.
- Custom `StorageBackend` implementations must implement `compare_and_set` before
  supporting SSP approval resumes. The default raises `NotImplementedError`.
- A quote books exactly one deal, however many requests race for it (#192).
  Booking claims the quote (`available` → `booked`) with `compare_and_set`
  before it writes the deal, so every other concurrent booking gets 409
  `quote_already_booked`; bulk create does the same. If the deal write fails
  or the request is cancelled, the claim is undone and the quote is
  `available` again. **New response:** `POST /api/v1/deals` claims its
  `idempotency_key` before booking, so a concurrent request with the same key
  and body gets 409 `idempotency_in_progress` with `Retry-After: 1`, and a
  retry after it finishes returns the deal. Across several workers this needs
  Redis; SQLite is single-worker (#194), and Postgres reads wait on #195.
  **Custom storage backends** must now implement `set_if_absent` as well as
  `compare_and_set`, or booking fails. `StorageBackend.update_atomically`
  is new and keeps concurrent appends to the trust-verification index.

- Index Exchange SSP connector rewritten against the real `/v3/deals` API
  (create, get, list, update, clone, troubleshoot, seat-ID to DSP
  resolution). Seat IDs that resolve to several DSPs pause for operator
  approval instead of guessing; approvals, their listing and resume are
  operator-only, and a resumed approval is consumed so it cannot create the
  deal twice. `INDEX_EXCHANGE_API_URL` has no default, so an unconfigured
  deployment never calls production.
- Booking (POST /api/v1/deals) now requires a verified buyer key matching
  the quote; the MCP deal-from-template tool is operator-gated. Previously
  anonymous callers could book any quote.
- The operator rate card now drives pricing: matching entries override
  catalog base CPM for quotes, bookings, and negotiation anchors (floors
  still apply); previously it was stored but never read (issue #69).
- A below-floor offer is now countered like any other offer (#149): the
  counter steps down from the seller's last price within
  `per_round_concession_cap` and `total_concession_cap`, and never goes
  below the floor. Previously it was countered at the floor itself, so one
  counter revealed the floor, and a lowball could end below what an honest
  offer near the floor reached. REST negotiation, chat and the proposal
  flow share this engine. **Behavior change:** a below-floor offer gets the
  same buyer-facing text as any counter or final offer; anything that
  parsed "We cannot accept $X CPM" must change.
- The proposal flow no longer kicks off the proposal-review crew when its
  result could never be used: with a positive time budget below the new
  `proposal_crew_min_budget_seconds` (default 120, env
  `PROPOSAL_CREW_MIN_BUDGET`; 0 restores the previous always-run behavior),
  the flow goes straight to the deterministic evaluation and logs one INFO
  line. The crew was measured at ~646s against a 20s default budget, so
  every default-config proposal burned 16-40 discarded LLM calls in an
  orphaned worker thread (CrewAI has no cancellation API). Budget <= 0
  still means "no bound" and always runs the crew; wire answers on the
  timeout path are unchanged.
- **A negotiated price now actually books.** Booking looked for an accepted
  negotiation with `get_negotiation(quote_id)`, which only ever hit for a
  quote-led negotiation, since that one happens to be stored under the quote
  id. A proposal-led negotiation is stored under its `prop-` id, so the
  lookup missed and the deal was booked at the seller's standard price with
  the negotiation reported as successful. `NegotiationHistory` now retains
  the `quote_id` that already arrived on `NegotiationMessage` and was being
  dropped, an accepted negotiation indexes itself as
  `negotiation_by_quote:{quote_id}`, and booking resolves through that index
  (falling back to the direct read, so quote-led negotiations recorded before
  the index existed are still honored). **Behavior change:** bookings that
  silently ignored an accepted negotiation now honor it, so a booked
  `final_cpm` can differ from the quoted one — it carries the agreed price
  and says so in its rationale. An accepted negotiation carrying no agreed
  price is now refused (`negotiation_price_unresolved`) rather than quietly
  booked at the un-negotiated quoted price. Relatedly, the negotiation
  storage key is now resolved against the store instead of being read off
  whichever ids a given message happened to carry, so a continuation leading
  with a different id continues the same negotiation rather than silently
  restarting it at round one.
- The seller prices in the currency set by `DEFAULT_CURRENCY` (a three-letter
  code, default `USD`) instead of always USD (#177, #183). Products, rate card
  entries, quotes, negotiation rounds and new deals from every booking path
  (quote, template, curated, migration) are priced in it, and quote bookings
  carry it as OpenRTB `bidfloorcur`. Amounts are never converted: a buyer
  price, rate card entry or catalog row in another currency is rejected.
  A deal's currency is fixed when it is booked. DSP exports (every format,
  including `generic`, which now has a `currency` key on each deal), the IAB
  Deals API push and SSP distribution use the deal's own stored currency.
  Deals stored before deals carried a currency are reported as USD and are
  never relabelled. A migrated deal keeps the old deal's currency unless a
  new `max_cpm` is given, which is in the seller currency; an explicit price
  on a push or SSP distribution is also in the seller currency. Price text
  shows `$12.50` for USD and `12.50 GBP` otherwise. **Behavior change on a
  non-USD seller:** these fields change from `USD` to the configured code.
  A USD seller sees no change.

### Fixed

- A booking that fails after claiming its quote (#204) now logs a warning
  when the quote can't be returned to `available` because it changed in the
  meantime. The warning names the quote and deal and gives the stored
  status and `deal_id`, so an operator can repair a quote left booked for a
  deal that doesn't exist. Previously this was silent. Bulk create now also
  reports the booking's own error when the undo fails, not the undo's.
- Change requests follow the deal lifecycle (#201). `POST /api/v1/change-requests`
  now needs an API key, and only the operator or the buyer that booked the
  deal may file one (401 without a key, 403 `buyer_mismatch` otherwise), as
  for a cancellation. Idempotency keys are scoped per caller. An approved
  `cancellation` request now cancels through the same path as
  `POST /api/v1/deals/{deal_id}/cancel`: it records a cancellation,
  publishes `deal.cancelled` and enforces the notice window, and it may carry
  `proposed_values.effective_date`. A `pricing` request below the deal's
  floor is refused with 422 `below_floor_price`, on create and again on
  apply. **Upgrade note:** callers that filed change requests without a key
  must now send one, and a replay of a request filed before the upgrade
  creates a new request.
- Remaining currency gaps on a non-USD seller (#206):
  - A stored package in another currency than `DEFAULT_CURRENCY`, or stored
    without a currency (those were priced in USD), is left out of package
    listings, search and detail and logged, instead of being shown under the
    seller currency. Stored records are not rewritten. Upgrade note: after
    changing `DEFAULT_CURRENCY`, recreate or re-sync packages to list them.
  - Prices in currencies with no minor unit (`JPY`, `KRW`, ...) print without
    decimals (`1200 JPY`, not `1200.00 JPY`).
  - The activation flow creates ad-server deals in the deal's own currency,
    and IO line items in the seller currency, instead of the adapters'
    USD default.
- Deal export, push and migration now read every stored deal's price
  (#135). Curated deals (stored as flat `total_cpm`) were exported at 0
  in the TTD, Amazon, Xandr and DV360 formats, pushed to buyers as a $0
  deal, and migrated into a replacement with no price. The DV360 export
  also read only template prices and truncated them to whole units
  (`28.26` → `"28"`), and exported quote-booked deals at 0; `fixedCpm` now
  carries the fraction in `nanos`. Migrating a quote-booked deal now
  carries its product, impressions, flight dates and currency, which it
  dropped before (the flight was reset to today + 30 days). Request
  overrides (`price` on push, `max_cpm` and the term fields on migrate)
  still take precedence.
- The default `DEFAULT_LLM_MODEL` is now `anthropic/claude-sonnet-5-5`.
  The previous default, `anthropic/claude-sonnet-4-5-20250929`, was
  retired on the Anthropic API on 2026-11-30, so every LLM-backed flow on
  a fresh install failed with `404 not_found_error`. Deployments that set
  `DEFAULT_LLM_MODEL` explicitly are unaffected. Sonnet 5.5 rejects
  `temperature`, so `build_llm` omits `LLM_TEMPERATURE` for it, as it
  already does for the Opus 4.7+ manager default. The Bedrock examples
  are unchanged: Bedrock still serves Sonnet 4.5.
- **Seller chat books real, stored deals.** `DealRequestFlow` (CLI `deal`
  and `chat`, REST `/sessions`, AgentCore `chat`) minted its own deal ID
  that was never stored (`GET /api/v1/deals/{id}` returned
  `deal_not_found`), priced from a hardcoded table, and ignored the
  requested volume and dates. It now resolves a real catalog product,
  prices through `quote_service.get_pricing`, and books through
  `quote_service.create_quote` and `deal_service.book_deal`, the same path
  as `POST /api/v1/quotes` and `POST /api/v1/deals`. Volumes or dates that
  can't be read safely are asked for instead of guessed, linear TV is
  refused (it needs daypart, CPP and GRP terms), and a booking held for
  seller approval is reported as held, with its quote and approval ids.
  `POST /sessions` now sets the buyer tier with `_verified_buyer_context`,
  so identity given only in the request body can browse but not book.
  A deal booked in a session opened with an API key records that buyer as its
  owner, so the buyer can cancel it and request makegoods and changes.
  CLI `chat` takes `--agency`, `--advertiser` and `--seat`. Chat replies and
  the CLI `catalog` and `price` commands show prices in the seller currency
  (`13.50 GBP CPM`) instead of always `$`, and chat reads offers written that
  way.
- **Chat sessions belong to the API key that opened them.** Anyone could
  list every session (`GET /sessions`), read it, post into it or close it
  without a key, so anyone could have booked deals as that buyer now that
  chat books real ones. Only the opening key or an operator key can now use
  such a session; anyone else gets 404. `GET /sessions` requires a key and
  returns the caller's own sessions (operators see all). Closing an unknown
  session returns 404 instead of 200. **Client change:** send the key on
  every session call, not only on `POST /sessions`. Sessions opened without
  a key still work without one; they can browse but not book.
- **MCP `create_package` packages are visible to buyers.** They were
  stored as `DRAFT` with no placements, so `list_packages` and the media
  kit never showed them. They are now created `ACTIVE`, as
  `POST /packages` does, with placements from the new `product_ids` or
  from every catalog product of `inventory_type`, and saved through
  `MediaKitService.create_package`. Invalid terms (empty name, a price of
  0 or less, a floor above the base price) or no matching products are
  rejected and nothing is stored. REST and MCP now share
  `catalog_service.resolve_product_ids`.
- **Google Ad Manager calls work again with the default settings.**
  `GAM_API_VERSION` defaulted to `v202505`, which Google has shut off, so
  orders, line items, audience segments and delivery reports failed. The
  default is now `v202608`, and `v202605` and `v202608` are accepted. A
  version that is no longer supported is replaced by the default with a
  logged warning, so an old `.env` needs no change.
- **`GET /api/v1/deals/{deal_id}/performance` no longer reports a GAM failure
  as zero delivery.** For a deal linked to a GAM order it now returns `502`
  with `delivery_report_unavailable`.
- **MCP `set_approval_gates` takes effect without a restart.** It only
  wrote `.env`, so the cached settings kept the old gates. It now updates
  the running settings first and then saves `.env` best-effort; the reply
  says which values will survive a restart, and warns when `.env` can't be
  written or an environment variable overrides it. The change reaches
  only the process that handled the call, so with several workers the
  others keep the old gates until a restart. Unknown flow names are
  rejected (the known names are `APPROVAL_FLOWS`, returned by
  `list_configurable_flows`), `timeout_hours` now takes effect and must
  be at least 1, and spaces in `required_flows` are trimmed.
- GAM inventory sync no longer fails on every run with a 400 ("HAS
  operator only supports repeated fields or singular string fields")
  (#127). The sync asked the Ad Manager REST API for
  `filter=status:ACTIVE`, but `:` is the HAS operator and `status` is an
  enum, so it now sends `status = ACTIVE`. **Catalog contents change on
  upgrade:** the first successful GAM sync persists every `ACTIVE` ad
  unit and prunes synced products for units that are now `INACTIVE` or
  `ARCHIVED`. FreeWheel still receives `status:ACTIVE`; CSV, S3 and
  unrecognised ad server types receive no filter.
- CSV/S3 inventory now keeps the `inventory_type` declared in the row
  instead of guessing it from the name, ad formats or sizes. Rows that
  declare `ctv` were being served as `display`, and `linear`,
  `digital_video` and `audio` were discarded. **Prices can change on
  upgrade:** rate-card entries match on this value by exact string, so a
  CSV product may now resolve to a different entry (or to its own CSV
  price when no entry matches). Synced packages for `linear`,
  `digital_video` and `audio` get their own ad formats, device types and
  base CPM instead of the desktop-banner fallback.
- **Information disclosure:** buyer-facing catalog surfaces no longer
  publish the seller's floor. `GET /products` and `GET /products/{id}`
  dropped `ext.floor_cpm`, the ungated MCP `list_products` dropped
  `floor_cpm`, and the media-kit `AuthenticatedPackageView` dropped
  `floor_price` (it is served to any non-public effective tier, including
  a tier claimed in the request body). The ungated MCP `get_config` and
  `get_setup_status` now return the default floor and the PG/PD pricing
  knobs only to an operator. `POST /discovery` pricing answers no longer
  include each product's `floor` for tiers that see exact prices.
  AgentCore `create_deal_direct` no longer states the floor-derived
  minimum in its rejection or returns `floor_cpm` on the booked deal.
  With real ad-server floors served (AI-6), these told any caller the
  lowest price the seller would accept.
  Pricing, quotes and negotiation still read floors internally, and
  deal-level auction bid floors (`bidfloor`) are unchanged. Consumers that
  read `ext.floor_cpm` or `floor_price` from these responses get nothing
  in its place; the buyer agent only parsed it into an optional field.
- `GET /products` (and everything reading the catalog — avails, pricing,
  package resolution, quotes) now reflects real ad-server inventory
  (GAM/FreeWheel/S3) once synced, read fresh from storage on every call
  (AI-6). Previously a synced product only ever lived in the flow's
  per-request state and one worker process's in-memory cache
  (`infra/docker/Dockerfile` runs uvicorn with `--workers 2`), so the
  catalog kept serving the 13-product static default indefinitely after
  a real sync — matching how synced packages already worked. Synced
  products persist under a dedicated `synced_product:{id}` storage key,
  separate from the generic `product:{id}` key `negotiation_service`
  already writes for an unrelated reason (a narrower proposal-time
  snapshot), and are pruned when no longer returned by the ad server.
  CSV-mode and no-ad-server-configured behavior is unchanged.
- `GAMRestClient` can now actually connect to Google Ad Manager (AI-6).
  It called `googleapiclient.discovery.build("admanager", "v1", ...)`
  with no `discoveryServiceUrl`; Ad Manager self-hosts its own discovery
  document rather than registering with the generic, centrally-indexed
  discovery service `build()` queries by default (and it isn't in the
  locally bundled discovery docs either), so every real connection
  attempt raised `UnknownApiNameOrVersion` and `sync_from_ad_server()`'s
  broad exception handler silently degraded to mock synced packages —
  real GAM inventory sync had never actually succeeded. Fixed by pointing
  `build()` at `admanager.googleapis.com/$discovery/rest?version=v1`
  directly (with `static_discovery=False`). Verified against a live GAM
  network: `list_inventory()` returned 100 real ad units, a real
  `POST /packages/sync` completed with zero warnings (previously always
  warned and fell back to mocks), and `GET /products` served 50 real
  synced products end to end.
- `infra/docker/Dockerfile` now installs the `gam` extra alongside
  `redis` (AI-6): the production image only ever installed
  `".[redis]"`, so `googleads`/`google-api-python-client`/`google-auth`
  were never present, and a real GAM deployment would `ImportError`
  before ever reaching `GAMRestClient.connect()` — even with the
  discovery-URL fix above in place. Rebuilt the real Dockerfile from
  scratch with no manual installs and re-ran the full live-GAM
  verification (100 real ad units, clean sync, 50 real products served)
  to confirm the production image now works end to end unmodified.
- MCP `list_packages` no longer crashes (AI-12). It constructed
  `MediaKitService()` with no arguments, but the class requires
  `storage`/`pricing_engine`, so every call raised `TypeError`
  unconditionally. `get_setup_status` had the identical bug at its own
  media-kit check, silently swallowed by a `try/except`, so setup status
  always reported `media_kit.configured: false` regardless of the actual
  package count. Both call sites now go through one `_media_kit_service()`
  helper (mirrors `interfaces.api.deps`, matching how `_registry_service`
  and `_api_key_service` already do this) instead of each re-instantiating
  the service independently.
- **Information disclosure:** `GET /proposals/{proposal_id}/negotiation`
  no longer returns the seller's internal negotiation guardrails, and no
  longer answers unauthenticated callers. The route previously had no auth
  dependency and no response model, so any caller who knew or guessed a
  proposal id received `strategy`, `base_price`, `floor_price` and
  `max_rounds` — the seller's floor price and its remaining concession
  budget. Operators running an earlier build should assume those values
  were readable for every negotiation that existed on that build. The four
  fields are now dropped from the service projection (so no consumer can
  re-expose them), the response shape is pinned by
  `NegotiationStatusResponse`, and the route resolves a verified buyer
  context like its sibling negotiation routes, rejecting anonymous callers
  with 401. The shared `Negotiation` primitive excludes the same four
  fields deliberately. The `rounds` array is likewise typed
  (`NegotiationRoundView`) rather than passed through as raw round dumps:
  each internal round carries `cumulative_concession_pct`, from which
  `seller_price / (1 - cumulative_concession_pct)` reconstructs
  `base_price` exactly, and a `rationale` that can state the floor in
  prose — both are excluded at the wire. Note that the response is now
  authentication-scoped but not yet buyer-scoped: an authenticated buyer
  can still read any proposal's negotiation, because the stored history
  records no buyer identity to scope against.
- Scheduled/manual inventory sync (`inventory_sync_scheduler._run_sync`,
  `POST /packages/sync`) now actually persists what it fetches (AI-9,
  AI-10) instead of discarding it after only counting items, by
  delegating to `ProductSetupFlow.sync_from_ad_server`. Synced products
  no longer fall back to a hardcoded `base_cpm`/`floor_cpm` of `10.0`
  when an ad-server item carries no `floor_price_cpm` (AI-8) — both
  fallback sites now read the operator's configured
  `default_price_floor_cpm`, whose own default is `10.0`, matching the
  literal it replaces (GAM/FreeWheel items never carry `raw`, so this
  fallback fires for essentially all of their inventory; a lower
  default would silently halve real prices and double the impressions
  `check_avails` claims are available for a fixed budget).
  Also fixed, found during review: a transient ad-server failure could
  never silently delete the real synced package layer from the last
  successful sync — `_finish_sync()`'s prune now only runs on a sync
  that legitimately reflects the current world (nothing configured, or
  a real fetch that actually succeeded), not on the mock-fallback path a
  genuine outage used to take. `_run_sync`/`POST /packages/sync` report
  `status: "error"` on such a failure instead of a false "success" that
  left `get_sync_status` showing a healthy, up-to-date sync for a cycle
  that changed nothing. The `status:ACTIVE` inventory filter, dropped
  for GAM/FreeWheel when this path was rewritten to delegate to the
  flow, is restored (archived ad units no longer sync into the live
  media kit by default) — but not for CSV, whose `filter_str` is a
  literal substring match against item names and would match zero rows.
- `GET /products` and `GET /products/{id}` now apply a stored
  inventory-type override (AI-14). `POST /products/{id}/inventory-type`
  always round-tripped correctly through storage, but nothing on the
  read side ever consulted it — both routes served exclusively from the
  cached static catalog, so an applied override was invisible
  everywhere. `catalog_service.apply_inventory_type_override` now
  resolves it, swapping only `inventory_type` — every other declared
  field (`supported_deal_types`, pricing, targeting) is left exactly as
  the catalog declares it. An earlier version of this fix recomputed
  `supported_deal_types` via `infer_deal_types(new_type)`; a maintainer
  review caught that this mapping is the canonical default for products
  built from an ad-server/CSV item, not this catalog's independently
  hand-curated ones, so it could silently grant a deal type the seller
  never offered. `GET /products` applies overrides via a new
  batch-efficient helper (one storage probe, not one read per product).
  Follow-up the same day: a broader review found the override reached
  only 2 of roughly 15 catalog consumers — critically,
  `quote_service.create_quote` still priced off the un-overridden type
  via `rate_card_service.resolve_base_cpm`'s exact-match lookup, so a
  buyer could see `ctv` on `GET /products` and be quoted the `display`
  rate: a real mispricing, not just a display inconsistency. Fixed by
  moving the override application inside
  `catalog_service.get_static_product_catalog()` itself — the actual
  lowest-common-ancestor every consumer (REST, MCP, CLI, chat,
  negotiation, quote/pricing) already calls through — so every one of
  them now sees the override with no further per-call-site wiring. The
  catalog accessor is async now (needs storage to check for overrides);
  the two genuinely-synchronous callers (3 CLI commands, the CrewAI
  avails tool) bridge via the existing `_run_blocking()` helper.
- Map internal deal status to the shared wire enum on read; deals
  created via from-template, bulk, or curated paths no longer 500 on
  GET (#73). Internal `confirmed` reads as `booked`, internal
  `deprecated` (migrate/deprecate) reads as `cancelled`, and an
  internal status with no wire translation now fails with an error
  naming the status. Bulk-created deals also carry the quote's
  deal type, product, pricing, and terms so the shared Deal primitive
  can be built for them at all.
- The API root (`GET /`) and the agent card
  (`GET /.well-known/agent.json`) now report the package version from
  `ad_seller.__version__` instead of a hardcoded literal, so a release
  bump cannot leave a served surface advertising a stale version. Both
  had repeated `"2.4.2"` and already survived two bumps unnoticed. A
  regression test scans `src/` for the literal and fails if it appears
  outside the top-level `__init__.py`.
- The test suite now runs against a per-run temporary SQLite database
  instead of whatever `DATABASE_URL` or a local `.env` points at, so runs
  no longer share persisted state. Previously the suite wrote a database
  into the working tree and reused it, which made the first run green and
  every later run fail: the negotiation idempotency short-circuit replayed
  the response cached by the earlier run, so the mocked `counter_proposal`
  was never called and `test_self_asserted_advertiser_identity_is_floored`
  raised on a `None` `await_args`. CI never caught it because every job
  starts from a clean checkout.
- **Information disclosure:** the chat interface and every counter-offer
  no longer hand the buyer the seller's floor price. Two separate
  surfaces were disclosing it. (1) On a negotiation reject, the chat
  interface stated the floor outright in prose — "Our floor for this
  inventory is $X CPM", formatted from the negotiation's `floor_price` —
  so the seller told its counterparty its own floor mid-negotiation. The
  reject is now a walk-away that discloses no number, and it no longer
  interpolates the engine's reject rationale, whose max-rounds variant
  read "Maximum N rounds reached" and published the concession budget.
  (2) `counter_terms` carried `floor_price` (the product's `floor_cpm`)
  and is returned to the buyer on **every** counter-offer, so the floor
  crossed the wire on the normal negotiation path rather than on an
  obscure read. That key is removed; `proposed_price`, `negotiation_id`
  and the rest of the counter terms are unchanged. Operators running an
  earlier build should assume their product floors were readable by any
  buyer who received a counter-offer, and by any buyer who was rejected
  in chat. A regression test asserts that neither path carries
  `floor_price`, `base_price`, `strategy` or `max_rounds` as a field
  name at any nesting depth, so a future addition of a guardrail to
  either payload fails rather than shipping. (3) The prose leak on the
  same class is closed with **two rationales**: the negotiation engine's
  `rationale` used to state the floor, the strategy and the round budget
  in a sentence (for example "Countering at the floor price $X CPM ...
  (round 1/5)") which shipped to the buyer as `counter_terms["reason"]`,
  in the chat counter/final-offer text, and on the REST negotiation
  responses. The engine now also emits a deliberately constructed
  `buyer_rationale` that explains the action without stating the
  seller's price in prose (the structured `seller_price` carries the
  number unlabeled) and without naming the floor, the strategy, the
  concession budget or the round limit — and every outbound surface
  sends only that one. The internal `rationale` is unchanged and stays
  in logs and the stored negotiation history for audit. Engine pricing
  arithmetic (concession math, floor clamping, gap-split, acceptance
  conditions) is untouched.
- `POST /discovery` and `POST /sessions` no longer trust a claimed buyer
  tier. A caller with no API key that claims one (for example
  `buyer_tier: "agency"`) now gets `public` pricing: price ranges instead
  of exact tier CPMs, and a session not filed under the claimed buyer.
  Tier pricing comes only from a seller-issued API key (or a
  registry-verified `agent_url`), as on quotes and negotiation. Packages
  and media-kit search already priced this way and now share the check.
  **Prices change on upgrade:** keyless callers that claimed a tier now
  see public prices; issue them an API key to keep tier pricing.

### Docs

- Correct quote, booking, order, and change-request examples to the current shared wire contract (idempotency keys, Money pricing, envelope responses, auth roles).

## [2.4.2] — 2026-08-17

### Added

- Operator key CLI management (#59): `ad-seller list-operator-keys` lists
  operator keys (metadata only, secrets are never re-shown; pass
  `--include-inactive` to include revoked/expired keys) and
  `ad-seller delete-operator-key --label "..."` (or `--key-id ...`)
  revokes an operator key out-of-band, freeing the label for reuse.
  Creating an operator key now rejects a label already in use by an
  active operator key. The `ad-seller` console script entry point moved
  from `ad_seller.interfaces.cli.main:app` to `:main`; editable installs
  must re-run `pip install -e .` to regenerate the script.
- CI now builds the Docker image on every PR (new docker-build job,
  mirroring buyer-agent), so Dockerfile breakage can no longer land
  silently (issue #3).

### Fixed

- Pricing: a higher-priority discount-only rule no longer stacks its
  discount onto a lower-priority rule's `base_price_override`, and the
  stale discount no longer leaks into the pricing rationale text that
  flows into quotes and negotiation responses (#54).
- Curated deals: a supplied `product_id` that is not in the catalog now
  returns 404 `product_not_found` instead of silently booking a
  confirmed deal at the generic $12 CPM default; the default now applies
  only when no `product_id` is given at all (#58).
- Deal migration: migrating an already-migrated deal now returns 409
  with the existing `replacement_deal_id` instead of silently creating a
  second replacement and orphaning the first from the lineage chain
  (#56).
- FD-12 idempotency is now enforced on `POST /api/v1/quotes`: replaying
  a request with the same `idempotency_key` and payload returns the
  original quote, and reusing a key with a different payload returns 409
  `idempotency_conflict` via a payload hash. `POST /api/v1/deals` gains
  the same conflict detection and still replays legacy pre-hash records
  (#50). Behavior note: idempotency keys are now scoped per buyer
  (verified buyer context on quotes, resolved identity on deals), so two
  buyers reusing the same client-chosen key no longer collide, and buyer
  verification on quotes runs before the replay lookup.
- Idempotency is now also enforced on
  `POST /api/v1/negotiations/messages`: a retried message replays the
  stored response instead of consuming an extra negotiation round, and a
  reused key with a different payload returns 409 (#52). The same
  per-buyer key scoping applies.
- `deploy.sh` smoke check now detects chat routing fallthrough: the
  hardcoded chat-mode invocations fail the check if the response type is
  `general`, instead of passing on any error-free response (#49).
- Chat-mode router: "list products" now reaches the availability handler
  and "create a deal" reaches the deal handler instead of falling
  through to the general fallback (#47).
- `deploy.sh` no longer hardcodes the US-scoped
  `bedrock/us.amazon.nova-lite-v1:0` as `MEMORY_LLM_MODEL`; memory now
  inherits `DEFAULT_LLM_MODEL`, so non-US deployments get a region-valid
  model (#48).
- `infra/docker/Dockerfile` builds again: git is installed in the
  builder stage, the silently-failing "cache-friendly" dependency layer
  is removed, and the runtime stage re-points the editable install with
  `--no-deps` instead of re-resolving all dependencies (issue #3).

### Changed

- `iab-agentic-primitives` pinned to v0.5.1, picking up the fix that
  single-sources `__version__` from package metadata.

### Docs

- The pricing guide documents the quote-then-propose sequence required
  for `pricing_verified` (there is deliberately no rate-card or floor
  fallback), cross-referenced from the API overview and the README
  endpoint table (#43).

## [2.4.1] — 2026-08-05

### Changed

- `CREW_MEMORY_ENABLED` now defaults to `false`; when enabled without a
  configured embedder, memory is disabled with a single startup warning
  instead of failing on every call (issue #42).
- Embedder options documented in `.env.example` and the configuration
  guide.

### Docs

- README documents the locked uv workflow.

## [2.4.0] — 2026-08-04

### BREAKING: admin surface now requires operator credentials

API keys now carry a role (`buyer` or `operator`), and every
seller-side admin/mutation surface requires an operator-role key.
Requests without a key get `401`; requests with a buyer-role key get
`403`. Buyer-facing paths (discovery, products, avails, pricing,
quotes, proposals, negotiation, deal booking reads, order/CR reads,
change-request submission) are unchanged.

Operator-gated REST endpoints:

- API key lifecycle: `POST/GET /auth/api-keys`,
  `GET/DELETE /auth/api-keys/{key_id}`, `POST /auth/api-keys/operator`
- Event log: `GET /events`, `GET /events/{event_id}`
- Rate card writes: `PUT /api/v1/rate-card` (reads stay public)
- Agent registry mutations: `PUT /registry/agents/{agent_id}/trust`,
  `DELETE /registry/agents/{agent_id}` (reads stay public)
- Package mutations: `POST /packages`, `PUT/DELETE /packages/{package_id}`,
  `POST /packages/assemble`, `POST /packages/sync`
- Inventory sync trigger: `POST /api/v1/inventory-sync/trigger`
- Deal push/distribution and curator registration:
  `POST /api/v1/deals/push`, `POST /api/v1/deals/distribute`,
  `POST /api/v1/curators`
- Inventory-type overrides:
  `POST/DELETE /api/v1/products/{product_id}/inventory-type`
  (`GET` stays on the buyer-facing surface)
- Change-request decisions: `POST /api/v1/change-requests/{cr_id}/review`,
  `POST /api/v1/change-requests/{cr_id}/apply` (submission and reads
  stay buyer-facing)
- Order state transitions: `POST /api/v1/orders/{order_id}/transition`
  (order reads/audit stay buyer-facing)

The 19 admin MCP tools are gated the same way over HTTP transports
(Streamable HTTP `/mcp` and legacy SSE): `set_publisher_identity`,
`sync_inventory`, `create_package`, `update_rate_card`,
`list_gam_orders`, `get_gam_delivery_report`, `push_deal_to_buyers`,
`distribute_deal_via_ssp`, `transition_order`, `approve_or_reject`,
`set_approval_gates`, `register_buyer_agent`, `set_agent_trust`,
`create_api_key`, `list_api_keys`, `revoke_api_key`, `list_sessions`,
`get_inbound_queue`, `get_buyer_activity`. Local stdio MCP access
(no HTTP request context) remains trusted, same model as the CLI.

Migration:

1. Mint the first operator key out-of-band on the server host with
   `ad-seller create-operator-key`, running with the SAME storage
   configuration as the server (it writes the key record directly to
   storage — no network surface).
2. Send that key on admin calls as `Authorization: Bearer <key>` or
   `X-Api-Key: <key>` (for MCP over HTTP, e.g.
   `mcp-remote --header "Authorization: Bearer <key>"`). Additional
   operator keys can then be minted via `POST /auth/api-keys/operator`.
3. Existing (legacy) API keys deserialize with the default `buyer`
   role — they keep working on buyer-facing paths but are never
   silently promoted to operator.

### BREAKING: failed proposals report structured errors[]

Failed proposals now report a structured `errors[]` array of
`{stage, code, detail}` entries with stable snake_case `code` values
(`missing_required_fields`, `product_not_found`, `audience_validation`,
`pricing`, `availability`, `crew_evaluation_error`, `internal`).
Branch on `code`, not `detail` — the detail text is free-form and may
change. See the stage/code table in `docs/guides/troubleshooting.md`.

### Fixed

- `temperature` is omitted from LLM requests for models whose API
  rejects the parameter (Opus 4.7+, Sonnet 5+, Fable, Mythos), instead
  of failing with a 400 `invalid_request_error`.
- `ANTHROPIC_API_KEY` is now optional at startup: the server boots and
  all deterministic (non-LLM) surfaces work without it. LLM-backed
  flows check the key lazily at LLM construction time and fail with a
  clear, actionable `MissingApiKeyError` instead of a cryptic provider
  error mid-request.
- CI installs are locked (`uv sync --locked` / `uv run --locked`), so
  builds are reproducible against the committed `uv.lock`.

### Known issues

- Releases <= 2.3.3 shipped a stale `uv.lock` (locked
  `iab-agentic-primitives` v0.3.0 against a required v0.5.0), so locked
  installs on those tags fail. Use v2.4.0, or install via pip on the
  older tags.

## [2.3.3] — 2026-07-29

### Fixed
- Replaced the retired manager-LLM default: Anthropic retired
  `claude-opus-4-20250514` on June 15, 2026, so fresh installs using an
  Anthropic key failed with `model_not_found`. `MANAGER_LLM_MODEL` now
  defaults to `claude-opus-4-8` (Bedrock inference profile
  `us.anthropic.claude-opus-4-8`) across settings, `.env.example`, and
  the configuration guide. (#35)
- Ported the surgical toolResult stripping from buyer-agent, restoring
  patch parity between the two agents. (#36)
- Default-catalog product IDs are now derived deterministically
  (`uuid5` of the product name) instead of minted randomly on every
  catalog build, so product IDs are stable across restarts and cache
  resets. The reset-ids test was updated to the deterministic-ID
  contract. (#37, follow-up to issue #34)

## [2.3.2] — 2026-07-28

### Added
- deals-api-mcp deal-sync integration (#32): a new deal-sync connector
  family — `DealSyncClient` ABC and `DealSyncRegistry`
  (`clients/deal_sync_base.py`), a peer of the SSP registry — with
  `DealsAPIMCPClient` pushing negotiated deals to the IAB
  [deals-api-mcp](https://github.com/IABTechLab/deals-api-mcp) server
  (IAB Deal Sync API v1.0) over MCP Streamable HTTP. See
  `docs/integration/deals-api-mcp.md`.

## [2.3.1] — 2026-07-22

### Fixed
- Agent card (`/.well-known/agent.json`) advertises only the protocols
  the server actually serves; A2A documentation marked
  designed-not-implemented.

## [2.3.0] — 2026-07-22

### Added
- OpenDirect 2.1 spec dialect on `POST /products/avails` (dialect
  convergence, shared avails contract): the published
  `ProductAvailsSearch` request (multi-product `productids` array +
  required `accountid`/`advertiserbrandid`) is now accepted alongside the
  legacy single-product profile, and spec requests are answered with the
  spec `avails` collection envelope of `Avails` records carrying
  `availsstatus` (Available / Partially Available / Unavailable, reason
  `Booked` when capacity caps or exhausts inventory). The response
  dialect follows the request dialect, so legacy round-trips are
  byte-for-byte unchanged. Requested volume/budget arrive on the spec
  dialect as the contract's Investment `producttargeting` entries and
  feed the same honest-availability policy. Regenerated
  `docs/api/openapi.json`. (primitives v0.5.0)

## [2.2.2] — 2026-07-22

### Fixed
- Proposal availability is grounded in `check_avails`; volume
  shortfalls now produce a counter-offer instead of a rejection.
- CSV inventory is included in the product catalog; `update_package`
  applies a field whitelist.

## [2.2.1] — 2026-07-22

### Fixed
- Catalog-aware package resolution and idempotent inventory sync
  (issue #34).

## [2.2.0] — 2026-07-21

### Changed
- Avails endpoint (`POST /products/avails`) adopted the shared avails wire
  contract: request/response models are now
  `iab_agentic_primitives.protocol.AvailsRequest`/`AvailsResponse`
  (re-exported through `ad_seller.interfaces.api.schemas`), the canonical
  home of the contract. Same wire dialect and field set. (primitives
  v0.4.0)
- Avails responses no longer null-pad valueless optionals: per the shared
  contract policy, `deliveryConfidence` is omitted entirely (this
  reference seller has no forecast data source), `guaranteedImpressions`
  appears only for PG-capable products, and `availableTargeting` is
  omitted when the product declares no targeting dicts. Readers that
  parsed the previous explicit nulls parse the omitted form identically
  under the shared models. Regenerated `docs/api/openapi.json`.

### Added
- Leak-prevention guardrails: git hooks and hygiene CI; internal issue
  tracker removed from the public tree.

## [2.1.1] — 2026-07-21

### Changed
- Universal lowball counter: all below-floor offers are countered at
  floor rather than rejected (spec change).
- Bounded proposal-flow latency with a deterministic fallback.

### Added
- Cold-start negotiation surface: proposal persistence, quote-led
  opens, and booking honors `ACCEPTED` proposals.
- Grounded quote availability and enriched catalog metadata.

### Fixed
- Docs CI deploys without installing the app (private dependency); the
  OpenAPI artifact is committed.

## [2.1.0] — 2026-07-20

### Added
- MCP Streamable HTTP transport at `/mcp` (current MCP standard, protocol 2025-06-18) — resolves buyer agent 405 errors on MCP connection
- Legacy HTTP+SSE transport kept at `/mcp-sse/sse` for backwards compatibility with older Claude Desktop / ChatGPT clients
- FreeWheel OAuth 2.1 PKCE authentication integration:
  - Streaming Hub: interactive bootstrap via `ad-seller freewheel-login --provider sh`, then bearer auth to `/mcp/oauth`
  - Buyer Cloud: interactive bootstrap via `ad-seller freewheel-login --provider bc`, then bearer auth to `/mcp/oauth`
  - Legacy SH/BC login-tool credential paths removed (`streaming_hub_login`, `buyer_cloud_login`)
  - Auto-refresh and reconnect on access-token expiry for both SH and BC
  - Connection validation via `reconnect()` method on MCP client
- CSV ad server adapter with full CRUD and atomic writes (61 tests)
- 9 MCP prompts (slash commands) for Claude Desktop/web (/setup, /status, /inventory, /deals, /queue, /new-deal, /configure, /buyers, /help)
- 3 composite tools: get_inbound_queue, get_buyer_activity, list_configurable_flows
- Avails endpoint `POST /products/avails` with honest-availability policy
- Auto-generated tool/endpoint/event inventories (`docs/reference/`) with a CI drift guard
- Tested quickstart: smoke test boots the documented entrypoint and asserts core routes respond
- Server-side trust-tier verification with `VerifiedTrust` persisted on price-moving paths; agent-registry wiring
- Threshold-driven mandatory approval gates; approval endpoints authenticated and stamped with the verified principal
- Comprehensive unit tests (86 new tests) and integration tests (38 new tests)
- Troubleshooting guide
- Buyer agent compatibility report

### Changed
- Service layer extracted: MCP tools, CLI, and chat interface are thin adapters over it; background REST sidecar removed from the AgentCore MCP entrypoint
- Shared iab-agentic-primitives contracts adopted at the Quote, Deal-booking, Negotiation, and Catalog wire edges
- OpenDirect tier-1 wire aliases on the public wire surface
- Two-way main/v2 reconciliation: GAM adapter restored, LLM provider configuration unified
- Renamed "Deal Jockey" to "Deal Library" across codebase and documentation
- Linted and formatted entire codebase with ruff
- Removed `FREEWHEEL_BC_CLIENT_ID` and `FREEWHEEL_BC_CLIENT_SECRET` settings (Beeswax uses session cookie auth, not OAuth client_credentials)

### Fixed
- CPM hallucination: `pricing_type` enum + quote validation (#7)
- Route shadowing: `/api/v1/deals/export` registered before `/{deal_id}`
- Auth header binding in `_get_optional_api_key_record`; audit trail fails closed
- `MANAGER_LLM_MODEL` default: `opus-4-20250514` → `sonnet-4-5-20250929` (#19)
- CrewAI shutdown telemetry hang disabled; agent memory respects `crew_memory_enabled` (#21, #22)
- Shared `Product.ad_formats` populated from `inventory_type`
- Documentation tool count (41 MCP tools, not "45+")
- Documentation endpoint count (82 REST endpoints, not "70+")
- Port typo in media-kit guide (8001 → 8000)

### Removed
- Unused `services/openrtb_parser.py` and `services/setup_wizard.py`; abandoned CrewAI tool subpackages (gam, pricing, proposal, availability, deal_library)

## [2.0.0] — 2026-03-23

### Added
- MCP server with 41 tools for Claude Desktop, ChatGPT, Cursor
- Interactive setup wizard (developer + business phases)
- Deal migration, deprecation, and lineage tracking
- Curator support with Agent Range as day-one curator
- IAB Deals API v1.0 integration
- SSP connector abstraction (PubMatic MCP, Index Exchange REST)
- SSP deal distribution in ExecutionActivationFlow
- FreeWheel Streaming Hub integration (Phases 1-2)
- Order workflow state machine with audit trail
- Enhanced multi-round negotiation engine
- Change request management
- API key authentication with 4 access tiers
- Agent registry integration
- IaC deployment (CloudFormation + Terraform)
- Docker + docker-compose with PostgreSQL + Redis
