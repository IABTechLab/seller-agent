# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Product catalog service — the ONE source for the seller's default catalog.

Historically the default product list lived in two places:

1. ``ProductSetupFlow.create_default_products()`` — ran per request from
   several endpoints, which is expensive (initialize_setup →
   ensure_seller_organization spins up an OpenDirect MCP session that hangs
   in ``session.initialize()``).
2. A hardcoded duplicate in ``interfaces/api/main.py``
   (``_get_static_product_catalog``) used by read endpoints.

This module reconciles both into a single cached catalog source (EP-3.3):

- ``DEFAULT_PRODUCT_CONFIGS`` is the canonical default product data.
  ``ProductSetupFlow.create_default_products()`` now consumes it too.
- ``get_static_product_catalog()`` is the cached accessor used by API
  endpoints (via the ``interfaces.api.main._get_static_product_catalog``
  compat delegator, which tests patch/reset).

CSV mode (``AD_SERVER_TYPE=csv``): the catalog is built from the CSV
inventory in ``CSV_DATA_DIR`` instead of the static defaults, so
``GET /products`` (and everything else reading the catalog — avails,
pricing, package resolution) reflects what the seller actually has.
Product IDs come verbatim from the CSV ``id`` column: stable across
calls within a process (single-cache design, issue #34) and
deterministic across restarts, and identical to the ``product_id``s the
sync flow stamps on SYNCED package placements.
"""

import asyncio
import logging
import uuid
from typing import Any, Optional

from ..models.core import DealType, PricingModel

logger = logging.getLogger(__name__)

# Canonical default product list. Keeping the data here (instead of in the
# flow) avoids importing CrewAI plus the OpenDirect client chain just to
# read the catalog.
#
# the defaults declare realistic capacity caps
# (``maximum_impressions``), audience/content targeting dicts, and ONE
# deliberately unpriced product (no ``base_cpm``/``floor_cpm``) so the
# avails capping, availableTargeting, and 422-unpriceable paths exercise
# on the wire — not only against synthetic test products.
DEFAULT_PRODUCT_CONFIGS: list[dict[str, Any]] = [
    {
        "name": "Premium Display - Homepage",
        "description": "High-impact display on homepage",
        "inventory_type": "display",
        "base_cpm": 15.0,
        "floor_cpm": 10.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PREFERRED_DEAL,
        ],
        "supported_pricing_models": [PricingModel.CPM],
        # Homepage is a finite placement: ~5M monthly impressions.
        "maximum_impressions": 5_000_000,
        "content_targeting": {"section": ["homepage"]},
    },
    {
        "name": "Standard Display - ROS",
        "description": "Run of site display inventory",
        "inventory_type": "display",
        "base_cpm": 8.0,
        "floor_cpm": 5.0,
        "supported_deal_types": [DealType.PREFERRED_DEAL, DealType.PRIVATE_AUCTION],
        "supported_pricing_models": [PricingModel.CPM],
    },
    {
        "name": "Pre-Roll Video",
        "description": "In-stream pre-roll video ads",
        "inventory_type": "video",
        "base_cpm": 25.0,
        "floor_cpm": 18.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PREFERRED_DEAL,
        ],
        "supported_pricing_models": [PricingModel.CPM, PricingModel.CPCV],
    },
    {
        "name": "CTV Premium Streaming",
        "description": "Connected TV inventory on premium streaming apps",
        "inventory_type": "ctv",
        "base_cpm": 35.0,
        "floor_cpm": 28.0,
        "supported_deal_types": [DealType.PROGRAMMATIC_GUARANTEED],
        "supported_pricing_models": [PricingModel.CPM],
        # Premium streaming supply is capacity-constrained: ~20M monthly.
        "maximum_impressions": 20_000_000,
        "audience_targeting": {
            "demo": ["A18-49", "A25-54"],
            "geo": ["US"],
        },
        "content_targeting": {
            "genre": ["drama", "comedy", "sports", "news"],
            "content_rating": ["TV-PG", "TV-14"],
        },
    },
    {
        "name": "Mobile App Rewarded Video",
        "description": "User-initiated rewarded video in mobile apps",
        "inventory_type": "mobile_app",
        "base_cpm": 20.0,
        "floor_cpm": 15.0,
        "supported_deal_types": [DealType.PREFERRED_DEAL, DealType.PRIVATE_AUCTION],
        "supported_pricing_models": [PricingModel.CPM, PricingModel.CPCV],
    },
    {
        "name": "Native In-Feed",
        "description": "Native ads in content feeds",
        "inventory_type": "native",
        "base_cpm": 12.0,
        "floor_cpm": 8.0,
        "supported_deal_types": [DealType.PREFERRED_DEAL],
        "supported_pricing_models": [PricingModel.CPM, PricingModel.CPC],
    },
    # Linear TV — Direct seller (NBCU)
    {
        "name": "NBC Primetime :30",
        "description": "NBC broadcast primetime 30-second national spot",
        "inventory_type": "linear_tv",
        "base_cpm": 55.0,
        "floor_cpm": 40.0,
        "supported_deal_types": [DealType.PROGRAMMATIC_GUARANTEED],
        "supported_pricing_models": [PricingModel.CPM],
        # Primetime spot load is finite: ~12M impressions per flight.
        "maximum_impressions": 12_000_000,
    },
    {
        "name": "NBCU Cable Network :30 (Bravo/USA)",
        "description": "NBCU cable network 30-second spot across Bravo, USA, CNBC",
        "inventory_type": "linear_tv",
        "base_cpm": 22.0,
        "floor_cpm": 15.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PREFERRED_DEAL,
        ],
        "supported_pricing_models": [PricingModel.CPM],
    },
    {
        "name": "Telemundo Primetime :30",
        "description": "Telemundo Spanish-language primetime 30-second spot",
        "inventory_type": "linear_tv",
        "base_cpm": 18.0,
        "floor_cpm": 12.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PREFERRED_DEAL,
            DealType.PRIVATE_AUCTION,
        ],
        "supported_pricing_models": [PricingModel.CPM],
    },
    # Linear TV — MVPD operator (Comcast/Spectrum)
    {
        "name": "Comcast Local Avails — Top 10 DMAs",
        "description": "Comcast Xfinity local cable insertion avails in top 10 markets",
        "inventory_type": "linear_tv",
        "base_cpm": 15.0,
        "floor_cpm": 8.0,
        "supported_deal_types": [DealType.PREFERRED_DEAL, DealType.PRIVATE_AUCTION],
        "supported_pricing_models": [PricingModel.CPM],
    },
    {
        "name": "Comcast Addressable Linear — National",
        "description": "Comcast addressable linear TV with household-level targeting",
        "inventory_type": "linear_tv",
        "base_cpm": 55.0,
        "floor_cpm": 40.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PRIVATE_AUCTION,
        ],
        "supported_pricing_models": [PricingModel.CPM],
        "audience_targeting": {
            "geo": ["US"],
            "household_income": ["75k-100k", "100k+"],
            "presence_of_children": ["true", "false"],
        },
    },
    # Linear TV — Reseller/SSP (PubMatic/Magnite)
    {
        "name": "Programmatic Linear Reach — A25-54 Primetime",
        "description": "Aggregated primetime linear reach across multiple networks via SSP",
        "inventory_type": "linear_tv",
        "base_cpm": 30.0,
        "floor_cpm": 20.0,
        "supported_deal_types": [
            DealType.PROGRAMMATIC_GUARANTEED,
            DealType.PRIVATE_AUCTION,
        ],
        "supported_pricing_models": [PricingModel.CPM],
        "audience_targeting": {"demo": ["A25-54"], "daypart": ["primetime"]},
    },
    # Deliberately UNPRICED (no base_cpm/floor_cpm): pricing is on request,
    # so avails/quotes for it exercise the honest 422-unpriceable path on
    # the wire (never a fabricated price).
    {
        "name": "Digital Out-of-Home — Times Square Spectacular",
        "description": ("Iconic Times Square digital billboard takeover; pricing on request only"),
        "inventory_type": "dooh",
        "supported_deal_types": [DealType.PREFERRED_DEAL],
        "supported_pricing_models": [PricingModel.CPM],
        "content_targeting": {"venue": ["times_square"], "format": ["billboard"]},
    },
]

# Module-level cache. Product IDs are generated once and cached so that
# repeated reads return stable product_ids.
_CATALOG_CACHE: Optional[dict[str, Any]] = None


def product_from_config(cfg: dict[str, Any], product_id: str) -> Any:
    """Build a ``ProductDefinition`` from one default-config entry.

    The ONE config→product mapping, shared by
    :func:`build_static_product_catalog` and
    ``ProductSetupFlow.create_default_products`` so enrichment fields
    (caps, targeting, deliberate unpricing) cannot silently
    diverge between the two consumers.
    """
    from ..models.flow_state import ProductDefinition

    return ProductDefinition(
        product_id=product_id,
        name=cfg["name"],
        description=cfg.get("description"),
        inventory_type=cfg["inventory_type"],
        supported_deal_types=cfg["supported_deal_types"],
        supported_pricing_models=cfg["supported_pricing_models"],
        base_cpm=cfg.get("base_cpm"),
        floor_cpm=cfg.get("floor_cpm"),
        audience_targeting=cfg.get("audience_targeting"),
        content_targeting=cfg.get("content_targeting"),
        ad_product_targeting=cfg.get("ad_product_targeting"),
        minimum_impressions=cfg.get("minimum_impressions", 10000),
        maximum_impressions=cfg.get("maximum_impressions"),
    )


# linear/linear_tv and digital_video/video are intentional near-duplicates:
# declared values are kept verbatim for rate-card matching, so every per-type
# table (deal types, ad formats, device types, base CPM) needs both spellings.
_RECOGNISED_INVENTORY_TYPES = {
    "ctv",
    "video",
    "native",
    "mobile_app",
    "linear_tv",
    "display",
    "linear",
    "digital_video",
    "audio",
}

# Sold on daypart, CPP and GRP terms, which the CPM quote path can't carry.
LINEAR_INVENTORY_TYPES = frozenset({"linear_tv", "linear"})


def classify_inventory_type(item: Any) -> str:
    """Classify an ad server inventory item into an inventory type string.

    Canonical classification, shared by the catalog builder and
    ``ProductSetupFlow`` (which delegates here) so CSV-mode catalog
    products and sync-seeded products can never diverge.

    A declared ``raw["inventory_type"]`` wins outright over the
    name/ad_format/sizes guesses below it -- rate cards match on this
    value by exact string, so guessing wrong silently changes pricing.
    Every recognised value is trusted verbatim (never normalised to a
    different spelling), so two rows with the same declared value can
    never classify inconsistently against each other.
    """
    raw = getattr(item, "raw", None) or {}
    declared = str(raw.get("inventory_type") or "").strip().lower()
    if declared in _RECOGNISED_INVENTORY_TYPES:
        return declared
    if declared:
        logger.debug(
            "Ignoring unrecognised declared inventory_type %r for %s",
            declared,
            getattr(item, "id", None),
        )

    name_lower = item.name.lower() if hasattr(item, "name") else ""
    if "ctv" in name_lower or "ott" in name_lower or "connected" in name_lower:
        return "ctv"
    if "video" in name_lower or "preroll" in name_lower or "midroll" in name_lower:
        return "video"
    if "native" in name_lower or "feed" in name_lower:
        return "native"
    if "app" in name_lower or "mobile" in name_lower:
        return "mobile_app"
    if (
        "linear" in name_lower
        or "broadcast" in name_lower
        or "tv " in name_lower
        or "cable" in name_lower
    ):
        return "linear_tv"

    # Last resort: no declared type, no name signal (GAM/FreeWheel items
    # carry no `raw` at all).
    ad_formats = {str(fmt).lower() for fmt in raw.get("ad_formats", []) or []}
    if "video" in ad_formats:
        return "video"
    if "native" in ad_formats:
        return "native"
    return "display"


def infer_deal_types(inv_type: str) -> list[DealType]:
    """Infer supported deal types from inventory type (canonical mapping)."""
    return {
        "display": [DealType.PREFERRED_DEAL, DealType.PRIVATE_AUCTION],
        "video": [DealType.PROGRAMMATIC_GUARANTEED, DealType.PREFERRED_DEAL],
        "ctv": [DealType.PROGRAMMATIC_GUARANTEED],
        "mobile_app": [DealType.PREFERRED_DEAL, DealType.PRIVATE_AUCTION],
        "native": [DealType.PREFERRED_DEAL],
        "linear_tv": [DealType.PROGRAMMATIC_GUARANTEED, DealType.PREFERRED_DEAL],
        "linear": [DealType.PROGRAMMATIC_GUARANTEED, DealType.PREFERRED_DEAL],
        "digital_video": [DealType.PROGRAMMATIC_GUARANTEED, DealType.PREFERRED_DEAL],
        "audio": [DealType.PROGRAMMATIC_GUARANTEED, DealType.PREFERRED_DEAL],
    }.get(inv_type, [DealType.PREFERRED_DEAL])


def items_in_seller_currency(items: list[Any]) -> list[Any]:
    """Inventory items whose declared currency is the seller's.

    An item that declares no currency is kept and priced in the seller
    currency. An item declaring another currency, or an invalid code, is
    left out of the catalog and logged, so its price is never published
    under the wrong currency.
    """
    from ..models.currency import ensure_seller_currency

    kept = []
    for item in items:
        declared = (getattr(item, "raw", {}) or {}).get("currency")
        if declared:
            try:
                ensure_seller_currency(declared)
            except ValueError as exc:
                logger.error("Inventory item %s left out of the catalog: %s", item.id, exc)
                continue
        kept.append(item)
    return kept


def product_from_inventory_item(item: Any) -> Any:
    """Build a ``ProductDefinition`` from an ad server inventory item.

    The ONE item→product mapping, shared by :func:`build_csv_product_catalog`
    and ``ProductSetupFlow.sync_from_ad_server`` so the API catalog and the
    flow's seeded products carry identical ids, pricing, and taxonomy.

    ``product_id`` is the ad server item id verbatim (for CSV, the ``id``
    column of ``inventory.csv``) — deterministic across process restarts.

    When the ad server item carries no ``floor_price_cpm`` (AI-8: the
    common case for GAM/FreeWheel items), the fallback is the operator's
    configured ``default_price_floor_cpm`` rather than a hardcoded
    literal, so a publisher who raises their floor sees synced products
    respect it instead of silently undercutting it at a fixed $10.
    """
    from ..config import get_settings
    from ..models.flow_state import ProductDefinition

    raw = getattr(item, "raw", {}) or {}
    floor = raw.get("floor_price_cpm", get_settings().default_price_floor_cpm)
    inv_type = classify_inventory_type(item)
    return ProductDefinition(
        product_id=item.id,
        name=item.name,
        description=raw.get("description", ""),
        inventory_type=inv_type,
        supported_deal_types=infer_deal_types(inv_type),
        supported_pricing_models=[PricingModel.CPM],
        base_cpm=floor,
        floor_cpm=round(floor * 0.85, 2),
    )


def _run_blocking(coro: Any) -> Any:
    """Run a coroutine to completion from sync code.

    Works both outside any event loop (``asyncio.run``) and inside a
    running loop (endpoint threads) by delegating to a fresh loop in a
    worker thread. Only used for the one-time CSV catalog build.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _csv_mode_active() -> bool:
    """True when the configured ad server is the CSV adapter."""
    try:
        from ..config import get_settings

        return get_settings().ad_server_type == "csv"
    except Exception:  # pragma: no cover — settings unavailable in exotic envs
        logger.warning("Could not resolve settings; serving default catalog")
        return False


def build_csv_product_catalog() -> dict[str, Any]:
    """Build the product catalog from the CSV inventory (uncached).

    Reads ``CSV_DATA_DIR`` through the same ``CSVAdServerClient`` used by
    the sync flow (including connect-time schema validation), then maps
    each inventory item through :func:`product_from_inventory_item`.

    On any read/validation failure the default catalog is served instead
    (mirroring the sync flow's fallback-with-warning resilience) — the
    failure is logged loudly rather than taking down every catalog
    endpoint.
    """
    from ..clients.csv_adapter import CSVAdServerClient
    from ..config import get_settings

    data_dir = get_settings().csv_data_dir

    # limit=None: serve every row. The adapter default (100) silently
    # dropped the rest, while the sync (which reads every row) still built
    # packages that pointed at them.
    async def _load() -> list[Any]:
        client = CSVAdServerClient(data_dir=data_dir)
        async with client:
            return await client.list_inventory(limit=None)

    try:
        items = _run_blocking(_load())
    except Exception as exc:
        logger.warning(
            "CSV catalog build failed for %s (%s); falling back to the "
            "default catalog — /products will NOT reflect CSV inventory",
            data_dir,
            exc,
        )
        return build_static_product_catalog()

    products: dict[str, Any] = {}
    for item in items_in_seller_currency(items):
        product_def = product_from_inventory_item(item)
        products[product_def.product_id] = product_def

    logger.info("Built CSV product catalog: %d products from %s", len(products), data_dir)
    return {
        "products": products,
        "inventory_types": sorted({p.inventory_type for p in products.values()}),
    }


def build_static_product_catalog() -> dict[str, Any]:
    """Build a fresh catalog dict from ``DEFAULT_PRODUCT_CONFIGS`` (uncached).

    Returns ``{"products": {product_id: ProductDefinition}, "inventory_types": [...]}``
    with deterministic product IDs derived from each config's name, so every
    process (and every uvicorn worker) serves the same ids. Random per-process
    ids meant a list-then-get across two workers, or across a restart, could
    404 on an id the server itself had just returned (issue #34).
    """
    products: dict[str, Any] = {}
    for cfg in DEFAULT_PRODUCT_CONFIGS:
        stable = uuid.uuid5(uuid.NAMESPACE_URL, f"ad-seller-product:{cfg['name']}")
        product_def = product_from_config(cfg, f"prod-{stable.hex[:8]}")
        products[product_def.product_id] = product_def

    inventory_types = sorted({p.inventory_type for p in products.values()})

    return {
        "products": products,
        "inventory_types": inventory_types,
    }


def _real_ad_server_configured(settings: Any) -> bool:
    """True when a real (non-CSV) ad server is configured (AI-6).

    Mirrors ``ProductSetupFlow.sync_from_ad_server``'s own "is this a real
    ad server, not the mock/dev fallback" condition, minus the CSV case
    (``_csv_mode_active`` handles that separately).
    """
    return bool(
        settings.gam_network_code
        or settings.freewheel_sh_mcp_url
        or settings.ad_server_type == "s3"
    )


async def persist_synced_product(product: Any) -> None:
    """Persist a product built from a real ad-server sync (AI-6).

    Stored under a dedicated ``synced_product:{id}`` key, deliberately
    NOT the generic ``product:{id}`` key ``negotiation_service`` and
    ``media_kit_service`` already write/read for an unrelated reason (a
    per-product snapshot at proposal time, in a narrower shape via
    ``serialize_product``, so a later cold lookup doesn't 404). Reusing
    that key would make :func:`build_synced_product_catalog` treat an
    incidental negotiation snapshot of a STATIC-catalog product as
    evidence a real ad-server sync had happened, and ``ProductDefinition
    (**data)`` would likely fail to reconstruct from the narrower
    snapshot shape anyway.
    """
    from ..storage.factory import get_storage

    storage = await get_storage()
    await storage.set(f"synced_product:{product.product_id}", product.model_dump(mode="json"))


async def prune_stale_synced_products(seen_product_ids: set[str]) -> None:
    """Delete synced products not re-seeded by the current sync run (AI-6).

    Mirrors ``ProductSetupFlow._prune_stale_synced_packages`` (issue #34):
    only products actually returned by the ad server on this run survive,
    so a product removed from the ad server stops being served instead of
    lingering forever as phantom inventory.
    """
    from ..storage.factory import get_storage

    storage = await get_storage()
    for key in await storage.keys("synced_product:*"):
        product_id = key.removeprefix("synced_product:")
        if product_id not in seen_product_ids:
            await storage.delete(key)
            logger.info("Pruned stale synced product: %s", product_id)


_SYNCED_CATALOG_COMPLETED_KEY = "synced_catalog:completed"


async def mark_synced_catalog_completed() -> None:
    """Record that a real ad-server sync has completed at least once (AI-6).

    A zero-item sync is a real, successful sync — the seller's ad server
    genuinely has no (matching) inventory right now — and must be told
    apart from "no sync has ever run": both leave zero ``synced_product:*``
    keys, but only the latter should fall back to the static demo catalog.
    Set once a real sync's item loop completes, even with zero items;
    never cleared (a seller who has synced once stays in "trust storage,
    not the static fallback" mode from then on).
    """
    from ..storage.factory import get_storage

    storage = await get_storage()
    await storage.set(_SYNCED_CATALOG_COMPLETED_KEY, True)


async def build_synced_product_catalog() -> Optional[dict[str, Any]]:
    """Build the catalog from persisted ad-server-synced products (AI-6).

    Returns ``None`` only when no real ad-server sync has ever run — no
    ``synced_product:*`` keys exist AND no sync has ever completed — so
    the caller falls back to the static default catalog — the same
    "honest, never fabricated" fallback CSV mode already uses on a read
    failure.

    Either signal alone is enough evidence of a real sync:
    - ``synced_product:*`` keys may exist even mid-sync, before
      ``mark_synced_catalog_completed`` runs (each item is persisted as
      it's processed, in a loop that precedes the completion marker —
      see ``ProductSetupFlow.sync_from_ad_server``), including the case
      where a sync crashed partway through.
    - the completion marker may be set with zero keys when a *completed*
      sync genuinely found no inventory — a real, honest result that
      must be served as an empty catalog (``products: {}``), not mistaken
      for "never synced" and backfilled with stale demo products.
    """
    from ..models.flow_state import ProductDefinition
    from ..storage.factory import get_storage

    storage = await get_storage()
    keys = await storage.keys("synced_product:*")
    if not keys and not await storage.exists(_SYNCED_CATALOG_COMPLETED_KEY):
        return None

    products: dict[str, Any] = {}
    for key in keys:
        data = await storage.get(key)
        if not data:
            continue
        product_def = ProductDefinition(**data)
        products[product_def.product_id] = product_def

    return {
        "products": products,
        "inventory_types": sorted({p.inventory_type for p in products.values()}),
    }


async def get_static_product_catalog() -> dict[str, Any]:
    """Return the seller's product catalog without running the flow.

    In CSV mode (``AD_SERVER_TYPE=csv``) the catalog is built from the CSV
    inventory, cached once per process (issue #34).

    When a real ad server (GAM/FreeWheel/S3) is configured AND has been
    synced at least once, the catalog reflects those real, persisted
    products (AI-6) — read fresh from storage on EVERY call, never
    cached, so every worker process agrees immediately after a sync
    (matching how packages already work) instead of only whichever
    worker happened to run the sync seeing it. Storage reads are cheap
    local I/O, not a live ad-server call, so this doesn't reintroduce the
    per-request hang risk that CSV-only caching was built to avoid.

    Otherwise (no ad server configured, or configured but never yet
    synced) the static default catalog is served, cached once, exactly
    as before.

    Whichever source produced the catalog dict, any stored inventory-type
    override is applied fresh on every call via
    :func:`apply_inventory_type_overrides_batch` (AI-14 follow-up). This is
    the ONE place every consumer (REST, MCP, CLI, chat, negotiation,
    quote/pricing) sees an override applied — previously only two REST
    routes applied it themselves, so `GET /products` could show an
    overridden type while `POST /quotes` priced off the original one, a
    real mispricing, not just a display inconsistency. A cached source
    (CSV or static) is never mutated: when nothing is overridden, the
    identical cached dict is returned (no allocation, `is` identity
    preserved); when something is, a shallow copy with the overridden
    products substituted is returned instead. The synced-from-real-ad-server
    source is never cached in the first place, so overrides apply there the
    same way.
    """
    global _CATALOG_CACHE

    if _csv_mode_active():
        if _CATALOG_CACHE is None:
            _CATALOG_CACHE = build_csv_product_catalog()
        catalog = _CATALOG_CACHE
    else:
        from ..config import get_settings

        synced = None
        if _real_ad_server_configured(get_settings()):
            synced = await build_synced_product_catalog()

        if synced is not None:
            catalog = synced
        else:
            if _CATALOG_CACHE is None:
                _CATALOG_CACHE = build_static_product_catalog()
            catalog = _CATALOG_CACHE

    products = await apply_inventory_type_overrides_batch(catalog["products"])
    if products is catalog["products"]:
        return catalog
    return {**catalog, "products": products}


async def resolve_product_ids(
    product_ids: list[str], catalog_products: dict[str, Any], storage: Any
) -> tuple[list[Any], list[str]]:
    """Resolve product ids to ProductDefinitions, catalog-first.

    The catalog (static, CSV, or the synced ad-server catalog stored under
    ``synced_product:*`` keys, none of which ``storage.get_product`` reads)
    is checked first, then ``storage.get_product`` for products persisted by
    the negotiation flow (issue #34: storage-only resolution silently
    produced packages with empty placements). Shared by REST
    ``POST /packages`` and MCP ``create_package``.

    Returns ``(resolved, unresolved_ids)`` preserving input order.
    """
    from ..models.flow_state import ProductDefinition

    resolved: list[Any] = []
    unresolved: list[str] = []
    for pid in product_ids:
        prod = catalog_products.get(pid)
        if prod is None:
            data = await storage.get_product(pid)
            if data:
                prod = ProductDefinition(**data)
        if prod is None:
            unresolved.append(pid)
        else:
            resolved.append(prod)
    return resolved, unresolved


def reset_catalog_cache() -> None:
    """Reset the cached catalog (rebuilt on next read).

    Product IDs are stable across resets in both modes: the default catalog
    derives them deterministically (``uuid5`` of each config's name, issue
    #34), and CSV mode re-reads the CSV inventory, whose IDs are the ``id``
    column.
    """
    global _CATALOG_CACHE
    _CATALOG_CACHE = None


def priceable_cpm(product: Any) -> float:
    """The product's honest CPM: ``base_cpm`` falling back to ``floor_cpm``.

    Products declaring neither are unpriceable — HTTP 422 rather than a
    fabricated price (honest-availability policy; used by avails, quotes,
    pricing, and deal templating).
    """
    from fastapi import HTTPException

    cpm = product.base_cpm if product.base_cpm is not None else product.floor_cpm
    if cpm is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Product '{product.product_id}' has no base_cpm or floor_cpm; "
                "avails cannot be priced."
            ),
        )
    return cpm


