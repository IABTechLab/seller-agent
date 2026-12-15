"""The AgentCore caller's identity comes from its API key, never from a claim.

``/invocations`` used to turn ``buyer_tier`` in the payload into an
authenticated demo agency or advertiser, so any caller could claim a discount.
"""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_runtime = MagicMock()
_runtime.BedrockAgentCoreApp.return_value.entrypoint = lambda fn: fn
sys.modules.setdefault("bedrock_agentcore", MagicMock())
sys.modules.setdefault("bedrock_agentcore.runtime", _runtime)

from ad_seller.auth.api_key_service import ApiKeyService  # noqa: E402
from ad_seller.interfaces.agentcore import http_main  # noqa: E402
from ad_seller.interfaces.chat.main import ChatInterface  # noqa: E402
from ad_seller.models.api_key import ApiKeyCreateRequest  # noqa: E402
from ad_seller.models.buyer_identity import AccessTier  # noqa: E402
from ad_seller.storage.sqlite_backend import SQLiteBackend  # noqa: E402

PRICE = "what is the price?"
SESSION = "agentcore-session-0000000000000001"


@pytest.fixture
async def keys(tmp_path):
    """A key store with one advertiser, one seat and one revoked key."""
    url = f"sqlite:///{tmp_path}/keys.db"
    storage = SQLiteBackend(url)
    await storage.connect()
    service = ApiKeyService(storage)
    advertiser = await service.create_key(
        ApiKeyCreateRequest(seat_id="s1", agency_id="ag-1", advertiser_id="adv-1")
    )
    seat = await service.create_key(ApiKeyCreateRequest(seat_id="s2"))
    revoked = await service.create_key(ApiKeyCreateRequest(advertiser_id="adv-2"))
    await service.revoke_key(revoked.key_id)
    await storage.disconnect()
    with patch(
        "ad_seller.storage.factory.get_storage_backend", side_effect=lambda: SQLiteBackend(url)
    ):
        yield {
            "advertiser": advertiser.api_key,
            "seat": seat.api_key,
            "revoked": revoked.api_key,
        }


@pytest.fixture
async def chat(tmp_path):
    """The one ChatInterface every invocation shares."""
    storage = SQLiteBackend(f"sqlite:///{tmp_path}/chat.db")
    await storage.connect()
    shared = ChatInterface(storage=storage)
    with patch.object(http_main, "_get_chat", AsyncMock(return_value=shared)):
        yield shared
    await storage.disconnect()


async def _tier(**payload) -> str:
    """The tier chat priced the caller at."""
    result = await http_main._handle_invocation(
        {"prompt": PRICE, "routing_mode": "chat", **payload}
    )
    return result["response"]["tier"]


@pytest.mark.parametrize(
    "claim",
    ["registered_buyer", "preferred_agency", "strategic_advertiser", "advertiser", {"a": 1}],
)
async def test_claimed_tier_without_a_key_is_public(chat, claim):
    assert await _tier(buyer_tier=claim) == "public"


async def test_key_sets_the_tier(chat, keys):
    assert await _tier(api_key=keys["advertiser"]) == "advertiser"


async def test_claim_does_not_raise_a_key(chat, keys):
    assert await _tier(api_key=keys["seat"], buyer_tier="strategic_advertiser") == "seat"


async def test_context_carries_the_keys_own_identity(keys):
    context = await http_main._build_buyer_context({"api_key": keys["advertiser"]})

    assert context.identity.advertiser_id == "adv-1"
    assert context.identity.agency_id == "ag-1"
    assert context.effective_tier == AccessTier.ADVERTISER


@pytest.mark.parametrize("next_call", [{"session_id": SESSION}, {}])
async def test_keyless_caller_does_not_inherit_the_previous_callers_tier(chat, keys, next_call):
    assert await _tier(api_key=keys["advertiser"], session_id=SESSION) == "advertiser"

    assert await _tier(**next_call) == "public"


@pytest.mark.parametrize("bad", ["revoked", "unknown", "not-a-string"])
async def test_invalid_key_is_refused_not_downgraded(chat, keys, bad):
    api_key = {"revoked": keys["revoked"], "unknown": "ask_live_nope"}.get(bad, {"a": 1})

    with patch.object(chat, "process_message") as process:
        result = await http_main._handle_invocation(
            {"prompt": PRICE, "routing_mode": "chat", "api_key": api_key}
        )

    assert result["error"] == "invalid_api_key"
    process.assert_not_called()


async def test_crew_llm_is_built_by_build_llm():
    """``build_llm`` drops ``temperature`` for models that reject it."""

    class _Stop(Exception):
        pass

    with (
        patch.dict("os.environ", {"DEFAULT_LLM_MODEL": "bedrock/us.anthropic.claude-sonnet-5-5"}),
        patch("ad_seller.crews.publisher_crew.PublisherCrew"),
        patch("ad_seller.llm.build_llm", side_effect=_Stop) as build,
        pytest.raises(_Stop),
    ):
        await http_main._run_crew_with_crewai("list products", {})

    assert build.call_args.args[0] == "bedrock/us.anthropic.claude-sonnet-5-5"


async def test_crew_mode_refuses_an_invalid_key_before_the_crew_runs(keys):
    with (
        patch.object(http_main, "_start_fastapi_background") as start,
        patch.object(http_main, "_run_crew_with_crewai", AsyncMock()) as crew,
    ):
        result = await http_main._handle_invocation(
            {"prompt": "book a deal", "routing_mode": "crew", "api_key": keys["revoked"]}
        )

    assert result["error"] == "invalid_api_key"
    start.assert_not_called()
    crew.assert_not_called()


@pytest.mark.parametrize("api_key", ["buyer-key", None])
async def test_crew_books_with_the_callers_own_key(api_key):
    class _Stop(Exception):
        pass

    payload = {"api_key": api_key} if api_key else {}
    tools = MagicMock()
    tools.MCPServerAdapter.return_value.tools = []
    with (
        patch.dict(sys.modules, {"crewai_tools": tools}),
        patch("ad_seller.crews.publisher_crew.PublisherCrew") as publisher,
        patch("ad_seller.llm.build_llm"),
        patch("crewai.Task", side_effect=_Stop),
        pytest.raises(_Stop),
    ):
        await http_main._run_crew_with_crewai("book a deal", payload)

    (tool,) = publisher.return_value.inventory_manager.tools
    assert tool.name == "create_deal"
    assert tool._api_key == (api_key or "")
