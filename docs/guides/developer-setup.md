# Developer Setup Guide

Set up the seller agent infrastructure, connect to ad servers and SSPs, and generate the config file for your business team to use in Claude Desktop.

## Prerequisites

- Python 3.11+
- Docker (for deployment)
- Ad server credentials (GAM service account JSON or FreeWheel MCP URL)
- SSP API keys (optional: PubMatic, Index Exchange, Magnite)
- Anthropic API key

## Step 1: Deploy the Seller Agent

```bash
# Clone and install
git clone https://github.com/IABTechLab/seller-agent.git
cd seller-agent
pip install -e .

# Or with Docker
cd infra/docker
docker compose up
```

## Step 2: Configure Environment

Create a `.env` file:

```env
# Required
ANTHROPIC_API_KEY=sk-ant-...

# Seller Identity
SELLER_ORGANIZATION_NAME=Your Publisher Name
SELLER_ORGANIZATION_ID=your-org-id
SELLER_DOMAIN=your-domain.com

# Storage (SQLite for dev, Postgres for prod)
STORAGE_TYPE=sqlite
DATABASE_URL=sqlite:///./ad_seller.db
```

## Step 3: Connect Ad Server

### Option A: Google Ad Manager

```env
AD_SERVER_TYPE=google_ad_manager
GAM_ENABLED=true
GAM_NETWORK_CODE=12345678
GAM_JSON_KEY_PATH=/path/to/service-account.json
GAM_APPLICATION_NAME=YourPublisher
```

### Option B: FreeWheel

```env
AD_SERVER_TYPE=freewheel
FREEWHEEL_ENABLED=true
FREEWHEEL_SH_MCP_URL=https://shmcp.freewheel.com
FREEWHEEL_NETWORK_ID=your-network-id
# Inventory mode: "deals_only" (default, safer) or "full"
FREEWHEEL_INVENTORY_MODE=deals_only
```

### Option C: No Ad Server (Mock Inventory)

Skip this step — the agent will create mock inventory for testing.

## Step 4: Connect SSPs (Optional)

```env
# Enable SSPs (comma-separated)
SSP_CONNECTORS=pubmatic,index_exchange

# PubMatic (MCP)
PUBMATIC_MCP_URL=https://mcp.pubmatic.com/sses
PUBMATIC_API_KEY=your-pubmatic-key

# Index Exchange (REST) — FQDN only, no path; the connector applies /api/deals itself
INDEX_EXCHANGE_API_URL=https://app.indexexchange.com
INDEX_EXCHANGE_SERVICE_ACCOUNT_ID=your-service-account-id
INDEX_EXCHANGE_SERVICE_ACCOUNT_SECRET=your-service-account-secret

# Routing rules (optional)
SSP_ROUTING_RULES=ctv:pubmatic,display:index_exchange
```

## Step 5: Start the Server

```bash
uvicorn ad_seller.interfaces.api.main:app --host 0.0.0.0 --port 8000
```

Verify: `curl http://localhost:8000/health`

## Step 6: Generate Operator Credentials

The admin REST/MCP surface requires an **operator** API key. Mint the first one with the CLI (writes directly to storage — no HTTP auth needed):

```bash
# Same .env / storage config as the running server
ad-seller create-operator-key --label "Primary operator"
```

Save the printed API key — it is shown only once. Subsequent operator keys can be minted via `POST /auth/api-keys/operator` using this credential. List with `ad-seller list-operator-keys`; revoke out-of-band with `ad-seller delete-operator-key --label "Primary operator"` (or `--key-id ...`). Buyer keys for agents go through `POST /auth/api-keys`. See [Authentication](../api/authentication.md).

## Step 7: Give Your Team a Way to Connect

**Server on a public HTTPS URL:** your team adds it in Claude as a custom connector (**Customize > Connectors > Add custom connector**) with the URL `https://your-server.example.com/mcp/`, signing in with the operator key from Step 6 as an **API key** sent as **Authorization: Bearer**. Claude connects from Anthropic's cloud, so the URL must be reachable from the internet on the standard HTTPS port.

**Server on `localhost` or a private network:** create a `claude_desktop_config.json` that runs the [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) bridge (needs Node.js 20.18.1 or newer):

```json
{
  "mcpServers": {
    "seller-agent": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote@0.18.1",
        "https://your-server.example.com/mcp/",
        "--header",
        "Authorization:${AUTH_HEADER}"
      ],
      "env": {
        "AUTH_HEADER": "Bearer <operator-api-key-from-step-6>"
      }
    }
  }
}
```

> Keep the trailing slash on `/mcp/`. For a host other than `localhost` use HTTPS, or add `--allow-http` on a trusted private network only. The header is written without spaces, with the value in `env`, because Claude Desktop on Windows splits `args` that contain spaces. Don't use `uvx mcp-remote`: `mcp-remote` is a Node.js package, and the PyPI package with that name is an unrelated empty placeholder.

## Step 8: Hand Off

Give the connector URL, or the `claude_desktop_config.json` file, to your publisher operations team, with an operator key for each person. Mint one per person with `POST /auth/api-keys/operator` rather than sharing the Step 6 key, so one person's key can be revoked without locking everyone out. They'll connect Claude and complete the business setup (media kit, pricing, approval gates, buyer registration) through the interactive wizard.

See [Claude Desktop Setup Guide](claude-desktop-setup.md) for their instructions.

## Trigger Initial Inventory Sync

```bash
curl -X POST http://localhost:8000/api/v1/inventory-sync/trigger \
  -H "Authorization: Bearer <operator-api-key-from-step-6>"
```

This pulls inventory from your ad server so the business team has packages to work with in the wizard.
