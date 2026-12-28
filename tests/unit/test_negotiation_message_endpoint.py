# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""EP-12.2: the canonical negotiation wire edge accepts the shared
``NegotiationMessage`` — the seller side of the historical 422.

POST /api/v1/negotiations/messages must validate the SAME message the
buyer emits (required ``action`` enum + ``buyer_price`` as Money) and
answer the shared ``NegotiationRoundResponse``. The malformed legacy
payload (bare ``{"price": <float>}`` with no ``action``) must fail
validation; a well-formed counter must NOT.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

# Stub execution_activation_flow (cancel-scope leak on ad-server
# connection failure, unresolved -- issue #60 part 2).
_broken_flows = [
    "ad_seller.flows.execution_activation_flow",
]
for _mod_name in _broken_flows:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        _cls_name = _mod_name.rsplit(".", 1)[-1].replace("_", " ").title().replace(" ", "")
        setattr(_stub, _cls_name, type(_cls_name, (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402

_COUNTER_RESULT = {
    "negotiation_id": "neg-1",
    "round_number": 1,
    "action": "counter",
    "buyer_price": 25.0,
    "seller_price": 30.0,
    "concession_pct": 0.1,
    "cumulative_concession_pct": 0.1,
    "rationale": "Counter at $30.00",
    "status": "active",
    "rounds_remaining": 4,
}


@pytest.fixture
def client():
    from ad_seller.models.buyer_identity import BuyerIdentity

    app.dependency_overrides[_get_optional_api_key_record] = lambda: SimpleNamespace(
        identity=BuyerIdentity(agency_id="agency-1")
    )
    transport = ASGITransport(app=app)
    c = httpx.AsyncClient(transport=transport, base_url="http://test")
    yield c
    app.dependency_overrides.clear()


@pytest.fixture
def mock_storage():
    """In-memory dict-backed mock storage.

    Stubs both the generic KV path (idempotency) and get_negotiation, since
    apply_terminal_action reads the latter directly — an un-stubbed
    AsyncMock attribute returns a truthy Mock, not None, which breaks its
    "no stored negotiation" no-op path.
    """
    store = {"proposal:prop-1": {"negotiation_owner": "agency:agency-1"}}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    storage.get_proposal = AsyncMock(side_effect=lambda pid: store.get(f"proposal:{pid}"))
    storage.get_negotiation = AsyncMock(side_effect=lambda pid: store.get(f"negotiation:{pid}"))
    storage.set_negotiation = AsyncMock(
        side_effect=lambda pid, data: store.__setitem__(f"negotiation:{pid}", data)
    )
    storage._store = store
    return storage


class TestSharedNegotiationMessage:
    async def test_counter_with_money_and_action_is_accepted(self, client, mock_storage):
        """A well-formed shared counter validates and returns the shared round."""
        counter = AsyncMock(return_value=_COUNTER_RESULT)
        with (
            patch("ad_seller.services.negotiation_service.counter_proposal", new=counter),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            async with client as c:
                resp = await c.post(
                    "/api/v1/negotiations/messages",
                    json={
                        "idempotency_key": "idem-neg-1",
                        "action": "counter",
                        "proposal_id": "prop-1",
                        "buyer_price": {"amount_micros": 25_000_000, "currency": "USD"},
                    },
                )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["negotiation_id"] == "neg-1"
        assert body["status"] == "active"
        assert body["round"]["action"] == "counter"
        # Money in micros both ways.
        assert body["round"]["buyer_price"]["amount_micros"] == 25_000_000
        assert body["round"]["seller_price"]["amount_micros"] == 30_000_000
        assert body["rounds_remaining"] == 4
        # buyer_price (Money) was decoded to internal float dollars for the
        # untouched service.
        assert counter.await_args.kwargs["buyer_price"] == 25.0

    async def test_missing_action_is_422(self, client):
        """The action-less payload that caused the historical 422 still 422s."""
        async with client as c:
            resp = await c.post(
                "/api/v1/negotiations/messages",
                json={
                    "idempotency_key": "idem-neg-2",
                    "proposal_id": "prop-1",
                    "buyer_price": {"amount_micros": 25_000_000, "currency": "USD"},
                },
            )
        assert resp.status_code == 422

    async def test_legacy_bare_price_payload_is_422(self, client):
        """The retired buyer payload ``{"price": <float>}`` does not validate."""
        async with client as c:
            resp = await c.post(
                "/api/v1/negotiations/messages",
                json={"price": 5.0},
            )
        assert resp.status_code == 422

    async def test_counter_without_buyer_price_is_422(self, client):
        """Shared validator: 'counter' requires buyer_price."""
        async with client as c:
            resp = await c.post(
                "/api/v1/negotiations/messages",
                json={
                    "idempotency_key": "idem-neg-3",
                    "action": "counter",
                    "proposal_id": "prop-1",
                },
            )
        assert resp.status_code == 422

    async def test_reject_records_terminal_round(self, client, mock_storage):
        """A walk-away is recorded as a terminal round, not silently dropped."""
        mock_storage._store["proposal:neg-9"] = {"negotiation_owner": "agency:agency-1"}
        status_data = {
            "negotiation_id": "neg-9",
            "status": "active",
            "rounds": [
                {
                    "round_number": 2,
                    "buyer_price": 24.0,
                    "seller_price": 28.0,
                    "rationale": "prior round",
                }
            ],
        }
        with (
            patch(
                "ad_seller.services.negotiation_service.get_negotiation_status",
                new=AsyncMock(return_value=status_data),
            ),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            async with client as c:
                resp = await c.post(
                    "/api/v1/negotiations/messages",
                    json={
                        "idempotency_key": "idem-neg-4",
                        "action": "reject",
                        "negotiation_id": "neg-9",
                    },
                )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "rejected"
        assert body["round"]["action"] == "reject"
        assert body["round"]["buyer_price"]["amount_micros"] == 24_000_000


# =============================================================================
# POST /api/v1/negotiations/messages — idempotency (FD-12, issue #51)
# =============================================================================


class TestNegotiationMessageIdempotency:
    async def test_replay_same_key_same_body_returns_same_round_no_second_call(
        self, client, mock_storage
    ):
        """Replaying an identical counter must not consume a second round
        from the negotiation's max_rounds budget."""
        counter = AsyncMock(return_value=_COUNTER_RESULT)
        body = {
            "idempotency_key": "idem-replay-1",
            "action": "counter",
            "proposal_id": "prop-1",
            "buyer_price": {"amount_micros": 25_000_000, "currency": "USD"},
        }
        with (
            patch("ad_seller.services.negotiation_service.counter_proposal", new=counter),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            async with client as c:
                first = await c.post("/api/v1/negotiations/messages", json=body)
                second = await c.post("/api/v1/negotiations/messages", json=body)

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json() == second.json()
        # The underlying negotiation engine ran exactly once.
        assert counter.await_count == 1

    async def test_reused_key_different_body_returns_409(self, client, mock_storage):
        """Same idempotency_key with a different buyer_price is a conflict,
        not a second round."""
        counter = AsyncMock(return_value=_COUNTER_RESULT)
        with (
            patch("ad_seller.services.negotiation_service.counter_proposal", new=counter),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            async with client as c:
                first = await c.post(
                    "/api/v1/negotiations/messages",
                    json={
                        "idempotency_key": "idem-conflict-1",
                        "action": "counter",
                        "proposal_id": "prop-1",
                        "buyer_price": {"amount_micros": 25_000_000, "currency": "USD"},
                    },
                )
                second = await c.post(
                    "/api/v1/negotiations/messages",
                    json={
                        "idempotency_key": "idem-conflict-1",
                        "action": "counter",
                        "proposal_id": "prop-1",
                        "buyer_price": {"amount_micros": 27_000_000, "currency": "USD"},
                    },
                )

        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"]["error"] == "idempotency_conflict"
        assert counter.await_count == 1

    async def test_idempotency_key_scoped_per_buyer(self, client, mock_storage):
        """A record stored under one buyer's scope must not short-circuit a
        different buyer reusing the same client-chosen key."""
        counter = AsyncMock(return_value=_COUNTER_RESULT)
        # As if a different buyer already used this exact key.
        mock_storage._store["idempotency:negotiation:agency:other-buyer:idem-shared"] = {
            "response": {**_COUNTER_RESULT, "negotiation_id": "neg-other-buyer"},
            "payload_hash": "not-the-real-hash",
        }
        with (
            patch("ad_seller.services.negotiation_service.counter_proposal", new=counter),
            patch("ad_seller.storage.factory.get_storage", return_value=mock_storage),
        ):
            async with client as c:
                resp = await c.post(
                    "/api/v1/negotiations/messages",
                    json={
                        "idempotency_key": "idem-shared",
                        "action": "counter",
                        "proposal_id": "prop-1",
                        "buyer_price": {"amount_micros": 25_000_000, "currency": "USD"},
                        "buyer_identity": {"advertiser_id": "adv-buyer-b"},
                    },
                )

        assert resp.status_code == 200
        # Reached the real engine — the other buyer's stored record was
        # correctly scoped out of this buyer's lookup.
        assert counter.await_count == 1
        assert resp.json()["negotiation_id"] != "neg-other-buyer"
        assert "idempotency:negotiation:agency:agency-1:idem-shared" in mock_storage._store
        assert (
            "idempotency:negotiation:advertiser:adv-buyer-b:idem-shared" not in mock_storage._store
        )
