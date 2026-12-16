# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""CLI interface for seller operations.

Provides commands for:
- Setting up products
- Viewing catalog
- Processing proposals
- Generating deals
- Checking status
"""

import asyncio
from typing import Optional

# Load .env file before any other imports that might need env vars
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))

import typer  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402

app = typer.Typer(
    name="ad-seller",
    help="Ad Seller System CLI - Manage publisher inventory and deals",
)
console = Console()


def _fmt_cpm(value) -> str:
    """Format a CPM in the seller currency; unpriced products show 'on request'."""
    from ...models.currency import format_price, seller_currency

    return format_price(value, seller_currency()) if value is not None else "on request"


@app.command()
def init(
    organization_name: str = typer.Option(
        "My Publisher",
        "--name",
        "-n",
        help="Seller organization name",
    ),
):
    """Initialize the seller system and set up default products."""
    from ...services import catalog_service
    from ...services.catalog_service import _run_blocking

    console.print(Panel("Initializing Ad Seller System...", title="Setup"))

    # Read the default catalog from the single cached service source (EP-3.2)
    # rather than spinning up ProductSetupFlow / an OpenDirect MCP session.
    # Bridged via _run_blocking since this Typer command is synchronous but
    # the catalog accessor is async (AI-6: live reads for synced ad servers;
    # also applies inventory-type overrides).
    products = _run_blocking(catalog_service.get_static_product_catalog())["products"]

    console.print(f"[green]✓[/green] Organization '{organization_name}' initialized")
    console.print(f"[green]✓[/green] Created {len(products)} default products")

    # Show products
    table = Table(title="Product Catalog")
    table.add_column("Product ID")
    table.add_column("Name")
    table.add_column("Type")
    table.add_column("Base CPM")

    for product in products.values():
        table.add_row(
            product.product_id,
            product.name,
            product.inventory_type,
            _fmt_cpm(product.base_cpm),
        )

    console.print(table)


@app.command()
def catalog():
    """View the product catalog."""
    from ...services import catalog_service
    from ...services.catalog_service import _run_blocking

    products = _run_blocking(catalog_service.get_static_product_catalog())["products"]

    table = Table(title="Product Catalog")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Type", style="yellow")
    table.add_column("Base CPM", style="green")
    table.add_column("Floor CPM", style="red")
    table.add_column("Deal Types")

    for product in products.values():
        deal_types = ", ".join(dt.value[:2].upper() for dt in product.supported_deal_types)
        table.add_row(
            product.product_id,
            product.name,
            product.inventory_type,
            _fmt_cpm(product.base_cpm),
            _fmt_cpm(product.floor_cpm),
            deal_types,
        )

    console.print(table)


@app.command()
def price(
    product_id: str = typer.Argument(..., help="Product ID to get pricing for"),
    tier: str = typer.Option(
        "public", "--tier", "-t", help="Buyer tier: public, agency, advertiser"
    ),
    volume: int = typer.Option(0, "--volume", "-v", help="Impression volume for discounts"),
):
    """Get pricing for a product based on buyer tier."""
    from ...models.buyer_identity import AccessTier, BuyerContext, BuyerIdentity
    from ...services import catalog_service, quote_service
    from ...services.catalog_service import _run_blocking

    # Product from the single cached catalog source (EP-3.2)
    products = _run_blocking(catalog_service.get_static_product_catalog())["products"]

    product = products.get(product_id)
    if not product:
        console.print(f"[red]Product not found: {product_id}[/red]")
        raise typer.Exit(1)

    # Create buyer context
    tier_map = {
        "public": AccessTier.PUBLIC,
        "seat": AccessTier.SEAT,
        "agency": AccessTier.AGENCY,
        "advertiser": AccessTier.ADVERTISER,
    }
    access_tier = tier_map.get(tier.lower(), AccessTier.PUBLIC)

    identity = BuyerIdentity()
    if access_tier == AccessTier.AGENCY:
        identity.agency_id = "test-agency"
    elif access_tier == AccessTier.ADVERTISER:
        identity.agency_id = "test-agency"
        identity.advertiser_id = "test-advertiser"

    context = BuyerContext(
        identity=identity,
        is_authenticated=access_tier != AccessTier.PUBLIC,
    )

    # Pricing via the SAME quote_service the REST /pricing route uses,
    # which consults the operator rate card before catalog defaults
    # (issue #69). Unpriced products (no base/floor CPM, and no matching
    # rate card entry) surface the honest 422 as a readable CLI message
    # rather than a traceback.
    from fastapi import HTTPException

    try:
        pricing = asyncio.run(
            quote_service.get_pricing(
                product_id=product_id,
                product=product,
                buyer_context=context,
                volume=volume,
            )
        )
    except HTTPException as exc:
        console.print(f"[red]{exc.detail}[/red]")
        raise typer.Exit(1)

    console.print(Panel(f"Pricing for [cyan]{product.name}[/cyan]", title="Pricing"))
    console.print(f"Buyer Tier: [yellow]{context.effective_tier.value}[/yellow]")
    console.print(f"Base Price: {_fmt_cpm(pricing['base_price'])} CPM")
    console.print(f"Tier Discount: {pricing['tier_discount'] * 100:.0f}%")
    console.print(f"Volume Discount: {pricing['volume_discount'] * 100:.1f}%")
    console.print(f"[green]Final Price: {_fmt_cpm(pricing['final_price'])} CPM[/green]")
    console.print(f"\nRationale: {pricing['rationale']}")


@app.command()
def deal(
    buyer_request: str = typer.Argument(..., help="Natural language deal request"),
    agency: Optional[str] = typer.Option(None, "--agency", "-a", help="Agency ID"),
    advertiser: Optional[str] = typer.Option(None, "--advertiser", help="Advertiser ID"),
):
    """Process a deal request."""
    from ...flows import DealRequestFlow
    from ...models.buyer_identity import BuyerContext, BuyerIdentity

    # Create buyer context
    identity = BuyerIdentity(
        agency_id=agency,
        advertiser_id=advertiser,
    )
    context = BuyerContext(
        identity=identity,
        is_authenticated=agency is not None,
    )

    console.print(Panel(f"Processing: [cyan]{buyer_request}[/cyan]", title="Deal Request"))

    flow = DealRequestFlow()
    result = flow.process_request(
        request_text=buyer_request,
        buyer_context=context,
    )

    if result["deal"]:
        console.print(result["response"])
    else:
        console.print(f"[yellow]{result['response']}[/yellow]")
    _close_storage()


@app.command()
def connect(
    url: str = typer.Option(
        "https://agentic-direct-server-hwgrypmndq-uk.a.run.app",
        "--url",
        "-u",
        help="OpenDirect server URL",
    ),
):
    """Test connection to OpenDirect server."""
    from ...clients import Protocol, UnifiedClient

    console.print(f"Connecting to [cyan]{url}[/cyan]...")

    async def test_connection():
        try:
            async with UnifiedClient(base_url=url, protocol=Protocol.OPENDIRECT_21) as client:
                result = await client.list_organizations()
                if result.success:
                    console.print("[green]✓ Connection successful![/green]")
                    orgs = result.data or []
                    console.print(f"Found {len(orgs)} organizations")
                else:
                    console.print(f"[red]✗ Connection failed: {result.error}[/red]")
        except Exception as e:
            console.print(f"[red]✗ Connection error: {e}[/red]")

    asyncio.run(test_connection())


@app.command("freewheel-login")
def freewheel_login(
    provider: str = typer.Option(
        "sh",
        "--provider",
        "-p",
        help="OAuth provider to bootstrap: sh (Streaming Hub) or bc (Buyer Cloud)",
    ),
    open_browser: bool = typer.Option(
        True,
        "--browser/--no-browser",
        help="Open the authorization URL in your default browser",
    ),
    timeout_seconds: int = typer.Option(
        300,
        "--timeout",
        help="Seconds to wait for the local OAuth callback",
    ),
):
    """Bootstrap FreeWheel OAuth (SH or BC) and store refresh/access tokens locally."""
    from ...clients.freewheel_oauth import FreeWheelOAuthManager
    from ...config import get_settings

    settings = get_settings()
    normalized_provider = provider.strip().lower()
    if normalized_provider not in {"sh", "bc"}:
        console.print("[red]Invalid provider. Use 'sh' or 'bc'.[/red]")
        raise typer.Exit(1)
    manager = FreeWheelOAuthManager.for_provider(settings, normalized_provider)

    console.print(
        Panel(
            f"Starting FreeWheel OAuth login for {manager.config.provider_name}...",
            title="FreeWheel",
        )
    )
    console.print(f"Callback URL: [cyan]{manager.config.redirect_uri}[/cyan]")

    try:
        state = asyncio.run(
            manager.bootstrap(open_browser=open_browser, timeout_seconds=timeout_seconds)
        )
    except Exception as exc:
        console.print(f"[red]FreeWheel OAuth login failed: {exc}[/red]")
        raise typer.Exit(1) from exc

    console.print(
        f"[green]✓ FreeWheel OAuth login complete ({manager.config.provider_name})[/green]"
    )
    console.print(f"Stored OAuth state in [cyan]{manager.token_path}[/cyan]")
    if state.expires_at:
        console.print(f"Access token expires at [cyan]{state.expires_at}[/cyan]")


@app.command("create-operator-key")
def create_operator_key(
    label: str = typer.Option(
        "Operator key",
        "--label",
        "-l",
        help="Human-readable label for the key",
    ),
    expires_in_days: Optional[int] = typer.Option(
        None,
        "--expires-in-days",
        "-e",
        help="Days until the key expires (default: never)",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help="Print only the key, for scripting (e.g. KEY=$(... --quiet))",
    ),
):
    """Mint an OPERATOR-role API key directly in storage (bootstrap).

    Operator keys are required for admin endpoints (API key management,
    rate card, agent trust, packages, inventory sync, deal push) and for
    admin MCP tools over HTTP. This command writes directly to storage —
    no network surface — so it is the safe way to create the FIRST
    operator key. Subsequent operator keys can be minted via
    POST /auth/api-keys/operator using an existing operator credential.
    """
    from ...auth.api_key_service import ApiKeyService
    from ...models.api_key import OperatorApiKeyCreateRequest
    from ...storage.factory import close_storage, get_storage

    async def _mint():
        try:
            storage = await get_storage()
            service = ApiKeyService(storage)
            return await service.create_operator_key(
                OperatorApiKeyCreateRequest(
                    label=label,
                    expires_in_days=expires_in_days,
                )
            )
        finally:
            await close_storage()

    try:
        response = asyncio.run(_mint())
    except Exception as exc:
        console.print(f"[red]Failed to create operator key: {exc}[/red]")
        raise typer.Exit(1) from exc

    if quiet is True:
        # Bare key on stdout so callers can capture it without parsing panels.
        # flush=True: command substitution makes stdout a pipe.
        print(response.api_key, flush=True)
        return

    console.print(Panel("Operator API key created", title="Bootstrap"))
    console.print(f"Key ID:  [cyan]{response.key_id}[/cyan]")
    console.print(f"Label:   {response.label}")
    if response.expires_at:
        console.print(f"Expires: {response.expires_at}")
    console.print(f"\n[bold]API key (shown once — store securely):[/bold]\n{response.api_key}")
    console.print(
        "\nUse it on admin endpoints and MCP:\n"
        "  Authorization: Bearer <key>   or   X-Api-Key: <key>\n"
        "Run this with the same storage config (.env) as the server so the\n"
        "key lands in the storage backend the server reads."
    )


@app.command("list-operator-keys")
def list_operator_keys(
    include_inactive: bool = typer.Option(
        False,
        "--include-inactive",
        "-a",
        help="Include revoked/expired operator keys",
    ),
):
    """List OPERATOR-role API keys (metadata only, no secrets).

    Reads directly from storage — same bootstrap surface as
    ``create-operator-key`` / ``delete-operator-key``. Secrets are never
    shown (they are only printed once at creation time).
    """
    from ...auth.api_key_service import ApiKeyService
    from ...storage.factory import close_storage, get_storage

    async def _list():
        try:
            storage = await get_storage()
            service = ApiKeyService(storage)
            return await service.list_operator_keys(include_inactive=include_inactive)
        finally:
            await close_storage()

    try:
        keys = asyncio.run(_list())
    except Exception as exc:
        console.print(f"[red]Failed to list operator keys: {exc}[/red]")
        raise typer.Exit(1) from exc

    if not keys:
        console.print("[yellow]No operator keys found.[/yellow]")
        if not include_inactive:
            console.print("Tip: pass --include-inactive to show revoked/expired keys.")
        return

    table = Table(title="Operator API Keys")
    table.add_column("Key ID", style="cyan")
    table.add_column("Label")
    table.add_column("Active")
    table.add_column("Created")
    table.add_column("Expires")
    table.add_column("Last used")
    table.add_column("Uses", justify="right")

    for info in keys:
        table.add_row(
            info.key_id,
            info.label or "",
            "[green]yes[/green]" if info.is_active else "[red]no[/red]",
            info.created_at.isoformat() if info.created_at else "",
            info.expires_at.isoformat() if info.expires_at else "never",
            info.last_used_at.isoformat() if info.last_used_at else "never",
            str(info.use_count),
        )

    console.print(table)


@app.command("delete-operator-key")
def delete_operator_key(
    label: Optional[str] = typer.Option(
        None,
        "--label",
        "-l",
        help="Label of the active operator key to revoke",
    ),
    key_id: Optional[str] = typer.Option(
        None,
        "--key-id",
        "-k",
        help="Key id to revoke (e.g. key-a1b2c3d4); takes precedence over --label",
    ),
):
    """Revoke an OPERATOR-role API key directly in storage (bootstrap).

    Soft-revokes the key so it can no longer authenticate, and frees its
    label for reuse by ``ad-seller create-operator-key``. Provide
    ``--key-id`` or ``--label`` (key-id wins if both are set). Buyer keys
    are refused — use ``DELETE /auth/api-keys/{key_id}`` for those.
    """
    from ...auth.api_key_service import ApiKeyService
    from ...storage.factory import close_storage, get_storage

    if not key_id and not label:
        console.print("[red]Provide --key-id or --label[/red]")
        raise typer.Exit(1)

    async def _revoke():
        try:
            storage = await get_storage()
            service = ApiKeyService(storage)
            return await service.delete_operator_key(key_id=key_id, label=label)
        finally:
            await close_storage()

    try:
        info = asyncio.run(_revoke())
    except Exception as exc:
        console.print(f"[red]Failed to delete operator key: {exc}[/red]")
        raise typer.Exit(1) from exc

    console.print(Panel("Operator API key revoked", title="Bootstrap"))
    console.print(f"Key ID:  [cyan]{info.key_id}[/cyan]")
    console.print(f"Label:   {info.label}")
    console.print(
        "\nThe key can no longer authenticate. Its label may be reused with\n"
        "`ad-seller create-operator-key --label ...`."
    )


def _close_storage() -> None:
    """Close the storage the flow opened, so the CLI process can exit."""
    from ...storage.factory import close_storage

    try:
        asyncio.run(close_storage())
    except Exception:  # noqa: BLE001 - best-effort cleanup at exit
        pass


@app.command()
def chat(
    agency: Optional[str] = typer.Option(None, "--agency", "-a", help="Buyer agency ID"),
    advertiser: Optional[str] = typer.Option(None, "--advertiser", help="Buyer advertiser ID"),
    seat: Optional[str] = typer.Option(None, "--seat", help="Buyer DSP seat ID"),
):
    """Start interactive chat mode for buyer interactions.

    Pass --agency/--advertiser/--seat to chat as that buyer (needed to
    create deals; without one the buyer is anonymous and can only browse).
    """
    from ...flows import DealRequestFlow
    from ...models.buyer_identity import BuyerContext, BuyerIdentity

    console.print(
        Panel(
            "Ad Seller Chat Interface\n"
            "Ask about inventory, pricing, or request deals.\n"
            "Type 'quit' to exit.",
            title="Welcome",
        )
    )

    identity = BuyerIdentity(agency_id=agency, advertiser_id=advertiser, seat_id=seat)
    context = BuyerContext(
        identity=identity,
        is_authenticated=any([agency, advertiser, seat]),
    )

    while True:
        try:
            user_input = console.input("\n[bold blue]You:[/bold blue] ")

            if user_input.lower() in ["quit", "exit", "q"]:
                console.print("[yellow]Goodbye![/yellow]")
                break

            if not user_input.strip():
                continue

            # Determine query type and route
            input_lower = user_input.lower()

            if any(word in input_lower for word in ["deal", "create", "book", "buy"]):
                flow = DealRequestFlow()
                result = flow.process_request(
                    request_text=user_input,
                    buyer_context=context,
                )
                console.print(f"\n[bold green]Seller:[/bold green] {result['response']}")
            else:
                # Discovery query
                console.print(
                    "\n[bold green]Seller:[/bold green] Let me help you with that inquiry..."
                )
                console.print("Available inventory types: Display, Video, CTV, Mobile App, Native")
                console.print(
                    "Ask about pricing, availability, or say 'create deal' to start a transaction."
                )

        except KeyboardInterrupt:
            console.print("\n[yellow]Goodbye![/yellow]")
            break

    _close_storage()


def main():
    """Console-script entrypoint: hard-exit after typer returns.

    Bypass telemetry/atexit hangs from transitive deps (crewai/chromadb/
    posthog/opentelemetry). See ``ad_seller._telemetry_shim``.
    """
    from ..._telemetry_shim import force_exit_after

    force_exit_after(app)()


if __name__ == "__main__":
    main()