def check_avails(
    product: Any,
    requested_impressions: Optional[int] = None,
    budget: Optional[float] = None,
) -> dict[str, Any]:
    """Compute OpenDirect avails for a product from catalog data only.

    Honest-availability policy (reference implementation — no fabricated
    numbers):

    - Requested impressions: ``requested_impressions`` if given; else derived
      from ``budget`` at the product's CPM (``int(budget / cpm * 1000)``);
      else the product's ``minimum_impressions``.
    - ``available_impressions``: if ``maximum_impressions`` is None the
      product declares no capacity cap, so the requested impressions are
      reported as available (floored at 0). Otherwise
      ``min(requested, maximum_impressions)``.
    - ``estimated_cpm``: ``base_cpm``, falling back to ``floor_cpm``. If both
      are None the product is unpriceable — HTTP 422 rather than a fabricated
      price.
    - ``total_cost``: ``available_impressions / 1000 * estimated_cpm``,
      rounded to 2 decimals.
    - ``guaranteed_impressions``: equals ``available_impressions`` when the
      product supports PROGRAMMATIC_GUARANTEED, else None.
    - ``delivery_confidence``: always None — the seller has no delivery
      forecast data source and does not invent one.
    - ``available_targeting``: sorted union of the keys of the product's
      non-None targeting dicts (audience/content/ad_product); None when the
      product declares no targeting dicts.
    - ``requested_impressions``: the derived requested volume the policy
      compared against (input volume, budget-derived volume, or the
      product minimum). Consumed by the OpenDirect spec dialect to derive
      ``availsstatus`` (Available / Partially Available / Unavailable);
      ignored by the legacy ``AvailsResponse``.

    Raises ``HTTPException(422)`` for unpriceable products (mirroring how
    ``quote_service`` expresses error semantics at the service layer).
    """
    cpm = priceable_cpm(product)

    if requested_impressions is not None:
        requested = requested_impressions
    elif budget is not None:
        requested = int(budget / cpm * 1000)
    else:
        requested = product.minimum_impressions

    requested = max(0, requested)
    if product.maximum_impressions is None:
        available = requested
    else:
        available = min(requested, product.maximum_impressions)

    guaranteed = (
        available if DealType.PROGRAMMATIC_GUARANTEED in product.supported_deal_types else None
    )

    targeting_dicts = [
        product.audience_targeting,
        product.content_targeting,
        product.ad_product_targeting,
    ]
    present = [d for d in targeting_dicts if d is not None]
    available_targeting: Optional[list[str]]
    if present:
        available_targeting = sorted({key for d in present for key in d})
    else:
        available_targeting = None

    return {
        "product_id": product.product_id,
        "requested_impressions": requested,
        "available_impressions": available,
        "guaranteed_impressions": guaranteed,
        "estimated_cpm": cpm,
        "total_cost": round(available / 1000 * cpm, 2),
        "delivery_confidence": None,  # no forecast data source — never fabricated
        "available_targeting": available_targeting,
    }


