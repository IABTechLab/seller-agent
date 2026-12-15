# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Supply chain models and sellers.json parser (IAB Tech Lab spec)."""

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel

logger = logging.getLogger(__name__)

_DOMAIN = re.compile(r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")

SUPPORTED_DEAL_TYPES = ["programmatic_guaranteed", "preferred_deal", "private_auction"]

PLACEHOLDER_SELLER_DOMAIN = "demo-publisher.example.com"


class SellersJsonSeller(BaseModel):
    """A seller entry from sellers.json (IAB spec)."""

    seller_id: str
    name: Optional[str] = None  # absent for confidential sellers
    domain: Optional[str] = None  # absent for confidential sellers
    seller_type: str  # PUBLISHER, INTERMEDIARY, BOTH
    is_confidential: int = 0
    is_passthrough: int = 0
    comment: Optional[str] = None


class SellersJsonFile(BaseModel):
    """Parsed sellers.json file (IAB spec)."""

    contact_email: Optional[str] = None
    contact_address: Optional[str] = None
    version: str = "1.0"
    identifiers: list[dict] = []
    sellers: list[SellersJsonSeller] = []


class SchainNode(BaseModel):
    """OpenRTB SupplyChain node (schain.nodes[])."""

    asi: str  # Account System Identifier (canonical domain)
    sid: str  # Seller ID within the exchange
    hp: int = 1  # Whether payment flows through this node (1=yes)
    rid: Optional[str] = None  # Request ID
    name: Optional[str] = None
    domain: Optional[str] = None


class Schain(BaseModel):
    """OpenRTB SupplyChain object."""

    ver: str = "1.0"
    complete: int = 1  # 1 = all nodes listed, 0 = partial
    nodes: list[SchainNode] = []


def load_sellers_json(path: Optional[str] = None) -> Optional[SellersJsonFile]:
    """Load and parse a sellers.json file.

    Args:
        path: File path to sellers.json. If None, returns None.

    Returns:
        Parsed SellersJsonFile or None if path not configured/found.
    """
    if not path:
        return None

    filepath = Path(path)
    if not filepath.exists():
        return None

    with open(filepath) as f:
        data = json.load(f)

    return SellersJsonFile(**data)


def normalize_domain(value: object) -> Optional[str]:
    """Return ``value`` as a lower-case domain name, or ``None`` when blank.

    Raises:
        ValueError: if ``value`` is not a bare domain such as ``pub.example``
            (no scheme, path, port or spaces).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Domain must be a domain name such as pub.example, got {value!r}.")
    domain = value.strip().lower()
    if not domain:
        return None
    if not _DOMAIN.match(domain):
        raise ValueError(f"Domain must be a domain name such as pub.example, got {value!r}.")
    return domain


SELLER_TYPES = ("PUBLISHER", "INTERMEDIARY", "BOTH")


def normalize_seller_type(value: object) -> Optional[str]:
    """``value`` as a sellers.json ``seller_type``, ``None`` when unset.

    Raises:
        ValueError: ``value`` is not PUBLISHER, INTERMEDIARY or BOTH.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    normalized = value.strip().upper() if isinstance(value, str) else None
    if normalized not in SELLER_TYPES:
        raise ValueError(f"SELLER_TYPE must be one of {', '.join(SELLER_TYPES)}, got {value!r}")
    return normalized


def _configured_name(settings: Any) -> Optional[str]:
    """The seller name from settings, ``None`` while it is still the settings default."""
    from ..config.settings import Settings

    name = getattr(settings, "seller_organization_name", None)
    return None if name == Settings.model_fields["seller_organization_name"].default else name


class SellerIdentity(BaseModel):
    """This seller as it appears in its sellers.json and supply chain.

    ``seller_type`` is ``None`` when neither sellers.json nor ``SELLER_TYPE``
    says what the seller is; the chain is then not claimed complete.
    """

    seller_id: str
    name: Optional[str] = None
    domain: Optional[str] = None
    asi: Optional[str] = None
    seller_type: Optional[str] = None
    comment: Optional[str] = None
    contact_email: Optional[str] = None
    version: str = "1.0"
    configured: bool = False

    def schain_node(self) -> Optional[SchainNode]:
        """This seller's schain node, or ``None`` when its identity isn't configured."""
        if not self.configured or not self.asi:
            return None
        return SchainNode(
            asi=self.asi, sid=self.seller_id, hp=1, name=self.name, domain=self.domain
        )


def resolve_seller_identity(settings: Any) -> SellerIdentity:
    """This seller's identity from settings, refined by its sellers.json entry.

    ``SELLER_DOMAIN`` is the canonical domain of the selling system (``asi``)
    and ``SELLER_ORGANIZATION_ID`` the seller's id in it (``sid``). When
    ``SELLERS_JSON_PATH`` is set, this seller's own entry supplies its name,
    business domain and ``seller_type``; otherwise ``SELLER_TYPE`` gives the
    type. The default organization name is a placeholder and is never used.
    """
    org_id = getattr(settings, "seller_organization_id", None)
    asi = getattr(settings, "seller_domain", None)
    identity = SellerIdentity(
        seller_id=org_id or "default",
        name=_configured_name(settings),
        domain=asi,
        asi=asi,
        seller_type=normalize_seller_type(getattr(settings, "seller_type", None)),
        configured=bool(org_id and asi),
    )

    path = getattr(settings, "sellers_json_path", None)
    if not path:
        return identity
    try:
        sellers_json = load_sellers_json(path)
    except (OSError, ValueError) as exc:
        logger.warning("Could not read sellers.json at %s: %s", path, exc)
        return identity
    if sellers_json is None:
        logger.warning("sellers.json not found at %s", path)
        return identity

    entry = next((s for s in sellers_json.sellers if s.seller_id == identity.seller_id), None)
    if entry is None:
        logger.warning("Seller %s is not listed in sellers.json at %s", identity.seller_id, path)
        return identity
    confidential = bool(entry.is_confidential)
    return identity.model_copy(
        update={
            "name": None if confidential else entry.name,
            "domain": None if confidential else entry.domain,
            "seller_type": entry.seller_type,
            "comment": entry.comment,
            "contact_email": sellers_json.contact_email,
            "version": sellers_json.version,
        }
    )


def build_seller_schain(
    settings: Any, extra_nodes: Optional[list[SchainNode]] = None
) -> Optional[dict]:
    """OpenRTB schain starting at this seller, followed by ``extra_nodes``.

    ``None`` when the seller identity isn't configured, so a placeholder
    identity is never published. ``complete`` is 1 only when this seller
    owns the inventory (sellers.json ``seller_type`` PUBLISHER).
    """
    identity = resolve_seller_identity(settings)
    node = identity.schain_node()
    if node is None:
        return None
    schain = Schain(
        ver="1.0",
        complete=1 if identity.seller_type == "PUBLISHER" else 0,
        nodes=[node, *(extra_nodes or [])],
    )
    return schain.model_dump(exclude_none=True)


def published_schain(stored: object) -> Optional[dict]:
    """A stored deal's ``schain`` as it may be published.

    ``None`` when it is missing or malformed, or when any node carries the
    placeholder seller that deals stored before the seller identity was
    configurable.
    """
    if not isinstance(stored, dict):
        return None
    nodes = stored.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return None
    for node in nodes:
        if not isinstance(node, dict):
            return None
        if PLACEHOLDER_SELLER_DOMAIN in (node.get("asi"), node.get("domain")):
            return None
    return stored


def describe_supply_chain(settings: Any) -> dict:
    """Self-description served by ``/api/v1/supply-chain`` and MCP ``get_supply_chain``."""
    identity = resolve_seller_identity(settings)
    node = identity.schain_node()
    schain = []
    if node is not None:
        schain.append(
            {
                "asi": node.asi,
                "sid": node.sid,
                "name": node.name,
                "domain": node.domain,
                "seller_type": identity.seller_type,
                "is_direct": identity.seller_type == "PUBLISHER",
                "comment": identity.comment,
            }
        )
    return {
        "seller_id": identity.seller_id,
        "seller_name": identity.name,
        "seller_type": identity.seller_type,
        "domain": identity.domain,
        "is_direct": identity.seller_type == "PUBLISHER",
        "supported_deal_types": SUPPORTED_DEAL_TYPES,
        "contact_email": identity.contact_email,
        "schain": schain,
        "version": identity.version,
    }
