# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Media Kit Service - Package CRUD, search, and tier-gated views.

Stateless service that manages inventory packages for buyer discovery.
Delegates pricing to PricingRulesEngine (no duplicated logic).
"""

import logging
import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ..models.buyer_identity import AccessTier, BuyerContext
from ..models.currency import format_price, normalize_currency_code
from ..models.flow_state import ProductDefinition
from ..models.media_kit import (
    AuthenticatedPackageView,
    Package,
    PackageLayer,
    PackagePlacement,
    PackageStatus,
    PublicPackageView,
    _public_summary_from_capabilities,
)
from ..storage.base import StorageBackend
from .pricing_rules_engine import PricingRulesEngine

logger = logging.getLogger(__name__)

_reported_foreign_packages: set[tuple[str, str]] = set()


# =============================================================================
# PUT /packages/{id} field whitelist
# =============================================================================
#
# Identity and server-managed fields are never client-writable:
# - package_id, layer: package identity
# - created_at, updated_at: server-managed timestamps
# - ad_server_source: stamped by the sync flow only
#
# Everything else on the Package model is legitimate PUT surface (curation
# metadata, taxonomy, pricing, placements, featured/seasonal flags), derived
# from the model so a new Package field is mutable by default unless added
# to the immutable set.
PACKAGE_IMMUTABLE_FIELDS: frozenset[str] = frozenset(
    {"package_id", "layer", "created_at", "updated_at", "ad_server_source"}
)
PACKAGE_MUTABLE_FIELDS: frozenset[str] = frozenset(Package.model_fields) - PACKAGE_IMMUTABLE_FIELDS
# Deprecated flat input still accepted by the Package model's
# legacy-migration validator (folded into audience_capabilities, AT 1.1).
PACKAGE_LEGACY_UPDATE_ALIASES: frozenset[str] = frozenset({"audience_segment_ids"})


# =============================================================================
# Audience filter (proposal §5.7 + §6 row 10)
# =============================================================================
#
# A typed filter object covering the three audience types described in
# proposal §4. Used by both `GET /packages` (discovery filter) and
# `POST /media-kit/search` (optional scoring restriction). Lives next to the
# service rather than on the wire so the API surface can construct it from
# query params or a request-body sub-object without callers reimplementing
# the matching predicate.

AudienceType = Literal["standard", "contextual", "agentic"]


class AudienceFilter(BaseModel):
    """Filter packages by their declared `audience_capabilities`.

    Semantics:

    - When `audience_type` AND `audience_id` are both set, a package matches
      iff its `audience_capabilities.<type>_segment_ids` contains the ID
      (after taxonomy-version compatibility check). Agentic IDs are URIs and
      are matched literally against any future agentic ref list -- §10 has
      no per-segment list for agentic, so agentic+ID falls back to the
      "supported" predicate (presence of `agentic_capabilities`).
    - When only `audience_type` is set, a package matches iff it declares
      ANY capability in that type (non-empty segment list, or non-null
      `agentic_capabilities` for type=agentic).
    - `taxonomy_version`, when set, requires the package's
      `<type>_taxonomy_version` to equal the requested version. When unset,
      taxonomy version is not checked (the seller's lock-file version is
      authoritative).

    The filter is permissive on the "no params" case: an empty filter matches
    every package. Callers should construct one only when at least one of
    `audience_type` / `audience_id` is present.
    """

    audience_type: Optional[AudienceType] = Field(
        default=None,
        description="Audience dimension to filter on: 'standard' | 'contextual' | 'agentic'",
    )
    audience_id: Optional[str] = Field(
        default=None,
        description="Taxonomy ID (standard/contextual) or URI (agentic) to match",
    )
    taxonomy_version: Optional[str] = Field(
        default=None,
        description=(
            "Optional taxonomy version constraint. When unset, defaults to the "
            "seller's current per `taxonomies.lock.json`."
        ),
    )

    model_config = {"populate_by_name": True}

    def is_empty(self) -> bool:
        """True when no filter dimension is set (skip filtering entirely)."""
        return (
            self.audience_type is None
            and self.audience_id is None
            and self.taxonomy_version is None
        )

    def matches(self, package: Package) -> bool:
        """Return True iff `package.audience_capabilities` satisfies this filter.

        Empty filter matches every package -- callers gate on `is_empty()` to
        avoid the no-op pass.
        """

        if self.is_empty():
            return True

        caps = package.audience_capabilities

        # Type-only filter: package must declare ANY capability in that type.
        if self.audience_type is None:
            # `audience_id` without `audience_type` is ambiguous (which corpus
            # do we look in?). Reject by matching nothing -- the API layer
            # should validate before getting here, but defense-in-depth.
            return False

        if self.audience_type == "standard":
            return self._matches_standard(caps)
        if self.audience_type == "contextual":
            return self._matches_contextual(caps)
        if self.audience_type == "agentic":
            return self._matches_agentic(caps)
        return False

    def _matches_standard(self, caps) -> bool:
        if (
            self.taxonomy_version is not None
            and caps.standard_taxonomy_version != self.taxonomy_version
        ):
            return False
        if self.audience_id is None:
            return bool(caps.standard_segment_ids)
        return self.audience_id in caps.standard_segment_ids

    def _matches_contextual(self, caps) -> bool:
        if (
            self.taxonomy_version is not None
            and caps.contextual_taxonomy_version != self.taxonomy_version
        ):
            return False
        if self.audience_id is None:
            return bool(caps.contextual_segment_ids)
        return self.audience_id in caps.contextual_segment_ids

    def _matches_agentic(self, caps) -> bool:
        # Out of scope here: agentic per-segment matching requires §11's
        # /agentic-audience/match endpoint. Until then, agentic filtering
        # collapses to the "supported" predicate -- the package declares
        # agentic capabilities at all. taxonomy_version, when set, gates on
        # AgenticCapabilities.spec_version.
        if caps.agentic_capabilities is None:
            return False
        if (
            self.taxonomy_version is not None
            and caps.agentic_capabilities.spec_version != self.taxonomy_version
        ):
            return False
        # `audience_id` is accepted for symmetry but does not narrow further
        # at this stage -- presence of agentic_capabilities is the gate.
        return True


def _package_from_storage(data: dict[str, Any]) -> Package:
    """A stored package. Records stored without a currency were priced in USD."""
    return Package(**{**data, "currency": data.get("currency") or "USD"})


class MediaKitService:
    """Service for package management and tier-gated inventory discovery.

    Provides:
    - Tier-gated reads (public vs authenticated views)
    - Package CRUD (create, update, archive)
    - Layer 3 dynamic package assembly from product IDs
    - Keyword search across packages

    Example:
        service = MediaKitService(storage, pricing_engine)
        public_packages = await service.list_packages_public()
        auth_packages = await service.list_packages_authenticated(buyer_context)
    """

    def __init__(
        self,
        storage: StorageBackend,
        pricing_engine: PricingRulesEngine,
    ) -> None:
        self._storage = storage
        self._pricing = pricing_engine

    # =========================================================================
    # Tier-gated reads
    # =========================================================================

    async def list_packages_public(
        self,
        layer: Optional[PackageLayer] = None,
        featured_only: bool = False,
        audience_filter: Optional[AudienceFilter] = None,
    ) -> list[PublicPackageView]:
        """List active packages as public views (price ranges, no placements)."""
        packages = await self._load_active_packages(layer=layer, audience_filter=audience_filter)
        if featured_only:
            packages = [p for p in packages if p.is_featured]
        return [self._to_public_view(p) for p in packages]

    async def list_packages_authenticated(
        self,
        buyer_context: BuyerContext,
        layer: Optional[PackageLayer] = None,
        audience_filter: Optional[AudienceFilter] = None,
    ) -> list[AuthenticatedPackageView]:
        """List active packages as authenticated views (exact pricing)."""
        packages = await self._load_active_packages(layer=layer, audience_filter=audience_filter)
        return [self._to_authenticated_view(p, buyer_context) for p in packages]

    async def get_package_public(self, package_id: str) -> Optional[PublicPackageView]:
        """Get a single package as public view."""
        package = await self._load_package(package_id)
        if (
            not package
            or package.status != PackageStatus.ACTIVE
            or not self._in_seller_currency(package)
        ):
            return None
        return self._to_public_view(package)

    async def get_package_authenticated(
        self,
        package_id: str,
        buyer_context: BuyerContext,
    ) -> Optional[AuthenticatedPackageView]:
        """Get a single package as authenticated view."""
        package = await self._load_package(package_id)
        if (
            not package
            or package.status != PackageStatus.ACTIVE
            or not self._in_seller_currency(package)
        ):
            return None
        return self._to_authenticated_view(package, buyer_context)

    # =========================================================================
    # CRUD
    # =========================================================================

    async def create_package(self, package: Package) -> Package:
        """Create a new package and persist it."""
        await self._storage.set_package(
            package.package_id,
            package.model_dump(mode="json"),
        )
        logger.info("Package created: %s (%s)", package.package_id, package.name)
        return package

    async def update_package(
        self,
        package_id: str,
        updates: dict[str, Any],
    ) -> Optional[Package]:
        """Partially update an existing package. Returns None if not found.

        Only whitelisted mutable Package fields may be updated
        (``PACKAGE_MUTABLE_FIELDS``); immutable/server-managed or unknown
        keys are rejected with a 422 naming them, and the merged result is
        re-validated through the ``Package`` model so type-invalid values
        can never reach storage. HTTPException at the service layer follows
        the same convention as ``catalog_service``/``quote_service``.
        """
        from fastapi import HTTPException
        from pydantic import ValidationError

        allowed = PACKAGE_MUTABLE_FIELDS | PACKAGE_LEGACY_UPDATE_ALIASES
        rejected = sorted(set(updates) - allowed)
        if rejected:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Package fields cannot be updated: {rejected}. "
                    f"Mutable fields: {sorted(allowed)}"
                ),
            )

        if "currency" in updates:
            seller = self._pricing.config.default_currency
            try:
                currency = normalize_currency_code(updates["currency"])
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
            if currency != seller:
                raise HTTPException(
                    status_code=422,
                    detail=f"Package currency {currency} does not match the seller currency {seller}.",
                )
            updates = {**updates, "currency": currency}

        package = await self._load_package(package_id)
        if not package:
            return None

        merged = package.model_dump()
        merged.update(updates)
        if "audience_segment_ids" in updates and "audience_capabilities" not in updates:
            # Let the model's legacy-migration validator fold the flat list
            # into audience_capabilities instead of being shadowed by the
            # package's current (dumped) capabilities.
            merged.pop("audience_capabilities", None)

        try:
            updated = Package.model_validate(merged)
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail=f"Package update failed validation: {e}",
            ) from e
        updated.updated_at = datetime.utcnow()

        await self._storage.set_package(
            updated.package_id,
            updated.model_dump(mode="json"),
        )
        logger.info("Package updated: %s", package_id)
        return updated

    async def delete_package(self, package_id: str) -> bool:
        """Archive a package (soft delete)."""
        package = await self._load_package(package_id)
        if not package:
            return False

        package.status = PackageStatus.ARCHIVED
        package.updated_at = datetime.utcnow()
        await self._storage.set_package(
            package.package_id,
            package.model_dump(mode="json"),
        )
        logger.info("Package archived: %s", package_id)
        return True

    # =========================================================================
    # Layer 3: dynamic assembly
    # =========================================================================

    async def assemble_dynamic_package(
        self,
        name: str,
        product_ids: list[str],
        products: Optional[list[ProductDefinition]] = None,
    ) -> Optional[Package]:
        """Assemble a dynamic package from product IDs.

        Fetches products, merges their inventory characteristics,
        computes blended pricing, and creates an ephemeral package.

        When ``products`` is supplied, the caller has already resolved the
        ids (e.g. the API router's catalog-first resolution, issue #34) and
        the storage lookup is skipped; otherwise ids resolve via storage.
        """
        if products is None:
            products = []
            for pid in product_ids:
                data = await self._storage.get_product(pid)
                if data:
                    products.append(ProductDefinition(**data))
        else:
            products = list(products)

        if not products:
            return None

        # Build placements and merge characteristics
        placements = []
        all_ad_formats: set[str] = set()
        all_device_types: set[int] = set()
        all_cat: set[str] = set()
        all_tags: set[str] = set()
        total_base = 0.0
        min_floor = float("inf")
        priced_count = 0

        for prod in products:
            placement = PackagePlacement(
                product_id=prod.product_id,
                product_name=prod.name,
                ad_formats=self._classify_ad_formats(prod.inventory_type),
                device_types=self._classify_device_types(prod.inventory_type),
                weight=1.0,
            )
            placements.append(placement)
            all_ad_formats.update(placement.ad_formats)
            all_device_types.update(placement.device_types)

            # Honest blended pricing: base_cpm falling back to floor_cpm;
            # deliberately unpriced products contribute no invented price.
            cpm = prod.base_cpm if prod.base_cpm is not None else prod.floor_cpm
            if cpm is not None:
                total_base += cpm
                priced_count += 1
            if prod.floor_cpm is not None:
                min_floor = min(min_floor, prod.floor_cpm)

            # Merge content targeting if present
            if prod.content_targeting and "cat" in prod.content_targeting:
                all_cat.update(prod.content_targeting["cat"])

        if priced_count == 0:
            # Every product is unpriced — the package cannot be priced
            # honestly, so no package is assembled.
            logger.info("Dynamic package '%s' not assembled: no priced products", name)
            return None

        blended_price = round(total_base / priced_count, 2)

        package = Package(
            package_id=f"pkg-{uuid.uuid4().hex[:8]}",
            name=name,
            description=f"Dynamic package: {', '.join(p.name for p in products)}",
            layer=PackageLayer.DYNAMIC,
            status=PackageStatus.ACTIVE,
            placements=placements,
            ad_formats=sorted(all_ad_formats),
            device_types=sorted(all_device_types),
            cat=sorted(all_cat),
            tags=sorted(all_tags),
            base_price=blended_price,
            floor_price=round(min_floor, 2) if min_floor != float("inf") else blended_price,
        )

        # Persist dynamic packages too (for reference)
        await self._storage.set_package(
            package.package_id,
            package.model_dump(mode="json"),
        )
        logger.info(
            "Dynamic package assembled: %s from %d products", package.package_id, len(products)
        )
        return package

    # =========================================================================
    # Search
    # =========================================================================

    async def search_packages(
        self,
        query: str,
        buyer_context: Optional[BuyerContext] = None,
        audience_filter: Optional[AudienceFilter] = None,
    ) -> list[PublicPackageView | AuthenticatedPackageView]:
        """Search packages by keyword query, with audience-aware scoring.

        Tokenizes query and matches against name, description, tags,
        content category IDs, AND audience capability segment IDs (proposal
        §5.7). Featured items get a score boost.

        When `audience_filter` is provided, scoring is restricted to packages
        that match the filter -- non-matching packages drop out of results
        regardless of keyword score. This lets buyers narrow a keyword search
        to "packages that target IAB Audience 3-7" without rebuilding the
        query.
        """
        packages = await self._load_active_packages(audience_filter=audience_filter)
        if not packages:
            return []

        tokens = set(query.lower().split())
        scored: list[tuple[float, Package]] = []

        for pkg in packages:
            score = self._score_package(pkg, tokens)
            if score > 0:
                scored.append((score, pkg))

        scored.sort(key=lambda x: x[0], reverse=True)

        is_authenticated = buyer_context and buyer_context.effective_tier != AccessTier.PUBLIC
        results: list[PublicPackageView | AuthenticatedPackageView] = []
        for _score, pkg in scored:
            if is_authenticated:
                results.append(self._to_authenticated_view(pkg, buyer_context))
            else:
                results.append(self._to_public_view(pkg))

        return results

    # =========================================================================
    # Private helpers
    # =========================================================================

    async def _load_active_packages(
        self,
        layer: Optional[PackageLayer] = None,
        audience_filter: Optional[AudienceFilter] = None,
    ) -> list[Package]:
        """Load all active packages from storage, with optional filters."""
        raw_list = await self._storage.list_packages()
        packages = []
        for data in raw_list:
            pkg = _package_from_storage(data)
            if pkg.status != PackageStatus.ACTIVE:
                continue
            if not self._in_seller_currency(pkg):
                continue
            if layer and pkg.layer != layer:
                continue
            if audience_filter is not None and not audience_filter.is_empty():
                if not audience_filter.matches(pkg):
                    continue
            packages.append(pkg)
        return packages

    async def _load_package(self, package_id: str) -> Optional[Package]:
        """Load a single package from storage."""
        data = await self._storage.get_package(package_id)
        if not data:
            return None
        return _package_from_storage(data)

    def _in_seller_currency(self, package: Package) -> bool:
        """Whether a package is priced in the seller currency.

        A package in another currency is left out of buyer reads and logged
        once, so its price is never shown under a currency it was not set in.
        """
        if package.currency == self._pricing.config.default_currency:
            return True
        reported = (package.package_id, package.currency)
        if reported in _reported_foreign_packages:
            return False
        _reported_foreign_packages.add(reported)
        logger.warning(
            "Package %s left out: priced in %s, seller currency is %s",
            package.package_id,
            package.currency,
            self._pricing.config.default_currency,
        )
        return False

    def _format_price(self, amount: float) -> str:
        return format_price(amount, self._pricing.config.default_currency, 0)

    def _to_public_view(self, package: Package) -> PublicPackageView:
        """Convert a package to its public (unauthenticated) view."""
        price_display = self._pricing.get_price_display(package.base_price)
        if price_display["type"] == "range":
            price_range = price_display["display"]
        else:
            price_range = f"{self._format_price(price_display['price'])} CPM"

        return PublicPackageView(
            package_id=package.package_id,
            name=package.name,
            description=package.description,
            ad_formats=package.ad_formats,
            device_types=package.device_types,
            cat=package.cat,
            cattax=package.cattax,
            # Capability metadata only -- versions + supports flags. Segment
            # lists stay behind the authenticated tier per proposal §5.7.
            audience_capabilities=_public_summary_from_capabilities(package.audience_capabilities),
            geo_targets=package.geo_targets,
            tags=package.tags,
            price_range=price_range,
            rate_type=package.rate_type.value,
            is_featured=package.is_featured,
        )

    def _to_authenticated_view(
        self,
        package: Package,
        buyer_context: BuyerContext,
    ) -> AuthenticatedPackageView:
        """Convert a package to its authenticated view with exact pricing."""
        price_display = self._pricing.get_price_display(
            package.base_price,
            buyer_context=buyer_context,
        )
        tier_config = self._pricing.config.get_tier_config(buyer_context.effective_tier)

        if price_display["type"] == "exact":
            exact_price = price_display["price"]
        else:
            # Fallback: apply tier discount manually
            exact_price = round(package.base_price * (1 - tier_config.tier_discount), 2)

        if price_display["type"] == "range":
            price_range = price_display["display"]
        else:
            price_range = f"{self._format_price(exact_price)} CPM"

        return AuthenticatedPackageView(
            package_id=package.package_id,
            name=package.name,
            description=package.description,
            ad_formats=package.ad_formats,
            device_types=package.device_types,
            cat=package.cat,
            cattax=package.cattax,
            # Authenticated callers see the full typed capability object
            # including segment lists.
            audience_capabilities=package.audience_capabilities,
            geo_targets=package.geo_targets,
            tags=package.tags,
            price_range=price_range,
            rate_type=package.rate_type.value,
            is_featured=package.is_featured,
            exact_price=exact_price,
            currency=self._pricing.config.default_currency,
            placements=package.placements,
            negotiation_enabled=tier_config.negotiation_enabled,
            volume_discounts_available=tier_config.volume_discounts_enabled,
        )

    def _score_package(self, package: Package, tokens: set[str]) -> float:
        """Score a package against search tokens.

        Corpus includes name, description, tags, content categories, ad
        formats, AND audience capability segment IDs (standard + contextual)
        per proposal §5.7. A query mentioning a known IAB
        audience or content segment ID therefore ranks packages that declare
        that segment higher than packages that don't.

        Agentic capabilities are NOT in the keyword corpus -- agentic refs
        are URIs, not free-text terms, and per-segment matching for agentic
        is §11's territory (the /agentic-audience/match endpoint). A query
        token like "agentic" matches via `tags`/`description` if the seller
        chose to surface that label there.
        """
        score = 0.0

        caps = package.audience_capabilities

        # Searchable text fields
        searchable = " ".join(
            [
                package.name.lower(),
                (package.description or "").lower(),
                " ".join(t.lower() for t in package.tags),
                " ".join(c.lower() for c in package.cat),
                " ".join(package.ad_formats),
                # Audience corpus: include standard + contextual segment IDs.
                # Lower-cased so case-insensitive token matching works for IAB
                # IDs that contain mixed case (e.g. "IAB1-2").
                " ".join(s.lower() for s in caps.standard_segment_ids),
                " ".join(s.lower() for s in caps.contextual_segment_ids),
            ]
        )

        for token in tokens:
            if token in searchable:
                score += 1.0

        # Featured boost
        if package.is_featured and score > 0:
            score *= 1.5

        return score

    @staticmethod
    def _classify_ad_formats(inventory_type: str) -> list[str]:
        """Derive OpenRTB ad formats from a product's inventory_type string."""
        mapping: dict[str, list[str]] = {
            "display": ["banner"],
            "video": ["video"],
            "ctv": ["video"],
            "mobile_app": ["banner", "video"],
            "native": ["native"],
            "linear_tv": ["video"],
            "linear": ["video"],
            "digital_video": ["video"],
            "audio": ["audio"],
        }
        return mapping.get(inventory_type, ["banner"])

    @staticmethod
    def _classify_device_types(inventory_type: str) -> list[int]:
        """Derive AdCOM DeviceType ints from a product's inventory_type string."""
        mapping: dict[str, list[int]] = {
            "display": [2, 4, 5],  # PC, Phone, Tablet
            "video": [2, 4, 5],  # PC, Phone, Tablet
            "ctv": [3, 7],  # CTV, STB
            "mobile_app": [4, 5],  # Phone, Tablet
            "native": [2, 4, 5],  # PC, Phone, Tablet
            "linear_tv": [3, 7],  # CTV, STB
            "linear": [3, 7],  # CTV, STB
            "digital_video": [2, 4, 5],  # PC, Phone, Tablet
            "audio": [2, 4, 5, 6],  # PC, Phone, Tablet, Connected Device
        }
        return mapping.get(inventory_type, [2])
