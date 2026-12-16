# Claude Setup Guide (Desktop & Web)

Connect your seller agent to Claude Desktop or Claude on the web for conversational management of your media kit, pricing, deals, and buyer relationships.

## Prerequisites

Your developer should have already:
- Deployed the seller agent server
- Connected your ad server (GAM or FreeWheel)
- Connected SSPs (PubMatic, Index Exchange, etc.)
- Generated an operator API key for you

If not, see the [Developer Setup Guide](developer-setup.md) first.

## Step 1: Connect Claude to the Seller Agent

Pick the option that matches where the seller agent runs:

- **Option A — custom connector:** the seller agent is on a public HTTPS URL. Works in Claude Desktop and on claude.ai.
- **Option B — local bridge:** the seller agent is on `localhost` or a private network. Claude Desktop only.

Either way you need an **operator API key** (minted with `ad-seller create-operator-key`; see [Developer Setup](developer-setup.md) and [Authentication](../api/authentication.md)). The admin tools reject calls without one.

### Option A: Custom Connector (Remote Server)

1. In Claude Desktop or on [claude.ai](https://claude.ai), open **Customize > Connectors**.
2. Click **+ Add**, then **Add custom connector**.
3. Enter the seller agent's MCP URL, for example `https://your-publisher.example.com/mcp/` (keep the trailing slash).
4. For sign-in, choose **API key**, paste your operator key, and set **Send as** to **Authorization: Bearer**.
5. Click **Add**. Then enable the connector in a chat from the **+** menu at the bottom left of the chat box, under **Connectors**.

On Team and Enterprise plans an owner adds the connector under **Organization settings > Connectors**, and members then click **Connect** under **Customize > Connectors**. Free plans allow one custom connector.

> **The server must be reachable from the internet.** Claude connects to custom connectors from Anthropic's cloud, not from your computer. The URL must be public HTTPS on the standard port (443): `localhost`, a VPN or private network, or a URL with a port such as `:8000` won't connect. For those, use Option B. (A server behind a firewall can also allow Anthropic's [published IP addresses](https://platform.claude.com/docs/en/api/ip-addresses) instead.)

See Anthropic's [custom connector guide](https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp) for the current menus.

### Option B: Local Bridge (Claude Desktop Only)

Claude Desktop's config file starts **local commands** that it talks to over stdio. The seller agent serves MCP over HTTP, so the config runs [`mcp-remote`](https://www.npmjs.com/package/mcp-remote), a small bridge that connects the two and adds your operator key to every request. It needs Node.js 20.18.1 or newer: on Node.js 18 it crashes at start-up with `ReferenceError: File is not defined`. Claude Desktop uses the system Node.js on your `PATH`; check it with `node --version`.

1. Start the seller agent: `uvicorn ad_seller.interfaces.api.main:app --port 8000`.
2. In Claude Desktop, open **Settings > Developer > Edit Config** (open Settings from the Claude menu in the menu bar; newer versions also list local MCP servers under **Settings > Desktop app**). This opens `claude_desktop_config.json`:
   - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
   - Windows: `%APPDATA%\Claude\claude_desktop_config.json`
3. Add:

```json
{
  "mcpServers": {
    "seller-agent": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote@0.18.1",
        "http://localhost:8000/mcp/",
        "--header",
        "Authorization:${AUTH_HEADER}"
      ],
      "env": {
        "AUTH_HEADER": "Bearer <operator-api-key>"
      }
    }
  }
}
```

4. Save, then quit and reopen Claude Desktop.

Notes:

- **Keep the trailing slash** on `/mcp/`. Bare `/mcp` returns a redirect that some clients don't follow.
- **Why the key is in `env`:** Claude Desktop on Windows doesn't escape spaces inside `args`, so `"Authorization: Bearer <key>"` would be split apart. Writing `Authorization:${AUTH_HEADER}` (no spaces) with the value in `env` works on every platform. To keep the key out of the process list as well, put `Authorization: Bearer <key>` in a file readable only by you (`chmod 600 headers.txt`) and pass `--header-file /absolute/path/to/headers.txt` instead.
- **Pinned version:** the config pins `mcp-remote@0.18.1`, the version these steps were tested with, so a new release can't change the setup or its Node.js requirement unnoticed. To upgrade, change the version and check it still connects.
- **Other hosts:** for a server that isn't on `localhost`, use its `https://` URL. To use plain `http://` on a trusted private network, add `--allow-http`; `mcp-remote` says to use it only where traffic can't be intercepted.
- **What doesn't work:** a config entry that runs `uvicorn` directly (uvicorn serves HTTP and never answers on stdio), `uvx mcp-remote` (`mcp-remote` is a Node.js package; the PyPI package with that name is an unrelated empty placeholder), or `url`/`headers` keys in `claude_desktop_config.json` (not a documented Claude Desktop format; use Option A or this bridge).

## Step 2: First-Run Setup Wizard

Start the guided configuration wizard: with the seller agent's connector enabled in a chat, run its **setup** prompt, or just ask Claude to "run the seller agent setup".

> **Claude**: "Welcome! Your seller agent is deployed and connected to your ad server. Let's set up the business configuration. I'll walk you through 8 steps — you can skip any step to accept defaults."

### Step 1: Publisher Identity

> **You**: "We're ESPN Digital"
>
> **Claude**: "Got it. I've set your publisher name to 'ESPN Digital'. What's your primary domain?"
>
> **You**: "espn.com"

### Step 2: Agent Behavior

> **Claude**: "Your seller agent has a 3-level AI hierarchy. The top-level Inventory Manager optimizes for your business goals. What should it prioritize?"
>
> **You**: "Maximize yield but maintain a $15 floor on CTV"

### Step 3: Media Kit

> **Claude**: "I found 24 inventory packages synced from your ad server. Here are the top ones: [list]. Want to customize these or create new packages?"
>
> **You**: "Feature the CTV Sports package and the Premium Video bundle"

### Step 4: Pricing Rules

> **Claude**: "Your current rate card: CTV $35, Video $25, Display $12. Want to adjust?"
>
> **You**: "Raise CTV to $40 and set a 15% discount for advertiser-tier buyers"

### Step 5: Approval Gates

> **Claude**: "Want to approve deals before they go live, or auto-approve?"
>
> **You**: "Auto-approve deals under $50 CPM from preferred buyers. Require approval for everything else."

### Step 6: Buyer Agents

> **Claude**: "Who should be allowed to buy from you?"
>
> **You**: "Register GroupM's buyer agent and set them as preferred"

### Step 7: Curators

> **Claude**: "Agent Range is set up to curate deals. Want to add any other curation partners?"
>
> **You**: "No, just Agent Range for now"

### Step 8: Review & Launch

> **Claude**: "Here's your complete setup: [summary]. Everything looks good. Your seller agent is live!"

## Available Prompts

The seller agent publishes these as MCP prompts. Where your Claude client lists a connector's prompts, pick one there. You can also just ask in plain language ("show my pending approvals").

| Prompt | What it does |
|---------|-------------|
| `setup` | Run the guided setup wizard (first-time or reconfigure) |
| `status` | Check configuration and system health |
| `inventory` | See your products and media kit packages |
| `deals` | Full report on all deal activity |
| `queue` | Inbound items waiting for your action |
| `new-deal` | Create a new deal step by step |
| `configure` | Manage event bus flows, approval gates, guard conditions |
| `buyers` | See which buyer agents are accessing your inventory |
| `help` | List all available capabilities |

---

## Day-to-Day Operations

After setup, use Claude Desktop to manage your seller agent:

### Deals
- "Create a PMP deal for GroupM at $28 CPM for CTV"
- "How is deal DEMO-ABC123 performing?"
- "Push that deal to PubMatic"
- "Deprecate deal DEMO-OLD because fill rate is too low"
- "Show me the lineage for deal DEMO-XYZ"

### Media Kit
- "Show me my media kit"
- "Create a new Premium Sports package"
- "What do buyers see when they browse my inventory?"

### Pricing
- "What's my current rate card?"
- "Update CTV floor to $45 CPM"
- "What price does an agency-tier buyer get for video?"

### Approvals
- "Show pending approvals"
- "Approve the GroupM proposal"
- "Reject the deal from unregistered-agent-123"

### Buyer Management
- "Who's connected to my seller agent?"
- "Set Havas as an approved buyer"
- "Block unknown-agent-456"

### Troubleshooting
- "Troubleshoot deal XYZ on PubMatic"
- "Why is my CTV fill rate low?"
- "Show me my SSP routing rules"

## Also Works With

The same MCP endpoint works with other AI platforms:

- **[ChatGPT](chatgpt-setup.md)** — via Developer Mode Apps & Connectors
- **[OpenAI Codex](chatgpt-setup.md#openai-codex)** — via `config.toml`
- **[Cursor](chatgpt-setup.md#cursor)** — via `.cursor/mcp.json`
- **[Windsurf](chatgpt-setup.md#windsurf)** — via MCP Marketplace
