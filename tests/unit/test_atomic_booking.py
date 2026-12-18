"""A quote books exactly one deal, however many requests race for it.

Booking claims the quote with ``compare_and_set`` before writing the deal,
and the booking route claims its idempotency key with ``set_if_absent``.
Concurrent requests share one SQLite connection, as they do on one worker;
a delay in the negotiation lookup holds every request between reading the
quote and claiming it, so the race happens on every run. Atomicity across
separate connections (workers) is covered by
``tests/integration/test_atomic_storage.py``.
"""

import asyncio
import itertools
import sys
from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

_broken_flows = ["ad_seller.flows.execution_activation_flow"]
for _mod_name in _broken_flows:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        _cls_name = _mod_name.rsplit(".", 1)[-1].replace("_", " ").title().replace(" ", "")
        setattr(_stub, _cls_name, type(_cls_name, (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.events.bus import InMemoryEventBus  # noqa: E402
from ad_seller.interfaces.api import deps  # noqa: E402
from ad_seller.interfaces.api.main import app  # noqa: E402
from ad_seller.services import deal_service  # noqa: E402
from ad_seller.storage.base import AtomicUpdateConflict, StorageBackend  # noqa: E402
from ad_seller.storage.sqlite_backend import SQLiteBackend  # noqa: E402
from ad_seller.storage.trust_verifications import TrustVerificationStore  # noqa: E402
from tests.unit.test_deal_booking_endpoints import (  # noqa: E402
    _authenticate,
    _make_available_quote,
)
from tests.unit.test_trust_tier_verification import _mock_catalog  # noqa: E402

QUOTE_ID = "qt-race"


@pytest.fixture
async def workers(tmp_path):
    backend = SQLiteBackend(f"sqlite:///{tmp_path}/race.db")
    await backend.connect()
    await backend.set_quote(QUOTE_ID, _make_available_quote(quote_id=QUOTE_ID))
    yield [backend, backend]
    await backend.disconnect()


def _slow_negotiation_lookup():
    original = deal_service._resolve_accepted_negotiation

    async def slow(storage, quote_id):
        await asyncio.sleep(0.05)
        return await original(storage, quote_id)

    return patch.object(deal_service, "_resolve_accepted_negotiation", slow)


def _round_robin(backends):
    cycle = itertools.cycle(backends)
    return patch(
        "ad_seller.storage.factory.get_storage", AsyncMock(side_effect=lambda: next(cycle))
    )


def _no_bus():
    return patch("ad_seller.events.bus.get_event_bus", AsyncMock(return_value=InMemoryEventBus()))


async def _deals_for_quote(storage):
    return [d for d in await storage.list_deals() if d.get("quote_id") == QUOTE_ID]


class TestBookDealRace:
    async def test_ten_concurrent_bookings_mint_one_deal(self, workers):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        with _round_robin(workers), _slow_negotiation_lookup(), _no_bus():
            outcomes = await asyncio.gather(
                *[deal_service.book_deal(request) for _ in range(10)], return_exceptions=True
            )

        booked = [o for o in outcomes if isinstance(o, dict)]
        refused = [o for o in outcomes if isinstance(o, HTTPException)]
        assert len(booked) == 1
        assert len(refused) == 9
        assert {r.detail["error"] for r in refused} == {"quote_already_booked"}
        deals = await _deals_for_quote(workers[1])
        assert [d["deal_id"] for d in deals] == [booked[0]["deal_id"]]
        quote = await workers[1].get_quote(QUOTE_ID)
        assert (quote["status"], quote["deal_id"]) == ("booked", booked[0]["deal_id"])

    async def test_failed_deal_write_releases_the_quote(self, workers):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            pytest.raises(RuntimeError),
        ):
            await deal_service.book_deal(request)

        assert await workers[1].get_quote(QUOTE_ID) == before
        with _round_robin(workers), _no_bus():
            retried = await deal_service.book_deal(request)
        assert (await workers[1].get_quote(QUOTE_ID))["deal_id"] == retried["deal_id"]

    async def test_stale_expiry_cannot_overwrite_a_booking(self, workers):
        stale = _make_available_quote(
            quote_id=QUOTE_ID, expires_at=(datetime.utcnow() - timedelta(minutes=1)).isoformat()
        )
        booked = {**stale, "status": "booked", "deal_id": "DEMO-WINNER"}
        await workers[0].set_quote(QUOTE_ID, booked)
        reader = MagicMock(wraps=workers[1])
        reader.get_quote = AsyncMock(return_value=stale)
        with _round_robin([reader]), pytest.raises(HTTPException) as err:
            await deal_service.book_deal(SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None))

        assert err.value.status_code == 410
        assert await workers[0].get_quote(QUOTE_ID) == booked


class TestBookDealInterrupted:
    @pytest.mark.parametrize("step", ["set_quote", "set_deal"])
    async def test_cancel_mid_write_releases_the_quote(self, workers, step):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], step, AsyncMock(side_effect=asyncio.CancelledError())),
            pytest.raises(asyncio.CancelledError),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].get_quote(QUOTE_ID) == before
        assert await _deals_for_quote(workers[0]) == []
        with _round_robin(workers), _no_bus():
            retried = await deal_service.book_deal(request)
        assert [d["deal_id"] for d in await _deals_for_quote(workers[0])] == [retried["deal_id"]]

    async def test_cancel_after_the_deal_row_is_written_removes_it(self, workers):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        original_set_deal = workers[0].set_deal

        async def write_then_cancel(deal_id, deal):
            await original_set_deal(deal_id, deal)
            raise asyncio.CancelledError()

        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", write_then_cancel),
            pytest.raises(asyncio.CancelledError),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].get_quote(QUOTE_ID) == before
        assert await _deals_for_quote(workers[0]) == []

    async def test_failed_undo_keeps_the_original_error(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(
                deal_service,
                "_claim_quote",
                AsyncMock(side_effect=[True, RuntimeError("locked")]),
            ),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert any(
            "Could not undo the claim on quote qt-race" in r.getMessage()
            and "RuntimeError" in r.getMessage()
            for r in caplog.records
        )


def _restore_warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "could not be restored" in r.getMessage()
    ]


