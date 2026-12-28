"""Issue #205: consumed SSP approvals record the deal, can be released, and
concurrent decisions have one winner."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from ad_seller.events.approval import ApprovalGate
from ad_seller.events.bus import InMemoryEventBus
from ad_seller.events.models import ApprovalResponse, ApprovalStatus
from ad_seller.services.approval_service import release_approval, resume_flow
from ad_seller.storage.sqlite_backend import SQLiteBackend
from tests.unit.test_dsp_resolution_gate import TestResumeSSPDistribution as ResumeFixtures


@pytest.fixture
async def backend(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "approval.db"))
    await backend.connect()
    # A private bus: the global one would keep this database after the test.
    bus = AsyncMock(return_value=InMemoryEventBus())
    with (
        patch("ad_seller.storage.factory.get_storage", return_value=backend),
        patch("ad_seller.events.bus.get_event_bus", bus),
    ):
        yield backend
    await backend.disconnect()


async def _store(backend, **fields):
    request = ResumeFixtures()._approval_request(status=fields.pop("status"))
    request = request.model_copy(update=fields)
    await backend.set(f"approval:{request.approval_id}", request.model_dump(mode="json"))
    return request


@pytest.mark.asyncio
async def test_successful_resume_records_the_ssp_deal(backend):
    fixture = ResumeFixtures()
    request = await _store(backend, status=ApprovalStatus.APPROVED)
    response = ApprovalResponse(
        approval_id=request.approval_id, decision="approve", modifications={"selected_dsp_id": 52}
    )
    await backend.set(f"approval_response:{request.approval_id}", response.model_dump(mode="json"))
    deal = fixture._created_deal()
    registry, _ssp = fixture._mock_registry(deal)

    with patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry):
        await resume_flow(request.approval_id)

    stored = await backend.get(f"approval:{request.approval_id}")
    assert stored["status"] == "consumed"
    assert stored["ssp_deal_id"] == deal.deal_id
    assert stored["external_deal_id"] == deal.external_deal_id


@pytest.mark.asyncio
@pytest.mark.parametrize("consumed_at", [None, datetime.utcnow() - timedelta(hours=1)])
async def test_release_sends_a_stuck_approval_to_reconciliation(backend, consumed_at):
    request = await _store(backend, status=ApprovalStatus.CONSUMED, consumed_at=consumed_at)

    result = await release_approval(request.approval_id)

    assert result["status"] == "outcome_unknown"
    assert (await backend.get(f"approval:{request.approval_id}"))["status"] == "outcome_unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"status": ApprovalStatus.APPROVED},
        {"status": ApprovalStatus.CONSUMED, "ssp_deal_id": "ssp-1"},
        {"status": ApprovalStatus.CONSUMED, "consumed_at": datetime.utcnow()},
    ],
    ids=["not-consumed", "deal-already-created", "create-may-be-running"],
)
async def test_release_refuses(backend, fields):
    request = await _store(backend, **fields)

    with pytest.raises(HTTPException) as error:
        await release_approval(request.approval_id)

    assert error.value.status_code == 409
    stored = await backend.get(f"approval:{request.approval_id}")
    assert stored["status"] == fields["status"].value


@pytest.mark.asyncio
async def test_concurrent_decisions_have_one_winner(backend):
    request = await _store(backend, status=ApprovalStatus.PENDING, expires_at=None)
    key = f"approval:{request.approval_id}"
    original, arrived, ready = backend.get, 0, asyncio.Event()

    async def get(name):
        nonlocal arrived
        value = await original(name)
        if name == key:
            arrived += 1
            if arrived >= 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
        return value

    backend.get = get
    gate = ApprovalGate(backend)
    results = await asyncio.gather(
        gate.submit_decision(request.approval_id, "approve"),
        gate.submit_decision(request.approval_id, "reject"),
        return_exceptions=True,
    )

    winners = [r for r in results if isinstance(r, ApprovalResponse)]
    assert len(winners) == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1
    stored_response = (await original(key))["response"]
    assert stored_response["decision"] == winners[0].decision


@pytest.mark.asyncio
async def test_decision_survives_a_failed_response_write(backend):
    request = await _store(backend, status=ApprovalStatus.PENDING, expires_at=None)
    original = backend.set

    async def fail_response_writes(key, value, ttl=None):
        if key.startswith("approval_response:"):
            raise OSError("disk full")
        await original(key, value, ttl)

    backend.set = fail_response_writes
    gate = ApprovalGate(backend)
    await gate.submit_decision(request.approval_id, "reject", reason="too cheap")

    assert (await gate.get_response(request.approval_id)).reason == "too cheap"
    assert (await resume_flow(request.approval_id))["status"] == "reject"
