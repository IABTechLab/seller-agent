"""A chat session belongs to the API key that opened it.

Chat books real deals for the session's buyer, so anyone who could list
sessions and post into one could book as that buyer.
"""

from unittest.mock import MagicMock

import httpx
import pytest
from httpx import ASGITransport

from ad_seller.config import get_settings
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app
from ad_seller.models.api_key import ApiKeyRole
from ad_seller.models.buyer_identity import BuyerIdentity
from ad_seller.storage.factory import get_storage


def _record(agency_id=None, role=ApiKeyRole.BUYER, key_id="key-x"):
    return MagicMock(identity=BuyerIdentity(agency_id=agency_id), role=role, key_id=key_id)


OWNER = _record("agency-owner", key_id="key-owner")
OTHER = _record("agency-other", key_id="key-other")
SAME_AGENCY = _record("agency-owner", key_id="key-owner-2")
OPERATOR = _record(role=ApiKeyRole.OPERATOR, key_id="key-operator")


async def _call(method, path, body=None, record=None):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: record
    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(method, path, json=body)
    finally:
        app.dependency_overrides.clear()


async def _open(record):
    resp = await _call("POST", "/sessions", {}, record=record)
    assert resp.status_code == 200, resp.text
    return resp.json()["session_id"]


async def _statuses(sid, record):
    """Status of reading, messaging and closing the session, in that order."""
    return [
        (await _call("GET", f"/sessions/{sid}", record=record)).status_code,
        (
            await _call("POST", f"/sessions/{sid}/messages", {"message": "hi"}, record=record)
        ).status_code,
        (await _call("POST", f"/sessions/{sid}/close", record=record)).status_code,
    ]


async def _messages(sid):
    return (await (await get_storage()).get_session(sid))["messages"]


@pytest.mark.parametrize(("caller", "status"), [(None, 401), (OTHER, 404), (SAME_AGENCY, 404)])
async def test_only_the_opening_key_can_use_a_session(caller, status):
    sid = await _open(OWNER)
    assert await _statuses(sid, caller) == [status] * 3
    assert await _messages(sid) == []


@pytest.mark.parametrize("caller", [OWNER, OPERATOR])
async def test_owner_and_operator_can_use_a_session(caller):
    assert await _statuses(await _open(OWNER), caller) == [200, 200, 200]


async def test_keyless_session_is_usable_by_id_only_with_the_flag(monkeypatch):
    """With ``ALLOW_ANONYMOUS_BUYER_WRITES`` off, an ownerless session is operator-only."""
    monkeypatch.setattr(get_settings(), "allow_anonymous_buyer_writes", True)
    assert await _statuses(await _open(None), None) == [200, 200, 200]
    kept = await _open(None)

    monkeypatch.setattr(get_settings(), "allow_anonymous_buyer_writes", False)
    assert await _statuses(kept, None) == [401, 401, 401]
    assert await _statuses(kept, OTHER) == [404, 404, 404]
    assert await _messages(kept) == []
    assert await _statuses(kept, OPERATOR) == [200, 200, 200]


async def test_session_opened_before_the_key_was_recorded():
    """Such sessions match on the buyer's pricing key, never on ``public``."""
    storage = await get_storage()
    no_identity = _record(key_id="key-a")
    for opener, caller, expected in [
        (OWNER, SAME_AGENCY, 200),
        (OWNER, OTHER, 404),
        (OWNER, None, 401),
        (no_identity, _record(key_id="key-b"), 404),
    ]:
        sid = await _open(opener)
        data = await storage.get_session(sid)
        assert data.pop("owner_key_id") == opener.key_id
        await storage.set_session(sid, data)
        assert (await _call("GET", f"/sessions/{sid}", record=caller)).status_code == expected


async def test_listing_needs_a_key_and_shows_only_your_own():
    mine, theirs, colleague = await _open(OWNER), await _open(OTHER), await _open(SAME_AGENCY)

    assert (await _call("GET", "/sessions")).status_code == 401

    resp = await _call("GET", "/sessions?buyer_key=agency:agency-other", record=OWNER)
    ids = {s["session_id"] for s in resp.json()["sessions"]}
    assert mine in ids and not ids & {theirs, colleague}

    resp = await _call("GET", "/sessions", record=OPERATOR)
    assert {mine, theirs, colleague} <= {s["session_id"] for s in resp.json()["sessions"]}


async def test_unknown_session_is_404_even_when_closing():
    assert await _statuses("does-not-exist", OPERATOR) == [404, 404, 404]