def _set_deal_after_quote_changes(storage, change):
    async def set_deal(deal_id, deal):
        await change(storage)
        raise RuntimeError("disk")

    return patch.object(storage, "set_deal", set_deal)


async def _rebook_elsewhere(storage):
    quote = await storage.get_quote(QUOTE_ID)
    await storage.set_quote(QUOTE_ID, {**quote, "deal_id": "DEAL-OTHER"})


async def _drop_quote(storage):
    await storage.delete(f"quote:{QUOTE_ID}")


class TestQuoteRestoreAfterFailedBooking:
    async def test_lost_restore_is_logged_with_the_state_found(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            _set_deal_after_quote_changes(workers[0], _rebook_elsewhere),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        [message] = _restore_warnings(caplog)
        assert message.startswith("Quote qt-race could not be restored after booking deal ")
        assert message.endswith("stored status=booked deal_id=DEAL-OTHER")
        assert (await workers[0].get_quote(QUOTE_ID))["deal_id"] == "DEAL-OTHER"
        assert await _deals_for_quote(workers[0]) == []

    async def test_missing_quote_is_logged(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            _set_deal_after_quote_changes(workers[0], _drop_quote),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        [message] = _restore_warnings(caplog)
        assert message.endswith("stored status=missing deal_id=None")

    async def test_restored_quote_logs_nothing(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].get_quote(QUOTE_ID) == before
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    async def test_failed_deal_cleanup_is_logged_and_keeps_the_error(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(workers[0], "delete", AsyncMock(side_effect=OSError("io"))),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].get_quote(QUOTE_ID) == before
        assert any(
            "Could not remove deal" in r.getMessage() and "OSError" in r.getMessage()
            for r in caplog.records
        )

    async def test_failed_booking_leaves_no_order(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].list_orders() == []
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    async def test_order_is_removed_even_when_the_deal_cleanup_fails(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        real_delete = workers[0].delete

        async def deal_delete_fails(key):
            if key.startswith("deal:"):
                raise OSError("io")
            return await real_delete(key)

        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(workers[0], "delete", side_effect=deal_delete_fails),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].list_orders() == []
        assert any("Could not remove deal" in r.getMessage() for r in caplog.records)

    async def test_failed_order_cleanup_is_logged_and_keeps_the_error(self, workers, caplog):
        request = SimpleNamespace(quote_id=QUOTE_ID, audience_plan=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(workers[0], "delete_order", AsyncMock(side_effect=OSError("io"))),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
            pytest.raises(RuntimeError, match="disk"),
        ):
            await deal_service.book_deal(request)

        assert await workers[0].get_quote(QUOTE_ID) == before
        [message] = [
            r.getMessage() for r in caplog.records if "Could not remove order" in r.getMessage()
        ]
        assert "after booking deal DEMO-" in message and message.endswith("(OSError)")

    async def test_bulk_failed_order_cleanup_keeps_the_error(self, workers, caplog):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(workers[0], "delete_order", AsyncMock(side_effect=OSError("io"))),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
        ):
            [result] = await deal_service.bulk_deal_operations([op])

        assert (result["success"], result["error"]) == (False, "disk")
        assert await workers[0].get_quote(QUOTE_ID) == before
        assert any("Could not remove order" in r.getMessage() for r in caplog.records)

    async def test_bulk_failed_booking_leaves_no_order(self, workers):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
        ):
            [result] = await deal_service.bulk_deal_operations([op])

        assert result["success"] is False
        assert await workers[0].list_orders() == []

    async def test_bulk_restores_the_quote(self, workers):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        before = await workers[0].get_quote(QUOTE_ID)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
        ):
            [result] = await deal_service.bulk_deal_operations([op])

        assert (result["success"], result["error"]) == (False, "disk")
        assert await workers[0].get_quote(QUOTE_ID) == before

    async def test_bulk_lost_restore_is_logged(self, workers, caplog):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            _set_deal_after_quote_changes(workers[0], _rebook_elsewhere),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
        ):
            [result] = await deal_service.bulk_deal_operations([op])

        assert result["error"] == "disk"
        [message] = _restore_warnings(caplog)
        assert message.endswith("stored status=booked deal_id=DEAL-OTHER")

    async def test_bulk_failed_undo_keeps_the_original_error(self, workers, caplog):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        with (
            _round_robin(workers[:1]),
            _no_bus(),
            patch.object(workers[0], "set_deal", AsyncMock(side_effect=RuntimeError("disk"))),
            patch.object(
                deal_service,
                "_claim_quote",
                AsyncMock(side_effect=[True, RuntimeError("locked")]),
            ),
            caplog.at_level("WARNING", logger="ad_seller.services.deal_service"),
        ):
            [result] = await deal_service.bulk_deal_operations([op])

        assert result["error"] == "disk"
        assert any(
            "Could not undo the claim on quote qt-race" in r.getMessage() for r in caplog.records
        )


