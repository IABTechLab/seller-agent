"""Unit tests for DSP-resolution approval gating in deal_service/approval_service.

Covers:
- _resolve_dsp_id_or_pending_approval: dsp_id passthrough, no-seat-ids
  short-circuit, single-match resolution, zero-match error, and
  multi-match approval gating
- _resume_ssp_distribution: reject short-circuits, missing selected_dsp_id
  raises, approve applies the human's selection and creates the deal
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from ad_seller.clients.ssp_base import SSPDealCreateRequest, SSPDealType, SSPType
from ad_seller.clients.ssp_index_exchange import DspSeatMatch
from ad_seller.events.models import ApprovalRequest, ApprovalResponse, ApprovalStatus
from ad_seller.services.approval_service import _resume_ssp_distribution
from ad_seller.services.deal_service import _resolve_dsp_id_or_pending_approval


def _create_request(**overrides) -> SSPDealCreateRequest:
    defaults = dict(
        deal_type=SSPDealType.PMP,
        name="Test Deal",
        cpm=15.0,
        buyer_seat_ids=["acc-100522"],
        external_deal_id="EXT-DEAL-001",
        account_id=12345,
    )
    defaults.update(overrides)
    return SSPDealCreateRequest(**defaults)


class TestResolveDspIdOrPendingApproval:
    @pytest.mark.asyncio
    async def test_returns_none_when_dsp_id_already_set(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock()
        request = _create_request(dsp_id=17)

        result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result is None
        ssp.resolve_dsp_ids_for_seat_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_none_when_no_buyer_seat_ids(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock()
        request = _create_request(buyer_seat_ids=[])

        result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result is None
        ssp.resolve_dsp_ids_for_seat_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_none_when_ssp_lacks_resolver(self):
        ssp = MagicMock(spec=["ssp_type", "create_deal"])
        request = _create_request()

        result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result is None
        assert request.dsp_id is None

    @pytest.mark.asyncio
    async def test_single_match_sets_dsp_id(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[DspSeatMatch(dsp_id=17, requested_seat_id="acc-100522", status="A")]
        )
        request = _create_request()

        result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result is None
        assert request.dsp_id == 17

    @pytest.mark.asyncio
    async def test_no_match_raises_400(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(return_value=[])
        request = _create_request()

        with pytest.raises(HTTPException) as exc_info:
            await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail["error"] == "dsp_resolution_failed"

    @pytest.mark.asyncio
    async def test_seats_on_different_dsps_raises_400(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[
                DspSeatMatch(dsp_id=17, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=52, requested_seat_id="seat-b", status="A"),
            ]
        )
        request = _create_request(buyer_seat_ids=["seat-a", "seat-b"])

        with pytest.raises(HTTPException) as exc_info:
            await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail["error"] == "dsp_resolution_failed"
        assert "separate deal per DSP" in exc_info.value.detail["message"]
        assert request.dsp_id is None

    @pytest.mark.asyncio
    async def test_one_seat_unmatched_raises_400(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[DspSeatMatch(dsp_id=17, requested_seat_id="seat-a", status="A")]
        )
        request = _create_request(buyer_seat_ids=["seat-a", "seat-b"])

        with pytest.raises(HTTPException) as exc_info:
            await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert exc_info.value.status_code == 400
        assert "seat-b" in exc_info.value.detail["message"]
        assert "seat-a" not in exc_info.value.detail["message"]

    @pytest.mark.asyncio
    async def test_overlapping_seats_resolve_to_shared_dsp(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[
                DspSeatMatch(dsp_id=17, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=52, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=17, requested_seat_id="seat-b", status="A"),
            ]
        )
        request = _create_request(buyer_seat_ids=["seat-a", "seat-b"])

        result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result is None
        assert request.dsp_id == 17

    @pytest.mark.asyncio
    async def test_match_resolves_when_extended_seat_id_differs_from_requested(self):
        ssp = MagicMock()
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[
                DspSeatMatch(
                    dsp_id=17,
                    requested_seat_id="acc-100522",
                    extended_seat_id="ACC-100522-NORMALIZED",
                    status="A",
                )
            ]
        )
        request = _create_request(buyer_seat_ids=["acc-100522"])

        await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert request.dsp_id == 17

    @pytest.mark.asyncio
    async def test_gate_candidates_limited_to_dsps_shared_by_all_seats(self):
        ssp = MagicMock()
        ssp.ssp_type = SSPType.INDEX_EXCHANGE
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[
                DspSeatMatch(dsp_id=17, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=52, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=99, requested_seat_id="seat-a", status="A"),
                DspSeatMatch(dsp_id=17, requested_seat_id="seat-b", status="A"),
                DspSeatMatch(dsp_id=52, requested_seat_id="seat-b", status="A"),
            ]
        )
        request = _create_request(buyer_seat_ids=["seat-a", "seat-b"])
        mock_gate_instance = MagicMock()
        mock_gate_instance.request_approval = AsyncMock(return_value=MagicMock(approval_id="a"))

        with (
            patch(
                "ad_seller.storage.factory.get_storage",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch("ad_seller.events.approval.ApprovalGate", return_value=mock_gate_instance),
        ):
            result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result["status"] == "pending_approval"
        candidates = mock_gate_instance.request_approval.call_args.kwargs["context"]["candidates"]
        assert {c["dsp_id"] for c in candidates} == {17, 52}

    @pytest.mark.asyncio
    async def test_multiple_matches_requests_approval_and_returns_pending(self):
        ssp = MagicMock()
        ssp.ssp_type = SSPType.INDEX_EXCHANGE
        ssp.resolve_dsp_ids_for_seat_ids = AsyncMock(
            return_value=[
                DspSeatMatch(dsp_id=17, requested_seat_id="acc-100522", status="A"),
                DspSeatMatch(dsp_id=52, requested_seat_id="acc-100522", status="A"),
            ]
        )
        request = _create_request()

        mock_approval_request = MagicMock(approval_id="apr-999")
        mock_gate_instance = MagicMock()
        mock_gate_instance.request_approval = AsyncMock(return_value=mock_approval_request)

        with (
            patch(
                "ad_seller.storage.factory.get_storage",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch(
                "ad_seller.events.approval.ApprovalGate",
                return_value=mock_gate_instance,
            ),
        ):
            result = await _resolve_dsp_id_or_pending_approval(ssp, request, "deal-1")

        assert result == {
            "status": "pending_approval",
            "approval_id": "apr-999",
            "message": (
                "Seat ID(s) ['acc-100522'] matched multiple DSPs [17, 52]; a human must "
                "select the correct one via POST /approvals/apr-999/decide "
                '(modifications={"selected_dsp_id": <id>}) before this deal can be created.'
            ),
        }
        assert request.dsp_id is None  # left unresolved — resume path sets it

        call_kwargs = mock_gate_instance.request_approval.call_args.kwargs
        assert call_kwargs["flow_type"] == "ssp_distribution"
        assert call_kwargs["gate_name"] == "dsp_resolution"
        assert call_kwargs["deal_id"] == "deal-1"
        assert call_kwargs["context"]["seat_ids"] == ["acc-100522"]
        assert {c["dsp_id"] for c in call_kwargs["context"]["candidates"]} == {17, 52}
        assert call_kwargs["flow_state_snapshot"]["ssp_name"] == "index_exchange"
        assert call_kwargs["flow_state_snapshot"]["create_request"]["external_deal_id"] == (
            "EXT-DEAL-001"
        )


def _storage(request=None):
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))

    async def compare_and_set(key, expected, value):
        if key not in store or store[key] != expected:
            return False
        store[key] = value
        return True

    storage.compare_and_set = AsyncMock(side_effect=compare_and_set)
    if request is not None:
        store[f"approval:{request.approval_id}"] = request.model_dump(mode="json")
    storage._store = store
    return storage


class TestResumeSSPDistribution:
    def _approval_request(self, **overrides):
        defaults = dict(
            status=ApprovalStatus.APPROVED,
            approval_id="apr-999",
            event_id="evt-1",
            flow_id="ssp-distribute-deal-1",
            flow_type="ssp_distribution",
            gate_name="dsp_resolution",
            deal_id="deal-1",
            context={"candidates": [{"dsp_id": 52}, {"dsp_id": 85}]},
            flow_state_snapshot={
                "ssp_name": "index_exchange",
                "create_request": _create_request().model_dump(mode="json"),
            },
        )
        defaults.update(overrides)
        return ApprovalRequest(**defaults)

    def _mock_registry(self, created_deal=None, create_side_effect=None):
        mock_ssp = AsyncMock()
        mock_ssp.create_deal = AsyncMock(return_value=created_deal, side_effect=create_side_effect)
        mock_ssp.__aenter__ = AsyncMock(return_value=mock_ssp)
        mock_ssp.__aexit__ = AsyncMock(return_value=False)
        mock_registry = MagicMock()
        mock_registry.get_client.return_value = mock_ssp
        return mock_registry, mock_ssp

    def _created_deal(self):
        created_deal = MagicMock()
        created_deal.deal_id = "EXT-DEAL-001"
        created_deal.ssp_name = "Index Exchange"
        created_deal.ssp_type = SSPType.INDEX_EXCHANGE
        created_deal.status = MagicMock(value="active")
        created_deal.model_dump.return_value = {"deal_id": "EXT-DEAL-001"}
        return created_deal

    @pytest.mark.asyncio
    async def test_reject_returns_without_creating_deal(self):
        request = self._approval_request()
        response = ApprovalResponse(approval_id="apr-999", decision="reject")

        with patch("ad_seller.clients.ssp_factory.build_ssp_registry") as mock_build:
            result = await _resume_ssp_distribution(request, response)

        mock_build.assert_not_called()
        assert result == {
            "deal_id": "deal-1",
            "status": "reject",
            "resumed_from_approval": "apr-999",
        }

    @pytest.mark.asyncio
    async def test_approve_missing_selected_dsp_id_raises_400(self):
        request = self._approval_request()
        response = ApprovalResponse(approval_id="apr-999", decision="approve", modifications={})

        with pytest.raises(HTTPException) as exc_info:
            await _resume_ssp_distribution(request, response)

        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_approve_with_selected_dsp_id_creates_deal(self):
        request = self._approval_request()
        response = ApprovalResponse(
            approval_id="apr-999",
            decision="approve",
            modifications={"selected_dsp_id": 52},
        )

        created_deal = MagicMock()
        created_deal.deal_id = "EXT-DEAL-001"
        created_deal.ssp_name = "Index Exchange"
        created_deal.ssp_type = SSPType.INDEX_EXCHANGE
        created_deal.status = MagicMock(value="active")
        created_deal.model_dump.return_value = {"deal_id": "EXT-DEAL-001"}

        mock_ssp = AsyncMock()
        mock_ssp.create_deal = AsyncMock(return_value=created_deal)
        mock_ssp.__aenter__ = AsyncMock(return_value=mock_ssp)
        mock_ssp.__aexit__ = AsyncMock(return_value=False)

        mock_registry = MagicMock()
        mock_registry.get_client.return_value = mock_ssp
        storage = _storage(request)

        with (
            patch(
                "ad_seller.clients.ssp_factory.build_ssp_registry",
                return_value=mock_registry,
            ),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            result = await _resume_ssp_distribution(request, response)

        mock_registry.get_client.assert_called_once_with("index_exchange")
        create_request_arg = mock_ssp.create_deal.call_args.args[0]
        assert create_request_arg.dsp_id == 52
        assert create_request_arg.external_deal_id == "EXT-DEAL-001"
        assert result["resumed_from_approval"] == "apr-999"
        assert result["deal_id"] == "EXT-DEAL-001"

    @pytest.mark.asyncio
    async def test_approve_with_selected_dsp_id_outside_candidates_raises_400(self):
        request = self._approval_request()
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 999}
        )
        registry, ssp = self._mock_registry()

        with patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry):
            with pytest.raises(HTTPException) as exc_info:
                await _resume_ssp_distribution(request, response)

        assert exc_info.value.status_code == 400
        assert "candidate" in exc_info.value.detail
        ssp.create_deal.assert_not_called()

    @pytest.mark.asyncio
    async def test_approve_marks_approval_consumed(self):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 52}
        )
        registry, _ = self._mock_registry(self._created_deal())
        storage = _storage(request)

        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            await _resume_ssp_distribution(request, response)

        assert storage._store["approval:apr-999"]["status"] == "consumed"

    @pytest.mark.asyncio
    async def test_second_resume_returns_409_and_does_not_create_deal_again(self):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 52}
        )
        registry, ssp = self._mock_registry(self._created_deal())
        storage = _storage(request)

        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            await _resume_ssp_distribution(request, response)
            consumed = ApprovalRequest(**storage._store["approval:apr-999"])
            with pytest.raises(HTTPException) as exc_info:
                await _resume_ssp_distribution(consumed, response)

        assert exc_info.value.status_code == 409
        assert ssp.create_deal.call_count == 1

    @pytest.mark.asyncio
    async def test_failed_create_deal_restores_approved_status_for_retry(self):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 52}
        )
        registry, _ = self._mock_registry(create_side_effect=RuntimeError("IX down"))
        storage = _storage(request)

        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            with pytest.raises(RuntimeError):
                await _resume_ssp_distribution(request, response)

        assert storage._store["approval:apr-999"]["status"] == "approved"


class TestResumeSSPDistributionHardening:
    _approval_request = TestResumeSSPDistribution._approval_request
    _mock_registry = TestResumeSSPDistribution._mock_registry
    _created_deal = TestResumeSSPDistribution._created_deal

    async def _resume(self, modifications, create_side_effect=None):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications=modifications
        )
        registry, ssp = self._mock_registry(
            self._created_deal(), create_side_effect=create_side_effect
        )
        storage = _storage(request)
        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            try:
                result = await _resume_ssp_distribution(request, response)
            finally:
                self.storage = storage
        return result, ssp

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [
            {"dsp_id": 999},
            {"external_deal_id": "OTHER"},
            {"cmp": 99},
            {"buyer_seat_ids": ["seat-solo"]},
        ],
    )
    async def test_disallowed_or_unknown_modification_keys_return_400(self, extra):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999",
            decision="approve",
            modifications={"selected_dsp_id": 52, **extra},
        )
        registry, ssp = self._mock_registry(self._created_deal())
        with patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry):
            with pytest.raises(HTTPException) as exc_info:
                await _resume_ssp_distribution(request, response)
        assert exc_info.value.status_code == 400
        assert next(iter(extra)) in exc_info.value.detail
        ssp.create_deal.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_modifications_are_applied(self):
        _, ssp = await self._resume({"selected_dsp_id": 52, "cpm": 7.5, "account_id": 4242})
        sent = ssp.create_deal.call_args.args[0]
        assert (sent.cpm, sent.account_id) == (7.5, 4242)

    @pytest.mark.asyncio
    async def test_invalid_modification_value_returns_400_without_creating(self):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999",
            decision="approve",
            modifications={"selected_dsp_id": 52, "cpm": "not-a-number"},
        )
        registry, ssp = self._mock_registry(self._created_deal())
        with patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry):
            with pytest.raises(HTTPException) as exc_info:
                await _resume_ssp_distribution(request, response)
        assert exc_info.value.status_code == 400
        ssp.create_deal.assert_not_called()

    @pytest.mark.asyncio
    async def test_outcome_unknown_leaves_approval_consumed(self):
        from ad_seller.clients.ssp_base import SSPDealOutcomeUnknownError

        with pytest.raises(HTTPException) as exc_info:
            await self._resume(
                {"selected_dsp_id": 52},
                create_side_effect=SSPDealOutcomeUnknownError("check Index"),
            )
        assert exc_info.value.status_code == 502
        assert self.storage._store["approval:apr-999"]["status"] == "outcome_unknown"

    @pytest.mark.asyncio
    async def test_authentication_failure_maps_to_502_and_restores_approved(self):
        from ad_seller.clients.ssp_base import SSPAuthenticationError

        with pytest.raises(HTTPException) as exc_info:
            await self._resume(
                {"selected_dsp_id": 52},
                create_side_effect=SSPAuthenticationError("Index Exchange login was rejected"),
            )
        assert exc_info.value.status_code == 502
        assert "login was rejected" in exc_info.value.detail
        assert self.storage._store["approval:apr-999"]["status"] == "approved"

    @pytest.mark.asyncio
    async def test_unconfigured_ssp_maps_to_503_without_consuming(self):
        request = self._approval_request(status=ApprovalStatus.APPROVED)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 52}
        )
        registry, ssp = self._mock_registry(self._created_deal())
        registry.get_client.side_effect = KeyError("SSP 'index_exchange' not registered")
        storage = _storage()
        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await _resume_ssp_distribution(request, response)

        assert exc_info.value.status_code == 503
        assert "index_exchange" in exc_info.value.detail
        assert "approval:apr-999" not in storage._store
        ssp.create_deal.assert_not_called()

    async def _resume_unknown(self, find_result=None, find_side_effect=None):
        request = self._approval_request(status=ApprovalStatus.OUTCOME_UNKNOWN)
        response = ApprovalResponse(
            approval_id="apr-999", decision="approve", modifications={"selected_dsp_id": 52}
        )
        registry, ssp = self._mock_registry(self._created_deal())
        ssp.find_deal_by_external_id = AsyncMock(
            return_value=find_result, side_effect=find_side_effect
        )
        storage = _storage(request)
        self.storage = storage
        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=registry),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
        ):
            result = await _resume_ssp_distribution(request, response)
        return result, ssp

    @pytest.mark.asyncio
    async def test_resuming_outcome_unknown_returns_existing_deal_without_posting(self):
        result, ssp = await self._resume_unknown(find_result=self._created_deal())

        assert result["deal_id"] == "EXT-DEAL-001"
        ssp.create_deal.assert_not_called()
        ssp.find_deal_by_external_id.assert_awaited_once_with("EXT-DEAL-001", 12345)
        assert self.storage._store["approval:apr-999"]["status"] == "consumed"

    @pytest.mark.asyncio
    async def test_resuming_outcome_unknown_with_absent_deal_restores_approved(self):
        with pytest.raises(HTTPException) as exc_info:
            await self._resume_unknown(find_result=None)

        assert exc_info.value.status_code == 409
        assert "Resume again" in exc_info.value.detail
        assert self.storage._store["approval:apr-999"]["status"] == "approved"

    @pytest.mark.asyncio
    async def test_resuming_outcome_unknown_with_failed_lookup_stays_unknown(self):
        from ad_seller.clients.ssp_base import SSPDealOutcomeUnknownError

        with pytest.raises(HTTPException) as exc_info:
            await self._resume_unknown(find_side_effect=SSPDealOutcomeUnknownError("still down"))

        assert exc_info.value.status_code == 502
        assert self.storage._store["approval:apr-999"]["status"] == "outcome_unknown"


class TestDecideTimeValidation:
    """A bad dsp_resolution decision is rejected while the approval is still pending."""

    def _stored_request(self, storage):
        request = TestResumeSSPDistribution._approval_request(None, status=ApprovalStatus.PENDING)
        storage._store["approval:apr-999"] = request.model_dump(mode="json")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "modifications",
        [
            {"selected_dsp_id": 999},
            {"selected_dsp_id": 52, "cpm": "not-a-number"},
            {"selected_dsp_id": 52, "cmp": 99},
            {},
        ],
    )
    async def test_bad_decision_returns_400_and_stays_pending(self, modifications):
        from ad_seller.services.approval_service import decide_approval

        storage = _storage()
        self._stored_request(storage)
        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            with pytest.raises(HTTPException) as exc_info:
                await decide_approval("apr-999", "approve", modifications=modifications)

        assert exc_info.value.status_code == 400
        assert storage._store["approval:apr-999"]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_valid_decision_is_accepted(self):
        from ad_seller.services.approval_service import decide_approval

        storage = _storage()
        self._stored_request(storage)
        with patch("ad_seller.storage.factory.get_storage", return_value=storage):
            result = await decide_approval(
                "apr-999", "approve", modifications={"selected_dsp_id": 52, "cpm": 9.5}
            )

        assert result["decision"] == "approve"


class TestDirectDistributeErrors:
    @pytest.mark.asyncio
    async def test_outcome_unknown_maps_to_502(self):
        from ad_seller.clients.ssp_base import SSPDealOutcomeUnknownError

        exc_info, client = await self._distribute(SSPDealOutcomeUnknownError("check Index"))

        assert exc_info.value.status_code == 502
        assert exc_info.value.detail["error"] == "outcome_unknown"
        assert client.create_deal.call_args.args[0].targeting == {"geo": ["US"]}

    @pytest.mark.asyncio
    async def test_authentication_failure_maps_to_502(self):
        from ad_seller.clients.ssp_base import SSPAuthenticationError

        exc_info, _ = await self._distribute(
            SSPAuthenticationError("Index Exchange login was rejected")
        )

        assert exc_info.value.status_code == 502
        assert exc_info.value.detail == {
            "error": "ssp_authentication_failed",
            "message": "Index Exchange login was rejected",
        }

    async def _distribute(self, create_side_effect):
        from types import SimpleNamespace

        from ad_seller.services import deal_service

        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.create_deal = AsyncMock(side_effect=create_side_effect)
        ssp_registry = MagicMock()
        ssp_registry.list_ssps.return_value = ["index_exchange"]
        ssp_registry.get_client.return_value = client
        storage = AsyncMock()
        storage.get_deal = AsyncMock(return_value=None)
        request = SimpleNamespace(
            deal_id="deal-1",
            deal_type="PMP",
            name="n",
            advertiser=None,
            cpm=1.0,
            buyer_seat_ids=None,
            account_id=1,
            start_date=None,
            end_date=None,
            targeting={"geo": ["US"]},
            ssp_name="index_exchange",
            inventory_type=None,
        )

        with (
            patch("ad_seller.clients.ssp_factory.build_ssp_registry", return_value=ssp_registry),
            patch("ad_seller.clients.deal_sync_factory.build_deal_sync_registry"),
            patch("ad_seller.storage.factory.get_storage", return_value=storage),
            patch.object(
                deal_service, "_resolve_dsp_id_or_pending_approval", AsyncMock(return_value=None)
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await deal_service.distribute_deal_via_ssp(request)

        return exc_info, client


def test_distribute_request_schema_accepts_dict_and_list_targeting():
    from ad_seller.interfaces.api.schemas import SSPDealDistributeRequest

    assert SSPDealDistributeRequest(deal_id="d", targeting={"geo": ["US"]}).targeting == {
        "geo": ["US"]
    }
    listed = [{"targetingType": "standard", "keyName": "domain", "sets": []}]
    assert SSPDealDistributeRequest(deal_id="d", targeting=listed).targeting == listed