async def override_inventory_type(
    product_id: str,
    inventory_type: str,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """Override the auto-detected inventory type for a product.

    Returns ``{"previous_type": ..., "applied_at": ...}``.
    """
    from datetime import datetime

    from ..storage.factory import get_storage

    storage = await get_storage()

    # Get current product data
    product_data = await storage.get(f"product:{product_id}")
    previous_type = None

    if product_data:
        previous_type = product_data.get("inventory_type")
        product_data["inventory_type"] = inventory_type
        product_data["inventory_type_override"] = True
        product_data["inventory_type_override_reason"] = reason
        await storage.set(f"product:{product_id}", product_data)
    else:
        # Create override record even if product not yet synced
        override_data = {
            "product_id": product_id,
            "inventory_type": inventory_type,
            "inventory_type_override": True,
            "inventory_type_override_reason": reason,
        }
        await storage.set(f"product:{product_id}", override_data)

    now = datetime.utcnow().isoformat() + "Z"

    # Store override in a separate key for persistence across syncs
    await storage.set(
        f"inventory_override:{product_id}",
        {
            "product_id": product_id,
            "inventory_type": inventory_type,
            "reason": reason,
            "applied_at": now,
        },
    )

    return {"previous_type": previous_type, "applied_at": now}


async def get_inventory_type_override(product_id: str) -> Optional[dict[str, Any]]:
    """Get the current inventory type override for a product, if any."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    return await storage.get(f"inventory_override:{product_id}")


async def apply_inventory_type_override(product: Any) -> Any:
    """Apply a stored inventory-type override to a product, if one exists (AI-14).

    ``override_inventory_type``/``get_inventory_type_override`` have always
    round-tripped correctly through storage, but nothing on the read side
    ever consulted them: ``GET /products`` and ``GET /products/{id}`` serve
    exclusively from the cached static catalog (deliberately, to avoid a
    live per-request rebuild), so an applied override was invisible on
    every read path — the exact "write-only" shape reported.

    Returns a COPY with ONLY ``inventory_type`` swapped. Every other
    declared field — ``supported_deal_types``, ``base_cpm``, ``floor_cpm``,
    targeting — is left exactly as this catalog hand-declares it.
    ``infer_deal_types()`` is NOT used to recompute deal types here: that
    mapping is the canonical default for products BUILT from an ad-server/
    CSV item, a different set of products with independently-declared
    values that don't line up with this catalog's own hand-curated entries
    — e.g. "Premium Display - Homepage" declares
    ``[PROGRAMMATIC_GUARANTEED, PREFERRED_DEAL]``, while
    ``infer_deal_types("display")`` returns
    ``[PREFERRED_DEAL, PRIVATE_AUCTION]``. Recomputing off the new type
    label would silently grant a deal type the seller never offered and
    withdraw one they did. The cached catalog itself is never mutated, so a
    later override removal doesn't need cache invalidation to take effect.

    Scope: applied once, centrally, inside ``get_static_product_catalog()``
    — every consumer that calls through that accessor (REST ``GET
    /products``/``GET /products/{id}``, MCP's ``list_products`` tool,
    avails, quotes, ``create_deal_from_template``, and any future caller)
    sees the override, not just the two REST routes. Known gaps this does
    NOT close, tracked separately: ``catalog["inventory_types"]`` is built
    pre-override and isn't recomputed (AI-17), and
    ``negotiation_service.counter_proposal`` anchors off the product
    snapshotted at ``submit_proposal`` time, so an override applied
    mid-negotiation doesn't reach later rounds (AI-18).
    """
    override = await get_inventory_type_override(product.product_id)
    if not override:
        return product

    return product.model_copy(update={"inventory_type": override["inventory_type"]})


async def apply_inventory_type_overrides_batch(products: dict[str, Any]) -> dict[str, Any]:
    """Apply stored inventory-type overrides across a whole catalog dict.

    A single ``keys("inventory_override:*")`` probe short-circuits to the
    catalog unchanged when nothing has ever been overridden (the common
    case), instead of one storage read per product regardless — this is
    what ``list_products`` uses instead of gathering
    :func:`apply_inventory_type_override` over every product unconditionally.
    """
    from ..storage.factory import get_storage

    storage = await get_storage()
    override_keys = await storage.keys("inventory_override:*")
    if not override_keys:
        return products

    overridden_ids = {key.removeprefix("inventory_override:") for key in override_keys}
    relevant_ids = overridden_ids & products.keys()
    if not relevant_ids:
        return products

    result = dict(products)
    for product_id in relevant_ids:
        result[product_id] = await apply_inventory_type_override(result[product_id])
    return result


async def delete_inventory_type_override(product_id: str) -> bool:
    """Remove an inventory type override. Returns False if none exists."""
    from ..storage.factory import get_storage

    storage = await get_storage()
    override = await storage.get(f"inventory_override:{product_id}")

    if not override:
        return False

    await storage.delete(f"inventory_override:{product_id}")

    # Remove override flag from product
    product_data = await storage.get(f"product:{product_id}")
    if product_data:
        product_data.pop("inventory_type_override", None)
        product_data.pop("inventory_type_override_reason", None)
        await storage.set(f"product:{product_id}", product_data)

    return True


def serialize_product(product: Any) -> dict[str, Any]:
    """Serialize a ProductDefinition to the public JSON shape."""
    return {
        "product_id": product.product_id,
        "name": product.name,
        "description": product.description,
        "inventory_type": product.inventory_type,
        "base_cpm": product.base_cpm,
        "floor_cpm": product.floor_cpm,
        "deal_types": [dt.value for dt in product.supported_deal_types],
    }
