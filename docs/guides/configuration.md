# Configuration & Environment

All seller agent configuration is managed through environment variables, loaded
via a `.env` file or the shell environment. The agent uses
[pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
with case-insensitive variable names.

---

## Core Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ANTHROPIC_API_KEY` | `str` | `None` | API key for the default LLM provider (see [Supported Providers](#supported-providers)). Optional to start the server; required at use time for LLM-backed flows, which raise a clear error if it is missing |
| `SELLER_ORGANIZATION_ID` | `str` | `None` | Your seller ID: the supply chain `sid`, and `seller_organization_id` / `seller_id` on products and quotes. See [Seller identity and supply chain](#seller-identity-and-supply-chain) |
| `SELLER_ORGANIZATION_NAME` | `str` | `"Default Publisher"` | Organization display name |
| `SELLER_DOMAIN` | `str` | `None` | Canonical domain of the system selling your deals, e.g. `pub.example` (no scheme or path). The supply chain `asi` and `domain` |
| `SELLER_TYPE` | `str` | `None` | Your sellers.json `seller_type` when you have no sellers.json: `PUBLISHER`, `INTERMEDIARY` or `BOTH` (case-insensitive). Set `PUBLISHER` if you own the inventory |
| `SELLERS_JSON_PATH` | `str` | `None` | Optional path to the sellers.json that lists your seller ID |
| `SELLER_AGENT_NAME` | `str` | `"Ad Seller Agent"` | Agent name shown in discovery |
| `SELLER_AGENT_URL` | `str` | `"http://localhost:8000"` | Public URL for agent discovery (`.well-known/agent.json`) |

### Seller identity and supply chain

Deals carry an OpenRTB SupplyChain object (`schain`) starting with one node for this seller: `asi` is `SELLER_DOMAIN`, `sid` is `SELLER_ORGANIZATION_ID`, and `name`/`domain` describe the business. The same identity is served by `GET /api/v1/supply-chain` and the MCP `get_supply_chain` tool. Curated deals add the curator as a second node.

When `SELLERS_JSON_PATH` is set, the entry whose `seller_id` is `SELLER_ORGANIZATION_ID` supplies the name, business domain and `seller_type`. A confidential entry omits name and domain. If the file can't be read or doesn't list the seller, a warning is logged and the settings above are used.

Without a sellers.json entry, `seller_type` comes from `SELLER_TYPE`. `complete` is `1` only when the seller type is `PUBLISHER`: the chain behind an `INTERMEDIARY` or `BOTH` seller isn't known here, and when neither sellers.json nor `SELLER_TYPE` says what the seller is, the chain isn't claimed complete either (`complete: 0`, `seller_type: null`, `is_direct: false`). A publisher without a sellers.json sets `SELLER_TYPE=PUBLISHER`. An invalid `SELLER_TYPE` stops the seller at startup.

The node's `name` comes from sellers.json or `SELLER_ORGANIZATION_NAME`. While `SELLER_ORGANIZATION_NAME` is still its default (`Default Publisher`), it is a placeholder and is left out.

Until both `SELLER_DOMAIN` and `SELLER_ORGANIZATION_ID` are set, deals carry no `schain`, the supply-chain response has an empty `schain`, and a warning is logged at startup. A placeholder identity is never published. An invalid `SELLER_DOMAIN` (for example `https://pub.example/`) stops the seller at startup.

Deals booked before the seller identity was configurable stored a placeholder seller (`demo-publisher.example.com`). Their chain is left out wherever the deal is published (`GET /api/v1/deals/{deal_id}`, deal lists, the generic DSP export) and is not carried into a migrated replacement, so they show no `supply_chain`. The stored records are not rewritten.

## Protocol & API Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DEFAULT_PROTOCOL` | `str` | `"opendirect21"` | Protocol selection: `opendirect21` or `a2a` |
| `OPENDIRECT_BASE_URL` | `str` | `"http://localhost:3000"` | OpenDirect service base URL |
| `OPENDIRECT_API_KEY` | `str` | `None` | OpenDirect API key (optional) |
| `OPENDIRECT_TOKEN` | `str` | `None` | OpenDirect auth token (optional) |

## Ad Server Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `AD_SERVER_TYPE` | `str` | `"google_ad_manager"` | Ad server type: `google_ad_manager` or `freewheel` |
| `GAM_ENABLED` | `bool` | `false` | Feature flag to enable GAM integration |
| `GAM_NETWORK_CODE` | `str` | `None` | GAM network code (numeric ID) |
| `GAM_JSON_KEY_PATH` | `str` | `None` | Path to GAM service account JSON key file |
| `GAM_APPLICATION_NAME` | `str` | `"AdSellerSystem"` | Application name for GAM API requests |
| `GAM_API_VERSION` | `str` | `"v202505"` | GAM SOAP API version |
| `GAM_DEFAULT_TRAFFICKER_ID` | `str` | `None` | Default trafficker user ID for order creation |
| `FREEWHEEL_ENABLED` | `bool` | `false` | Feature flag to enable FreeWheel integration |
| `FREEWHEEL_NETWORK_ID` | `str` | `None` | Publisher network/account ID in FreeWheel |
| `FREEWHEEL_INVENTORY_MODE` | `str` | `"deals_only"` | `"deals_only"` (only pre-configured deals) or `"full"` (all inventory) |
| `FREEWHEEL_SH_MCP_URL` | `str` | `None` | Streaming Hub MCP endpoint URL |
| `FREEWHEEL_SH_OAUTH_CLIENT_ID` | `str` | `None` | Optional pre-registered SH OAuth client ID (auto-register if omitted) |
| `FREEWHEEL_SH_OAUTH_CLIENT_NAME` | `str` | `"Ad Seller Agent"` | SH OAuth dynamic registration display name |
| `FREEWHEEL_SH_OAUTH_REDIRECT_URI` | `str` | `"http://127.0.0.1:8765/callback"` | SH local OAuth callback URI |
| `FREEWHEEL_SH_OAUTH_SCOPE` | `str` | `"api"` | SH OAuth scope |
| `FREEWHEEL_SH_OAUTH_TOKEN_PATH` | `str` | `"~/.config/ad-seller/freewheel-sh-oauth.json"` | SH token state file |
| `FREEWHEEL_BC_MCP_URL` | `str` | `None` | Buyer Cloud MCP endpoint URL (e.g. `https://bcmcp.freewheel.com`) |
| `FREEWHEEL_BC_OAUTH_CLIENT_ID` | `str` | `None` | Optional pre-registered BC OAuth client ID (auto-register if omitted) |
| `FREEWHEEL_BC_OAUTH_CLIENT_NAME` | `str` | `"Ad Seller Agent"` | BC OAuth dynamic registration display name |
| `FREEWHEEL_BC_OAUTH_REDIRECT_URI` | `str` | `"http://127.0.0.1:8766/callback"` | BC local OAuth callback URI |
| `FREEWHEEL_BC_OAUTH_SCOPE` | `str` | `"api"` | BC OAuth scope |
| `FREEWHEEL_BC_OAUTH_TOKEN_PATH` | `str` | `"~/.config/ad-seller/freewheel-bc-oauth.json"` | BC token state file |

Run these once to bootstrap browser-based authentication:

```bash
ad-seller freewheel-login --provider sh
ad-seller freewheel-login --provider bc
```

## SSP Connector Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `SSP_CONNECTORS` | `str` | `""` | Comma-separated list of SSPs: `pubmatic,index_exchange,magnite` |
| `SSP_ROUTING_RULES` | `str` | `""` | Routing rules: `ctv:pubmatic,display:index_exchange` |
| `PUBMATIC_MCP_URL` | `str` | `None` | PubMatic MCP endpoint (e.g., `https://mcp.pubmatic.com/sses`) |
| `PUBMATIC_API_KEY` | `str` | `None` | PubMatic API key |
| `INDEX_EXCHANGE_API_URL` | `str` | `None` | Index Exchange REST API FQDN only (no path), e.g. `https://app.indexexchange.com` — the connector applies path prefixes per-endpoint |
| `INDEX_EXCHANGE_API_KEY` | `str` | `None` | Keycloak JWT bearer token (not a static API key — expires and must be refreshed) |
| `MAGNITE_API_URL` | `str` | `None` | Magnite REST API URL |
| `MAGNITE_API_KEY` | `str` | `None` | Magnite API key |

## Inventory Sync Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `INVENTORY_SYNC_ENABLED` | `bool` | `false` | Enable periodic background inventory sync |
| `INVENTORY_SYNC_INTERVAL_MINUTES` | `int` | `60` | How often to sync (minutes) |
| `INVENTORY_SYNC_INCLUDE_ARCHIVED` | `bool` | `false` | Include archived ad units in sync |

## LLM Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DEFAULT_LLM_MODEL` | `str` | `"anthropic/claude-sonnet-5-5"` | Model for specialist agents (pricing, negotiation, etc.) |
| `MANAGER_LLM_MODEL` | `str` | `"anthropic/claude-opus-4-8"` | Model for manager/orchestrator agents |
| `LLM_TEMPERATURE` | `float` | `0.3` | LLM temperature (lower = more deterministic) |
| `LLM_MAX_TOKENS` | `int` | `4096` | Maximum tokens per LLM response |
| `OPENAI_COMPATIBLE_LLM_API_KEY` | `str` | `None` | API key for a [custom OpenAI-compatible endpoint](#custom-openai-compatible-endpoints) (optional — some endpoints don't require one) |
| `OPENAI_COMPATIBLE_LLM_API_BASE_URL` | `str` | `None` | Base URL for a custom OpenAI-compatible endpoint; when set, `DEFAULT_LLM_MODEL`/`MANAGER_LLM_MODEL` are sent as-is to that endpoint instead of being routed by provider prefix |

### Supported Providers

The seller agent uses CrewAI's native provider integrations via `provider/model-name` format. No code changes are required to switch providers. Install the matching extra (e.g., `pip install "crewai[anthropic]"` or `pip install "crewai[openai]"`).

| Provider | Model Format | API Key Variable | Install Extra |
|----------|-------------|-----------------|---------------|
| **Anthropic** (default) | `anthropic/claude-sonnet-5-5` | `ANTHROPIC_API_KEY` | `crewai[anthropic]` |
| **OpenAI** | `openai/gpt-4o` | `OPENAI_API_KEY` | `crewai[openai]` |
| **Google Gemini** | `gemini/gemini-2.5-flash` | `GOOGLE_API_KEY` | `crewai[gemini]` |
| **Azure OpenAI** | `azure/my-deployment` | `AZURE_API_KEY`, `AZURE_API_BASE` | `crewai[azure]` |
| **AWS Bedrock** | `bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0` | AWS credentials | `crewai[bedrock]` |

**Example — switching to OpenAI:**

```bash
# Install: pip install "crewai[openai]"
DEFAULT_LLM_MODEL=openai/gpt-4o
MANAGER_LLM_MODEL=openai/gpt-4o
OPENAI_API_KEY=sk-xxxxx
```

!!! note "Prompt Tuning"
    Agent prompts are tuned and tested with Claude models. Other providers work but may produce different quality results. If you switch providers, test negotiation and pricing flows to verify acceptable output quality.

For other providers, see the [CrewAI LLM documentation](https://docs.crewai.com/en/learn/litellm-removal-guide).

### Custom OpenAI-Compatible Endpoints

For endpoints that don't have one of the native provider prefixes above —
NVIDIA NIM, Ollama, HuggingFace TGI, vLLM, LM Studio, and similar — set
`OPENAI_COMPATIBLE_LLM_API_BASE_URL`. This pins the request to CrewAI's native OpenAI-compatible
client regardless of the model id's shape, so `DEFAULT_LLM_MODEL` /
`MANAGER_LLM_MODEL` should be set to the raw model id the endpoint expects
(no provider prefix). `OPENAI_COMPATIBLE_LLM_API_KEY` is optional — omit it for endpoints, such
as a local Ollama server, that don't require one.

**Example — NVIDIA NIM:**

```bash
OPENAI_COMPATIBLE_LLM_API_KEY=nvapi-xxxxx
OPENAI_COMPATIBLE_LLM_API_BASE_URL=https://integrate.api.nvidia.com/v1
DEFAULT_LLM_MODEL=meta/llama-3.1-70b-instruct
MANAGER_LLM_MODEL=meta/llama-3.1-70b-instruct
```

**Example — Ollama, local or self-hosted:**

```bash
OPENAI_COMPATIBLE_LLM_API_BASE_URL=http://localhost:11434/v1
DEFAULT_LLM_MODEL=llama3
MANAGER_LLM_MODEL=llama3
```

## Database & Storage

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DATABASE_URL` | `str` | `"sqlite:///./ad_seller.db"` | Database connection URL (SQLite or PostgreSQL) |
| `REDIS_URL` | `str` | `None` | Redis URL (for `redis` or `hybrid` storage) |
| `STORAGE_TYPE` | `str` | `"sqlite"` | Storage backend: `sqlite`, `redis`, or `hybrid` |
| `POSTGRES_POOL_MIN` | `int` | `2` | Minimum PostgreSQL connection pool size |
| `POSTGRES_POOL_MAX` | `int` | `10` | Maximum PostgreSQL connection pool size |

!!! tip "Hybrid Storage (Recommended for Production)"
    Set `STORAGE_TYPE=hybrid` with both `DATABASE_URL` (PostgreSQL) and `REDIS_URL` to route
    business data (products, deals, orders) to PostgreSQL and sessions/cache to Redis.
    See [Deployment](deployment.md) for details.

## Pricing Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DEFAULT_CURRENCY` | `str` | `"USD"` | The seller's pricing currency, as an ISO 4217 alpha-3 code (case-insensitive). See [Pricing currency](#pricing-currency) |
| `MIN_DEAL_VALUE` | `float` | `1000.0` | Minimum deal value |
| `DEFAULT_PRICE_FLOOR_CPM` | `float` | `10.0` | Global default price floor (CPM) |
| `ALLOW_ANONYMOUS_BUYER_WRITES` | `bool` | `false` | Let callers without an API key use quotes, proposals, negotiation, sessions, orders and change requests (REST and the matching MCP tools). Off: those routes answer 401 `authentication_required`. A compatibility switch, not a pricing control: see [Authentication](../api/authentication.md#buyer-write-surface) |

### Pricing currency

The seller prices in one currency, set by `DEFAULT_CURRENCY`. Products, packages, rate card entries, pricing, quotes and negotiation rounds are all labelled with it. Amounts are never converted between currencies:

- A rate card entry in another currency is rejected (HTTP 422 on `PUT /api/v1/rate-card`, an error result from the MCP `update_rate_card` tool). An entry with no `currency` takes the seller currency.
- A catalog row (CSV `currency` column) in another currency, or with an invalid code, is left out of the catalog and logged as an error.
- A stored package in another currency (for example one created before `DEFAULT_CURRENCY` changed) is left out of package listings, search and package detail, and logged as an error. It stays in storage unchanged. Packages stored without a currency were priced in USD.
- A buyer `target_cpm` on `POST /api/v1/quotes`, or a `buyer_price` on `POST /api/v1/negotiations/messages`, in another currency is rejected with HTTP 400 `unsupported_capability` (`capability: "currency:<code>"`).
- A `DEFAULT_CURRENCY` that isn't three letters (for example `EURO`) stops the seller at startup. The code is not checked against the ISO 4217 list, so use a real one.

Deals booked from a quote, a template or a curator are priced and stored in the seller currency, their OpenRTB `bidfloorcur` is that currency, and price text in rationales, counter-offers and errors uses it (`$12.50` for USD, `12.50 GBP` otherwise; currencies with no minor unit, such as `JPY` and `KRW`, print without decimals, `1200 JPY`). A deal's currency is fixed when it is booked:

- DSP exports (`GET /api/v1/deals/export`, all formats; `generic` adds a `currency` key to each deal) and the IAB Deals API push label each deal with its own stored currency. Deals stored before deals carried a currency are reported as USD, the only currency they could have been priced in.
- A migrated deal keeps the old deal's currency when it carries over the old price; a re-priced replacement is in the seller currency.
- A push or an SSP distribution of a stored deal uses that deal's currency. With an explicit `price` (push) or `cpm` (SSP), or with no stored deal, it uses the seller currency. Deals created by the activation flow are sent to the SSP, and created in the ad server, in their own currency; an IO line item is in the seller currency. The Index Exchange connector sends no currency with the deal, so its floor is read in whatever currency the Index Exchange account uses.

The bundled sample catalogs in `data/csv/samples/` are priced in USD. With any other `DEFAULT_CURRENCY` every sample row is left out, so the catalog is empty and the only sign is one error log per row. Use your own catalog, with a `currency` column in the seller currency or left blank.

Changing `DEFAULT_CURRENCY` does not relabel stored records. Re-enter the rate card and re-sync inventory in the new currency; stored rate card entries in the old currency are ignored.

## Yield Optimization

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `YIELD_OPTIMIZATION_ENABLED` | `bool` | `true` | Enable yield optimization engine |
| `PROGRAMMATIC_FLOOR_MULTIPLIER` | `float` | `1.2` | Floor multiplier for programmatic deals |
| `PREFERRED_DEAL_DISCOUNT_MAX` | `float` | `0.15` | Maximum discount for preferred deals (15%) |

## Feature Flags

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `GAM_ENABLED` | `bool` | `false` | Enable Google Ad Manager integration |
| `EVENT_BUS_ENABLED` | `bool` | `true` | Enable event publishing (required for approvals) |
| `APPROVAL_GATE_ENABLED` | `bool` | `false` | Enable human-in-the-loop approval gates |
| `AGENT_REGISTRY_ENABLED` | `bool` | `true` | Enable agent registry for A2A trust management |
| `API_KEY_AUTH_ENABLED` | `bool` | `true` | Enable API key authentication for buyers |
| `CREW_MEMORY_ENABLED` | `bool` | `false` | Enable CrewAI agent memory (conversation recall) — requires an embedder, see [CrewAI Configuration](#crewai-configuration) |
| `YIELD_OPTIMIZATION_ENABLED` | `bool` | `true` | Enable yield optimization engine |

## Agent Registry

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `AGENT_REGISTRY_ENABLED` | `bool` | `true` | Enable agent registry |
| `AGENT_REGISTRY_URL` | `str` | `"https://tools.iabtechlab.com/agent-registry"` | Primary IAB AAMP registry URL |
| `AGENT_REGISTRY_EXTRA_URLS` | `str` | `""` | Additional registry URLs (comma-separated) |
| `AUTO_APPROVE_REGISTERED_AGENTS` | `bool` | `true` | Auto-approve agents found in a registry |
| `REQUIRE_APPROVAL_FOR_UNREGISTERED` | `bool` | `true` | Require operator approval for unknown agents |

## Approval Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `APPROVAL_GATE_ENABLED` | `bool` | `false` | Enable approval gates |
| `APPROVAL_TIMEOUT_HOURS` | `int` | `24` | Hours before a pending approval expires |
| `APPROVAL_REQUIRED_FLOWS` | `str` | `""` | Comma-separated gate names requiring approval. Known: `proposal_decision` (see `APPROVAL_FLOWS` in `config/settings.py`; `set_approval_gates` rejects other names) |

## Session Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `SESSION_TTL_SECONDS` | `int` | `604800` | Session time-to-live in seconds (default: 7 days) |
| `SESSION_MAX_MESSAGES` | `int` | `200` | Maximum messages per session |

## CrewAI Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CREW_MEMORY_ENABLED` | `bool` | `false` | Enable agent memory (requires an embedder — see below) |
| `CREW_VERBOSE` | `bool` | `true` | Enable verbose CrewAI logging |
| `CREW_MAX_ITERATIONS` | `int` | `15` | Maximum iterations per crew run |

### Memory requires an embedder

`CREW_MEMORY_ENABLED` defaults to `false` because CrewAI's built-in memory
needs an embedding provider, and the shipped defaults (Anthropic-only API key)
don't configure one. Enabling memory without an embedder makes every
`search_memory` call fail with `The CHROMA_OPENAI_API_KEY environment variable
is not set`. Before setting `CREW_MEMORY_ENABLED=true`, configure ONE of:

- `OPENAI_API_KEY` — CrewAI's default OpenAI embedder
- `CHROMA_OPENAI_API_KEY` — passed directly to Chroma's OpenAI embedder
- `BEDROCK_AGENTCORE_MEMORY_ID` — AgentCore deployments only; memory is backed
  by `patches/crewai_agentcore_memory.py` (AgentCore Memory), so no OpenAI
  embedder is needed on that path

If `CREW_MEMORY_ENABLED=true` but none of these is present, the app logs one
clear warning at startup and runs with memory disabled for the process,
instead of failing on every memory call.

## API Key Authentication

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `API_KEY_AUTH_ENABLED` | `bool` | `true` | Enable API key authentication |
| `API_KEY_DEFAULT_EXPIRY_DAYS` | `int` | `None` | Default key expiry in days (`None` = never expires) |

---

## Complete Example `.env` File

```bash
# =============================================================================
# LLM Provider (set the key for your chosen provider)
# =============================================================================
ANTHROPIC_API_KEY=sk-ant-api03-xxxxxxxxxxxxxxxxxxxxx
# OPENAI_API_KEY=sk-xxxxx                   # For OpenAI / Azure
# COHERE_API_KEY=xxxxx                      # For Cohere

# =============================================================================
# Seller Identity
# =============================================================================
SELLER_ORGANIZATION_ID=pub-acme-001
SELLER_ORGANIZATION_NAME=Acme Media Group
SELLER_AGENT_NAME=Acme Seller Agent
SELLER_AGENT_URL=https://seller.acme-media.com

# =============================================================================
# Ad Server (Google Ad Manager)
# =============================================================================
AD_SERVER_TYPE=google_ad_manager
GAM_ENABLED=true
GAM_NETWORK_CODE=12345678
GAM_JSON_KEY_PATH=/etc/secrets/gam-service-account.json
GAM_APPLICATION_NAME=AcmeSellerAgent
GAM_API_VERSION=v202505
# GAM_DEFAULT_TRAFFICKER_ID=111222333  # Optional

# =============================================================================
# LLM
# =============================================================================
DEFAULT_LLM_MODEL=anthropic/claude-sonnet-5-5
MANAGER_LLM_MODEL=anthropic/claude-opus-4-8
LLM_TEMPERATURE=0.3
LLM_MAX_TOKENS=4096

# =============================================================================
# Storage
# =============================================================================
STORAGE_TYPE=sqlite                                    # sqlite, redis, hybrid
DATABASE_URL=sqlite:///./ad_seller.db
# DATABASE_URL=postgresql+asyncpg://seller:seller@localhost:5432/ad_seller  # For Postgres/hybrid
# REDIS_URL=redis://localhost:6379/0                   # For redis or hybrid mode
# POSTGRES_POOL_MIN=2
# POSTGRES_POOL_MAX=10

# =============================================================================
# Pricing
# =============================================================================
DEFAULT_CURRENCY=USD
MIN_DEAL_VALUE=1000.0
DEFAULT_PRICE_FLOOR_CPM=10.0

# =============================================================================
# Yield Optimization
# =============================================================================
YIELD_OPTIMIZATION_ENABLED=true
PROGRAMMATIC_FLOOR_MULTIPLIER=1.2
PREFERRED_DEAL_DISCOUNT_MAX=0.15

# =============================================================================
# Feature Flags
# =============================================================================
EVENT_BUS_ENABLED=true
APPROVAL_GATE_ENABLED=false
AGENT_REGISTRY_ENABLED=true
API_KEY_AUTH_ENABLED=true
CREW_MEMORY_ENABLED=false

# =============================================================================
# Agent Registry
# =============================================================================
AGENT_REGISTRY_URL=https://tools.iabtechlab.com/agent-registry
# AGENT_REGISTRY_EXTRA_URLS=https://other-registry.example.com
AUTO_APPROVE_REGISTERED_AGENTS=true
REQUIRE_APPROVAL_FOR_UNREGISTERED=true

# =============================================================================
# Approval Gates
# =============================================================================
# APPROVAL_GATE_ENABLED=true
# APPROVAL_TIMEOUT_HOURS=24
# APPROVAL_REQUIRED_FLOWS=proposal_decision

# =============================================================================
# Sessions
# =============================================================================
SESSION_TTL_SECONDS=604800
SESSION_MAX_MESSAGES=200

# =============================================================================
# Protocol
# =============================================================================
DEFAULT_PROTOCOL=opendirect21
OPENDIRECT_BASE_URL=http://localhost:3000
```

---

## Roadmap

!!! note "Planned Configuration Improvements"
    Future releases plan to add:

    - Runtime configuration API (update settings without restart)
    - Per-product pricing overrides via API
    - Config validation and health-check endpoint
    - Secret management integration (AWS Secrets Manager, HashiCorp Vault)
    - FreeWheel ad server integration

    These improvements are planned for a future release.