class TestBulkCreateRace:
    async def test_concurrent_bulk_creates_mint_one_deal(self, workers):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        original_get_quote = SQLiteBackend.get_quote

        async def slow_get_quote(self, quote_id):
            quote = await original_get_quote(self, quote_id)
            await asyncio.sleep(0.05)
            return quote

        with (
            _round_robin(workers),
            _no_bus(),
            patch.object(SQLiteBackend, "get_quote", slow_get_quote),
        ):
            batches = await asyncio.gather(
                *[deal_service.bulk_deal_operations([op]) for _ in range(6)]
            )

        results = [b[0] for b in batches]
        assert sum(r["success"] for r in results) == 1
        assert all("expected 'available'" in r["error"] for r in results if not r["success"])
        winner = next(r["deal_id"] for r in results if r["success"])
        assert [d["deal_id"] for d in await _deals_for_quote(workers[1])] == [winner]

    async def test_same_quote_twice_in_one_batch(self, workers):
        op = SimpleNamespace(action="create", quote_id=QUOTE_ID, notes=None)
        with _round_robin(workers[:1]), _no_bus():
            results = await deal_service.bulk_deal_operations([op, op])

        assert [r["success"] for r in results] == [True, False]
        assert (await workers[1].get_quote(QUOTE_ID))["deal_id"] == results[0]["deal_id"]


@pytest.fixture
def api(workers):
    _authenticate()
    app.dependency_overrides[deps._require_operator_api_key_record] = lambda: MagicMock()
    with (
        _round_robin(workers),
        _no_bus(),
        patch(
            "ad_seller.interfaces.api.main._get_static_product_catalog",
            return_value=_mock_catalog(),
        ),
    ):
        yield httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


def _book(api, key, quote_id=QUOTE_ID):
    return api.post("/api/v1/deals", json={"idempotency_key": key, "quote_id": quote_id})


class TestBookingRouteRace:
    async def test_same_key_concurrent_requests_mint_one_deal(self, api, workers):
        with _slow_negotiation_lookup():
            responses = await asyncio.gather(*[_book(api, "same-key") for _ in range(8)])

        ok = [r for r in responses if r.status_code == 200]
        busy = [r for r in responses if r.status_code == 409]
        assert len(ok) == 1
        assert len(busy) == 7
        assert {r.json()["detail"]["error"] for r in busy} == {"idempotency_in_progress"}
        assert {r.headers["retry-after"] for r in busy} == {"1"}
        deal_id = ok[0].json()["deal"]["deal_id"]
        assert [d["deal_id"] for d in await _deals_for_quote(workers[1])] == [deal_id]

        replay = await _book(api, "same-key")
        assert replay.status_code == 200
        assert replay.json()["deal"]["deal_id"] == deal_id

    async def test_distinct_keys_concurrent_requests_mint_one_deal(self, api, workers):
        with _slow_negotiation_lookup():
            responses = await asyncio.gather(*[_book(api, f"key-{i}") for i in range(8)])

        codes = sorted(r.status_code for r in responses)
        assert codes == [200] + [409] * 7
        refused = [r.json()["detail"]["error"] for r in responses if r.status_code == 409]
        assert set(refused) == {"quote_already_booked"}
        assert len(await _deals_for_quote(workers[1])) == 1

    async def test_different_body_while_in_flight_is_a_conflict(self, api, workers):
        await workers[0].set_quote("qt-other", _make_available_quote(quote_id="qt-other"))
        with _slow_negotiation_lookup():
            first, second = await asyncio.gather(
                _book(api, "shared-key"), _book(api, "shared-key", "qt-other")
            )

        assert sorted([first.status_code, second.status_code]) == [200, 409]
        loser = first if first.status_code == 409 else second
        assert loser.json()["detail"]["error"] == "idempotency_conflict"

    async def test_failed_booking_releases_the_key(self, api, workers):
        with (
            patch.object(deal_service, "book_deal", AsyncMock(side_effect=RuntimeError("down"))),
            pytest.raises(RuntimeError),
        ):
            await _book(api, "retry-key")

        assert not [k for k in await workers[0].keys("idempotency:deal:*") if "retry-key" in k]
        retried = await _book(api, "retry-key")
        assert retried.status_code == 200

    async def test_rejected_booking_releases_the_key(self, api, workers):
        await workers[0].set_quote(
            QUOTE_ID, {**await workers[0].get_quote(QUOTE_ID), "status": "booked"}
        )

        refused = await _book(api, "k-1")
        assert refused.status_code == 409
        assert refused.json()["detail"]["error"] == "quote_already_booked"
        assert not [k for k in await workers[0].keys("idempotency:deal:*") if "k-1" in k]


class TestKeyReleaseIsBestEffort:
    @pytest.mark.parametrize("failing", ["get", "delete"])
    async def test_release_failure_keeps_the_original_error(self, api, workers, caplog, failing):
        refused = HTTPException(status_code=409, detail={"error": "quote_already_booked"})
        original_get = workers[0].get

        async def get(key):
            if failing == "get" and key.startswith("idempotency:deal:") and release[0]:
                raise RuntimeError("database is locked")
            return await original_get(key)

        async def book(_request, buyer_id=None, buyer_context=None):
            release[0] = True
            raise refused

        release = [False]
        with (
            patch.object(workers[0], "get", get),
            patch.object(
                workers[0],
                "delete",
                AsyncMock(side_effect=RuntimeError("database is locked"))
                if failing == "delete"
                else workers[0].delete,
            ),
            patch.object(deal_service, "book_deal", book),
            caplog.at_level("WARNING", logger="ad_seller.interfaces.api.routers.deals"),
        ):
            response = await _book(api, "locked-key")

        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "quote_already_booked"
        assert any(
            "Could not release the idempotency claim for quote qt-race" in r.getMessage()
            and "RuntimeError" in r.getMessage()
            for r in caplog.records
        )

    async def test_cancelled_booking_releases_the_key(self, api, workers):
        with (
            patch.object(
                deal_service, "book_deal", AsyncMock(side_effect=asyncio.CancelledError())
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await _book(api, "cancel-key")

        assert not [k for k in await workers[0].keys("idempotency:deal:*") if "cancel-key" in k]
        assert (await _book(api, "cancel-key")).status_code == 200


class TestUpdateAtomically:
    async def test_concurrent_trust_index_appends_keep_every_record(self, workers):
        from iab_agentic_primitives.registry_client import VerifiedTrust

        stores = [TrustVerificationStore(w) for w in workers]
        verdict = VerifiedTrust(agent_id="ext-1", verified=True)
        records = await asyncio.gather(
            *[
                stores[i % 2].record_verification(
                    verdict,
                    agent_url="https://buyer.example.com",
                    claimed_tier="seat",
                    effective_ceiling="seat",
                    endpoint="POST /api/v1/quotes",
                )
                for i in range(20)
            ]
        )

        history = await stores[0].list_for_agent("https://buyer.example.com")
        assert {h["verification_id"] for h in history} == {r["verification_id"] for r in records}

    async def test_gives_up_after_losing_every_attempt(self):
        storage = MagicMock(spec=StorageBackend)
        storage.get = AsyncMock(return_value=[1])
        storage.compare_and_set = AsyncMock(return_value=False)

        with pytest.raises(AtomicUpdateConflict):
            await StorageBackend.update_atomically(storage, "k", lambda v: v + [2], attempts=3)
        assert storage.compare_and_set.await_count == 3

    async def test_first_write_creates_with_ttl(self, workers):
        stored = await workers[0].update_atomically("fresh", lambda v: (v or []) + ["a"], ttl=60)

        assert stored == ["a"]
        assert await workers[1].get("fresh") == ["a"]


class TestSqliteSetIfAbsent:
    async def test_only_one_concurrent_create_wins(self, workers):
        wins = await asyncio.gather(
            *[workers[i % 2].set_if_absent("claim", {"by": i}) for i in range(10)]
        )

        assert sum(wins) == 1
        assert await workers[1].get("claim") == {"by": wins.index(True)}

    async def test_existing_key_is_kept(self, workers):
        await workers[0].set("k", "old")

        assert await workers[1].set_if_absent("k", "new") is False
        assert await workers[0].get("k") == "old"

    async def test_expired_key_is_replaced_and_ttl_applies(self, workers):
        await workers[0].set("k", "old", ttl=1)
        await asyncio.sleep(1.1)

        assert await workers[1].set_if_absent("k", "new", ttl=1) is True
        assert await workers[0].get("k") == "new"
        await asyncio.sleep(1.1)
        assert await workers[0].get("k") is None
