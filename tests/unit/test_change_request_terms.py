"""Change requests are classified against the stored deal and applied to it."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

for _mod_name in ["ad_seller.flows.execution_activation_flow"]:
    if _mod_name not in sys.modules:
        _stub = ModuleType(_mod_name)
        setattr(_stub, "ExecutionActivationFlow", type("ExecutionActivationFlow", (), {}))
        sys.modules[_mod_name] = _stub

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from ad_seller.interfaces.api import deps as api_deps  # noqa: E402
from ad_seller.interfaces.api.main import _get_optional_api_key_record, app  # noqa: E402
from ad_seller.models.api_key import ApiKeyRole  # noqa: E402
from ad_seller.models.change_request import (  # noqa: E402
    ChangeSeverity,
    ChangeType,
    FieldDiff,
    classify_severity,
)
from ad_seller.services.change_request_terms import current_value  # noqa: E402

OPERATOR = SimpleNamespace(role=ApiKeyRole.OPERATOR)

TEMPLATE_DEAL = {
    "deal_id": "DEAL-TPL",
    "deal_type": "PD",
    "status": "confirmed",
    "actual_price_cpm": 20.0,
    "impressions": 1_000_000,
    "flight_start": "2027-03-01",
    "flight_end": "2027-03-31",
    "openrtb_params": {"id": "DEAL-TPL", "bidfloor": 20.0, "at": 3},
}
QUOTE_DEAL = {
    "deal_id": "DEAL-QTE",
    "deal_type": "PG",
    "status": "proposed",
    "pricing": {"final_cpm": 12.5, "currency": "USD"},
    "terms": {"impressions": 2_000_000, "flight_start": "2027-03-01", "flight_end": "2027-03-31"},
    "openrtb_params": {
        "id": "DEAL-QTE",
        "bidfloor": 12.5,
        "at": 3,
        "ext": {"guaranteed": True, "impressions": 2_000_000},
    },
}


# Exercises the anonymous PUBLIC-tier path, which is opt-in.
pytestmark = pytest.mark.usefixtures("anonymous_buyer_writes")


@pytest.fixture
def mock_storage():
    store: dict = {}
    storage = AsyncMock()
    storage.get = AsyncMock(side_effect=lambda k: store.get(k))
    storage.set = AsyncMock(side_effect=lambda k, v, ttl=None: store.__setitem__(k, v))
    for name, prefix in [
        ("deal", "deal"),
        ("order", "order"),
        ("change_request", "change_request"),
    ]:
        setattr(
            storage, f"get_{name}", AsyncMock(side_effect=lambda i, p=prefix: store.get(f"{p}:{i}"))
        )
        setattr(
            storage,
            f"set_{name}",
            AsyncMock(side_effect=lambda i, d, p=prefix: store.__setitem__(f"{p}:{i}", d)),
        )
    storage._store = store
    return storage


@pytest.fixture
def client(mock_storage):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: OPERATOR
    app.dependency_overrides[api_deps._require_operator_api_key_record] = lambda: OPERATOR
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    with patch("ad_seller.storage.factory.get_storage", return_value=mock_storage):
        yield c
    app.dependency_overrides.clear()


def _seed(mock_storage, deal):
    import copy

    deal = copy.deepcopy(deal)
    mock_storage._store[f"deal:{deal['deal_id']}"] = deal
    mock_storage._store[f"order:ORD-{deal['deal_id']}"] = {
        "order_id": f"ORD-{deal['deal_id']}",
        "status": "booked",
        "deal_id": deal["deal_id"],
        "metadata": {},
        "audit_log": {"transitions": []},
    }
    return f"ORD-{deal['deal_id']}"


_key = iter(range(10_000))


async def _create(client, order_id, change_type, diffs=None, **extra):
    return await client.post(
        "/api/v1/change-requests",
        json={
            "idempotency_key": f"idem-{next(_key)}",
            "order_id": order_id,
            "change_type": change_type,
            "diffs": diffs or [],
            **extra,
        },
    )


async def _approve_and_apply(client, cr_id):
    review = await client.post(
        f"/api/v1/change-requests/{cr_id}/review", json={"decision": "approve"}
    )
    assert review.status_code == 200, review.text
    return await client.post(f"/api/v1/change-requests/{cr_id}/apply")


def _crs(mock_storage):
    return [k for k in mock_storage._store if k.startswith("change_request:")]


# =============================================================================
# Severity
# =============================================================================


class TestSeverity:
    def test_every_date_must_move_three_days_or_less_for_minor(self):
        small = [FieldDiff(field="flight_start", old_value="2027-03-01", new_value="2027-03-03")]
        mixed = small + [
            FieldDiff(field="flight_end", old_value="2027-03-31", new_value="2027-05-31")
        ]
        assert classify_severity(ChangeType.FLIGHT_DATES, small) == ChangeSeverity.MINOR
        assert classify_severity(ChangeType.FLIGHT_DATES, mixed) == ChangeSeverity.MATERIAL

    def test_unparseable_date_is_not_minor(self):
        diffs = [FieldDiff(field="flight_start", old_value=None, new_value="2027-03-02")]
        assert classify_severity(ChangeType.FLIGHT_DATES, diffs) == ChangeSeverity.MATERIAL

    async def test_small_shift_is_auto_approved(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client, order, "flight_dates", [{"field": "flight_start", "new_value": "2027-03-03"}]
        )
        assert resp.status_code == 200, resp.text
        assert (resp.json()["severity"], resp.json()["status"]) == ("minor", "approved")

    async def test_mixed_shift_needs_approval(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client,
            order,
            "flight_dates",
            [
                {"field": "flight_start", "new_value": "2027-03-03"},
                {"field": "flight_end", "new_value": "2027-05-31"},
            ],
        )
        assert (resp.json()["severity"], resp.json()["status"]) == ("material", "pending_approval")

    async def test_claimed_old_value_cannot_make_a_large_shift_minor(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client,
            order,
            "flight_dates",
            [{"field": "flight_end", "old_value": "2027-05-29", "new_value": "2027-05-31"}],
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"
        assert _crs(mock_storage) == []

    @pytest.mark.parametrize(
        ("change_type", "diffs", "severity"),
        [
            ("impressions", [{"field": "impressions", "new_value": 3_000_000}], "material"),
            ("pricing", [{"field": "final_cpm", "new_value": 21.0}], "critical"),
            ("creative", [{"field": "creative_id", "new_value": "cr-9"}], "minor"),
        ],
    )
    async def test_severity_by_type(self, client, mock_storage, change_type, diffs, severity):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(client, order, change_type, diffs)
        assert resp.status_code == 200, resp.text
        assert resp.json()["severity"] == severity

    async def test_old_value_is_recorded_from_the_deal(self, client, mock_storage):
        order = _seed(mock_storage, QUOTE_DEAL)
        resp = await _create(
            client, order, "impressions", [{"field": "impressions", "new_value": 2_500_000}]
        )
        assert resp.json()["diffs"] == [
            {"field": "impressions", "old_value": 2_000_000, "new_value": 2_500_000}
        ]


# =============================================================================
# Rejected requests
# =============================================================================


class TestRejected:
    @pytest.mark.parametrize("change_type", ["creative", "targeting", "other", "cancellation"])
    @pytest.mark.parametrize(
        "diff",
        [
            {"field": "impressions", "new_value": 3_000_000},
            {"field": "final_cpm", "new_value": 1.0},
            {"field": "flight_end", "new_value": "2027-06-30"},
        ],
    )
    async def test_commercial_field_under_another_type(
        self, client, mock_storage, change_type, diff
    ):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(client, order, change_type, [diff])
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "field_not_allowed"
        assert _crs(mock_storage) == []

    @pytest.mark.parametrize(
        ("change_type", "field"),
        [("impressions", "flight_end"), ("pricing", "impressions"), ("flight_dates", "foo")],
    )
    async def test_field_outside_its_type(self, client, mock_storage, change_type, field):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(client, order, change_type, [{"field": field, "new_value": "x"}])
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "field_not_allowed"

    @pytest.mark.parametrize(
        ("change_type", "diff"),
        [
            ("impressions", {"field": "impressions", "new_value": 0}),
            ("impressions", {"field": "impressions", "new_value": -5}),
            ("impressions", {"field": "impressions", "new_value": "abc"}),
            ("impressions", {"field": "impressions", "new_value": 2.5}),
            ("impressions", {"field": "impressions", "new_value": True}),
            ("pricing", {"field": "final_cpm", "new_value": 0}),
            ("pricing", {"field": "final_cpm", "new_value": -1}),
            ("pricing", {"field": "final_cpm", "new_value": "10"}),
            ("flight_dates", {"field": "flight_end", "new_value": "31/03/2027"}),
            ("flight_dates", {"field": "flight_end", "new_value": None}),
        ],
    )
    async def test_invalid_value(self, client, mock_storage, change_type, diff):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(client, order, change_type, [diff])
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_value"
        assert _crs(mock_storage) == []

    async def test_end_before_start(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client, order, "flight_dates", [{"field": "flight_end", "new_value": "2027-02-01"}]
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_flight_window"

    async def test_stale_old_value(self, client, mock_storage):
        order = _seed(mock_storage, QUOTE_DEAL)
        resp = await _create(
            client,
            order,
            "impressions",
            [{"field": "impressions", "old_value": 1_000_000, "new_value": 1_100_000}],
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"

    @pytest.mark.parametrize(
        "proposed",
        [{"impressions": 9_000_000}, {"final_cpm": 1.0}],
    )
    async def test_proposed_values_must_match_diffs(self, client, mock_storage, proposed):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client,
            order,
            "impressions",
            [{"field": "impressions", "new_value": 3_000_000}],
            proposed_values=proposed,
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] in ("inconsistent_change", "field_not_allowed")

    async def test_matching_proposed_values_are_accepted(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        resp = await _create(
            client,
            order,
            "impressions",
            [{"field": "impressions", "new_value": 3_000_000}],
            proposed_values={"impressions": 3_000_000, "note": "free text"},
        )
        assert resp.status_code == 200, resp.text


# =============================================================================
# Applying writes the deal
# =============================================================================


class TestApply:
    async def test_template_deal_terms_are_updated(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        for change_type, diffs in [
            ("impressions", [{"field": "impressions", "new_value": 3_000_000}]),
            ("pricing", [{"field": "final_cpm", "new_value": 22.5}]),
            (
                "flight_dates",
                [
                    {"field": "flight_start", "new_value": "2027-04-01"},
                    {"field": "flight_end", "new_value": "2027-04-30"},
                ],
            ),
        ]:
            cr = (await _create(client, order, change_type, diffs)).json()
            applied = await _approve_and_apply(client, cr["change_request_id"])
            assert applied.status_code == 200, applied.text
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert deal["impressions"] == 3_000_000
        assert deal["actual_price_cpm"] == 22.5
        assert deal["openrtb_params"]["bidfloor"] == 22.5
        assert (deal["flight_start"], deal["flight_end"]) == ("2027-04-01", "2027-04-30")
        assert len(deal["change_history"]) == 3

        fetched = await client.get("/api/v1/deals/DEAL-TPL")
        terms = fetched.json()["deal"]["terms"]
        assert (terms["impressions"], terms["flight_start"]) == (3_000_000, "2027-04-01")
        assert fetched.json()["deal"]["pricing"]["final_cpm"]["amount_micros"] == 22_500_000

    async def test_quote_deal_terms_are_updated_in_its_shape(self, client, mock_storage):
        order = _seed(mock_storage, QUOTE_DEAL)
        cr = (
            await _create(
                client, order, "impressions", [{"field": "impressions", "new_value": 2_400_000}]
            )
        ).json()
        assert (await _approve_and_apply(client, cr["change_request_id"])).status_code == 200
        cr = (
            await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 13.0}])
        ).json()
        assert (await _approve_and_apply(client, cr["change_request_id"])).status_code == 200
        deal = mock_storage._store["deal:DEAL-QTE"]
        assert deal["terms"]["impressions"] == 2_400_000
        assert deal["openrtb_params"]["ext"]["impressions"] == 2_400_000
        assert deal["pricing"]["final_cpm"] == 13.0
        assert deal["openrtb_params"]["bidfloor"] == 13.0
        assert "impressions" not in deal and "actual_price_cpm" not in deal

    async def test_cancellation_request_cancels_the_deal(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        cr = (await _create(client, order, "cancellation", reason="advertiser pulled out")).json()
        assert cr["severity"] == "critical"
        applied = await _approve_and_apply(client, cr["change_request_id"])
        assert applied.status_code == 200
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert (deal["status"], deal["cancel_reason"]) == ("cancelled", "advertiser pulled out")

    async def test_apply_is_refused_when_the_deal_changed(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        cr = (
            await _create(
                client, order, "impressions", [{"field": "impressions", "new_value": 3_000_000}]
            )
        ).json()
        await client.post(
            f"/api/v1/change-requests/{cr['change_request_id']}/review",
            json={"decision": "approve"},
        )
        mock_storage._store["deal:DEAL-TPL"]["impressions"] = 700_000

        resp = await client.post(f"/api/v1/change-requests/{cr['change_request_id']}/apply")
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"
        assert mock_storage._store["deal:DEAL-TPL"]["impressions"] == 700_000
        assert (
            mock_storage._store[f"change_request:{cr['change_request_id']}"]["status"] == "approved"
        )

    async def test_non_commercial_change_leaves_deal_terms_alone(self, client, mock_storage):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        before = dict(mock_storage._store["deal:DEAL-TPL"])
        cr = (
            await _create(
                client, order, "creative", [{"field": "creative_id", "new_value": "cr-2"}]
            )
        ).json()
        resp = await client.post(f"/api/v1/change-requests/{cr['change_request_id']}/apply")
        assert resp.status_code == 200
        assert mock_storage._store["deal:DEAL-TPL"] == before
        order_meta = mock_storage._store[f"order:{order}"]["metadata"]
        assert order_meta["_changed_creative_id"] == "cr-2"


# =============================================================================
# Closed deals
# =============================================================================

CLOSED = ["cancelled", "deprecated", "expired", "completed", "failed"]


class TestClosedDeals:
    @pytest.mark.parametrize("status", CLOSED)
    @pytest.mark.parametrize(
        ("change_type", "diffs"),
        [
            ("pricing", [{"field": "final_cpm", "new_value": 40.0}]),
            ("impressions", [{"field": "impressions", "new_value": 3_000_000}]),
            ("creative", [{"field": "creative_id", "new_value": "c-2"}]),
            ("cancellation", []),
        ],
    )
    async def test_create_on_closed_deal_is_409(
        self, client, mock_storage, status, change_type, diffs
    ):
        order = _seed(mock_storage, {**TEMPLATE_DEAL, "status": status})

        resp = await _create(client, order, change_type, diffs)

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["error"] == "deal_closed"
        assert _crs(mock_storage) == []

    @pytest.mark.parametrize("status", CLOSED)
    async def test_apply_after_deal_closed_is_409(self, client, mock_storage, status):
        order = _seed(mock_storage, TEMPLATE_DEAL)
        cr = (
            await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 40.0}])
        ).json()
        review = await client.post(
            f"/api/v1/change-requests/{cr['change_request_id']}/review",
            json={"decision": "approve"},
        )
        assert review.status_code == 200
        mock_storage._store["deal:DEAL-TPL"]["status"] = status
        before = dict(mock_storage._store["deal:DEAL-TPL"])

        resp = await client.post(f"/api/v1/change-requests/{cr['change_request_id']}/apply")

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["error"] == "deal_closed"
        assert mock_storage._store["deal:DEAL-TPL"] == before
        stored = mock_storage._store[f"change_request:{cr['change_request_id']}"]
        assert stored["status"] == "approved"

    @pytest.mark.parametrize("status", ["confirmed", "proposed", "active", "booked"])
    async def test_open_deal_can_still_be_changed(self, client, mock_storage, status):
        order = _seed(mock_storage, {**TEMPLATE_DEAL, "status": status})
        cr = (
            await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 22.0}])
        ).json()

        applied = await _approve_and_apply(client, cr["change_request_id"])

        assert applied.status_code == 200, applied.text
        assert mock_storage._store["deal:DEAL-TPL"]["actual_price_cpm"] == 22.0


def _expires(days):
    from datetime import datetime, timedelta

    return (datetime.utcnow() + timedelta(days=days)).isoformat() + "Z"


class TestExpiredDeals:
    """A proposed deal past expires_at is closed whether or not anything has read it since."""

    PRICING = [{"field": "final_cpm", "new_value": 39.0}]

    async def test_create_on_expired_unread_deal_is_409(self, client, mock_storage):
        order = _seed(mock_storage, {**QUOTE_DEAL, "expires_at": _expires(-1)})

        resp = await _create(client, order, "pricing", self.PRICING)

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["error"] == "deal_closed"
        assert _crs(mock_storage) == []
        assert mock_storage._store["deal:DEAL-QTE"]["status"] == "expired"
        assert mock_storage._store["deal:DEAL-QTE"]["pricing"]["final_cpm"] == 12.5

    async def test_apply_after_deal_expired_is_409(self, client, mock_storage):
        order = _seed(mock_storage, {**QUOTE_DEAL, "expires_at": _expires(5)})
        cr = (await _create(client, order, "pricing", self.PRICING)).json()
        review = await client.post(
            f"/api/v1/change-requests/{cr['change_request_id']}/review",
            json={"decision": "approve"},
        )
        assert review.status_code == 200
        mock_storage._store["deal:DEAL-QTE"]["expires_at"] = _expires(-1)

        resp = await client.post(f"/api/v1/change-requests/{cr['change_request_id']}/apply")

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["error"] == "deal_closed"
        deal = mock_storage._store["deal:DEAL-QTE"]
        assert (deal["status"], deal["pricing"]["final_cpm"]) == ("expired", 12.5)
        stored = mock_storage._store[f"change_request:{cr['change_request_id']}"]
        assert stored["status"] == "approved"

    @pytest.mark.parametrize(
        "deal",
        [
            {**QUOTE_DEAL, "expires_at": _expires(5)},
            {k: v for k, v in QUOTE_DEAL.items() if k != "expires_at"},
            {**QUOTE_DEAL, "status": "confirmed", "expires_at": _expires(-1)},
        ],
        ids=["proposed-before-expiry", "proposed-no-expiry", "confirmed-past-expires_at"],
    )
    async def test_deals_that_have_not_expired_can_be_changed(self, client, mock_storage, deal):
        order = _seed(mock_storage, deal)
        cr = (await _create(client, order, "pricing", self.PRICING)).json()

        applied = await _approve_and_apply(client, cr["change_request_id"])

        assert applied.status_code == 200, applied.text
        assert mock_storage._store["deal:DEAL-QTE"]["pricing"]["final_cpm"] == 39.0

    async def test_order_whose_deal_is_gone_is_404(self, client, mock_storage):
        order = _seed(mock_storage, QUOTE_DEAL)
        del mock_storage._store["deal:DEAL-QTE"]

        resp = await _create(client, order, "pricing", self.PRICING)

        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "deal_not_found"


CURATED_DEAL = {
    "deal_id": "CUR-1",
    "deal_type": "PMP",
    "status": "confirmed",
    "product_id": "p",
    "base_cpm": 15.0,
    "curator_fee_cpm": 1.5,
    "total_cpm": 16.5,
    "currency": "USD",
    "impressions": 100_000,
    "flight_start": "2027-03-01",
    "flight_end": "2027-03-31",
}


class TestCuratedDealPrice:
    """A curated deal keeps its price as a top-level total_cpm."""

    def _cr(self, mock_storage):
        (key,) = _crs(mock_storage)
        return mock_storage._store[key]

    async def test_correct_old_value_is_accepted_and_applied(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)

        cr = await _create(
            client, order, "pricing", [{"field": "final_cpm", "old_value": 16.5, "new_value": 18.0}]
        )
        assert cr.status_code == 200, cr.text
        applied = await _approve_and_apply(client, cr.json()["change_request_id"])

        assert applied.status_code == 200, applied.text
        deal = mock_storage._store["deal:CUR-1"]
        assert current_value(deal, "final_cpm") == 18.0
        assert (deal["base_cpm"], deal["curator_fee_cpm"], deal["total_cpm"]) == (15.0, 1.5, 16.5)

    async def test_wrong_old_value_is_stale(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)

        resp = await _create(
            client, order, "pricing", [{"field": "final_cpm", "old_value": 20.0, "new_value": 18.0}]
        )

        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"
        assert "16.5" in resp.json()["detail"]["message"]
        assert _crs(mock_storage) == []

    async def test_missing_old_value_records_the_stored_price(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)

        resp = await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 18.0}])

        assert resp.status_code == 200, resp.text
        assert self._cr(mock_storage)["diffs"][0]["old_value"] == 16.5

    async def test_second_change_reads_the_applied_price(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)
        first = await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 18.0}])
        await _approve_and_apply(client, first.json()["change_request_id"])

        retry = await _create(
            client, order, "pricing", [{"field": "final_cpm", "old_value": 16.5, "new_value": 19.0}]
        )
        follow_up = await _create(
            client, order, "pricing", [{"field": "final_cpm", "old_value": 18.0, "new_value": 19.0}]
        )

        assert retry.status_code == 409
        assert retry.json()["detail"]["error"] == "stale_change"
        assert follow_up.status_code == 200, follow_up.text

    async def test_apply_after_price_moved_is_stale(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)
        cr = await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": 18.0}])
        mock_storage._store["deal:CUR-1"]["total_cpm"] = 17.0

        resp = await _approve_and_apply(client, cr.json()["change_request_id"])

        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"
        assert current_value(mock_storage._store["deal:CUR-1"], "final_cpm") == 17.0

    async def test_wrong_type_is_rejected(self, client, mock_storage):
        order = _seed(mock_storage, CURATED_DEAL)

        resp = await _create(client, order, "pricing", [{"field": "final_cpm", "new_value": "18"}])

        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_value"

    def test_actual_price_wins_over_total_cpm(self):
        assert current_value({**CURATED_DEAL, "actual_price_cpm": 18.0}, "final_cpm") == 18.0
        assert current_value(CURATED_DEAL, "final_cpm") == 16.5


class TestApplyRetryAfterPartialWrite:
    """A retry after the deal was written but the request wasn't marked applied finishes it."""

    PRICING = [{"field": "final_cpm", "new_value": 39.0}]

    async def _approved(self, client, mock_storage, change_type="pricing", diffs=None):
        import copy

        for name in ("deal", "order", "change_request"):
            reader = getattr(mock_storage, f"get_{name}")
            stored = reader.side_effect
            reader.side_effect = lambda i, read=stored: copy.deepcopy(read(i))
        order = _seed(mock_storage, QUOTE_DEAL)
        if change_type == "cancellation":
            created = await _create(client, order, change_type, reason="advertiser pulled out")
        else:
            created = await _create(client, order, change_type, diffs or self.PRICING)
        cr_id = created.json()["change_request_id"]
        review = await client.post(
            f"/api/v1/change-requests/{cr_id}/review", json={"decision": "approve"}
        )
        assert review.status_code == 200, review.text
        return order, cr_id

    async def _apply_crashing_on(self, client, mock_storage, writer, cr_id):
        real = getattr(mock_storage, writer).side_effect
        getattr(mock_storage, writer).side_effect = RuntimeError("storage went away")
        with pytest.raises(RuntimeError):
            await client.post(f"/api/v1/change-requests/{cr_id}/apply")
        getattr(mock_storage, writer).side_effect = real
        return await client.post(f"/api/v1/change-requests/{cr_id}/apply")

    async def test_price_change_retry_completes_once(self, client, mock_storage):
        order, cr_id = await self._approved(client, mock_storage)

        retry = await self._apply_crashing_on(client, mock_storage, "set_order", cr_id)

        assert retry.status_code == 200, retry.text
        assert retry.json()["deal_changes"] == [
            {"field": "final_cpm", "old_value": 12.5, "new_value": 39.0}
        ]
        deal = mock_storage._store["deal:DEAL-QTE"]
        assert deal["pricing"]["final_cpm"] == 39.0
        assert [e["change_request_id"] for e in deal["change_history"]] == [cr_id]
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "applied"
        assert mock_storage._store[f"order:{order}"]["metadata"]["_changed_final_cpm"] == 39.0

    async def test_cancellation_retry_completes(self, client, mock_storage):
        _, cr_id = await self._approved(client, mock_storage, "cancellation")

        retry = await self._apply_crashing_on(client, mock_storage, "set_order", cr_id)

        assert retry.status_code == 200, retry.text
        assert mock_storage._store["deal:DEAL-QTE"]["status"] == "cancelled"
        assert len(mock_storage._store["deal:DEAL-QTE"]["change_history"]) == 1
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "applied"

    async def test_retry_after_order_written_completes_once(self, client, mock_storage):
        order, cr_id = await self._approved(client, mock_storage)

        retry = await self._apply_crashing_on(client, mock_storage, "set_change_request", cr_id)

        assert retry.status_code == 200, retry.text
        assert len(mock_storage._store["deal:DEAL-QTE"]["change_history"]) == 1
        assert mock_storage._store[f"order:{order}"]["metadata"]["_changed_final_cpm"] == 39.0
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "applied"

    async def test_deal_changed_by_someone_else_is_still_stale(self, client, mock_storage):
        _, cr_id = await self._approved(client, mock_storage)
        mock_storage._store["deal:DEAL-QTE"]["pricing"]["final_cpm"] = 20.0

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "approved"

    async def test_another_requests_history_does_not_count(self, client, mock_storage):
        _, cr_id = await self._approved(client, mock_storage)
        deal = mock_storage._store["deal:DEAL-QTE"]
        deal["pricing"]["final_cpm"] = 20.0
        deal["change_history"] = [{"change_request_id": "CR-OTHER", "changes": []}]

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "stale_change"

    async def test_applied_request_cannot_be_applied_again(self, client, mock_storage):
        _, cr_id = await self._approved(client, mock_storage)
        first = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        again = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert first.status_code == 200
        assert again.status_code == 409
        assert again.json()["detail"]["error"] == "not_approved"
        assert len(mock_storage._store["deal:DEAL-QTE"]["change_history"]) == 1


# =============================================================================
# Who may file a change request, the price floor and cancellation (#201)
# =============================================================================


def _buyer(**identity):
    from ad_seller.models.buyer_identity import BuyerIdentity

    return SimpleNamespace(identity=BuyerIdentity(**identity), role=ApiKeyRole.BUYER)


OWNER = _buyer(agency_id="agency-1")
OTHER = _buyer(agency_id="agency-2")
OWNED_DEAL = {**TEMPLATE_DEAL, "buyer_id": "agency:agency-1"}
CREATIVE = [{"field": "creative_id", "new_value": "c-2"}]


def _as(record):
    app.dependency_overrides[_get_optional_api_key_record] = lambda: record


class TestWhoMayFile:
    async def test_no_key_is_401_before_anything_is_read(self, client, mock_storage):
        _as(None)

        resp = await _create(client, "ORD-MISSING", "creative", CREATIVE)

        assert resp.status_code == 401, resp.text
        assert resp.json()["detail"]["error"] == "authentication_required"
        mock_storage.get.assert_not_awaited()
        mock_storage.get_order.assert_not_awaited()

    async def test_booking_buyer_may_file(self, client, mock_storage):
        order = _seed(mock_storage, OWNED_DEAL)
        _as(OWNER)

        resp = await _create(client, order, "creative", CREATIVE)

        assert resp.status_code == 200, resp.text
        assert len(_crs(mock_storage)) == 1

    async def test_same_identity_on_another_key_is_the_owner(self, client, mock_storage):
        order = _seed(mock_storage, OWNED_DEAL)
        _as(_buyer(agency_id="agency-1"))

        assert (await _create(client, order, "creative", CREATIVE)).status_code == 200

    @pytest.mark.parametrize(
        ("deal", "caller"),
        [
            (OWNED_DEAL, OTHER),
            (OWNED_DEAL, _buyer(agency_id="agency-1", advertiser_id="adv-1")),
            (OWNED_DEAL, _buyer()),
            (TEMPLATE_DEAL, OWNER),
            ({**TEMPLATE_DEAL, "curator": {"curator_id": "agent-range"}}, OWNER),
        ],
        ids=["other-buyer", "wider-identity", "no-identity", "ownerless", "curated"],
    )
    async def test_anyone_else_is_403(self, client, mock_storage, deal, caller):
        order = _seed(mock_storage, deal)
        _as(caller)

        resp = await _create(client, order, "cancellation", reason="x")

        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["error"] == "buyer_mismatch"
        assert _crs(mock_storage) == []
        assert not [k for k in mock_storage._store if k.startswith("idempotency:")]

    async def test_operator_may_file_on_any_deal(self, client, mock_storage):
        for deal in (OWNED_DEAL, {**TEMPLATE_DEAL, "deal_id": "DEAL-NOBODY"}):
            order = _seed(mock_storage, deal)
            assert (await _create(client, order, "creative", CREATIVE)).status_code == 200

    async def test_replayed_key_does_not_reach_another_callers_request(self, client, mock_storage):
        order = _seed(mock_storage, OWNED_DEAL)
        body = {
            "idempotency_key": "shared-key",
            "order_id": order,
            "change_type": "creative",
            "diffs": CREATIVE,
        }
        _as(OWNER)
        first = await client.post("/api/v1/change-requests", json=body)
        _as(OTHER)
        stranger = await client.post("/api/v1/change-requests", json=body)
        _as(OPERATOR)
        operator = await client.post("/api/v1/change-requests", json=body)
        _as(OWNER)
        replay = await client.post("/api/v1/change-requests", json=body)

        assert first.status_code == 200 and stranger.status_code == 403
        assert operator.status_code == 200
        assert operator.json()["change_request_id"] != first.json()["change_request_id"]
        assert replay.json()["change_request_id"] == first.json()["change_request_id"]
        assert len(_crs(mock_storage)) == 2

    def test_closed_statuses_are_the_lifecycle_set(self):
        from ad_seller.services import change_request_terms, deal_lifecycle_service

        assert change_request_terms.CLOSED_STATUSES is deal_lifecycle_service.CLOSED_STATUSES


def _catalog(**floors):
    catalog = {"products": {pid: SimpleNamespace(floor_cpm=f) for pid, f in floors.items()}}
    return patch(
        "ad_seller.services.catalog_service.get_static_product_catalog",
        AsyncMock(return_value=catalog),
    )


def _price(value):
    return [{"field": "final_cpm", "new_value": value}]


class TestPriceFloor:
    PRODUCT_DEAL = {**TEMPLATE_DEAL, "product_id": "p-floor"}

    @pytest.mark.parametrize(("price", "status"), [(14.99, 422), (15.0, 200), (15.01, 200)])
    async def test_product_floor_on_create(self, client, mock_storage, price, status):
        order = _seed(mock_storage, self.PRODUCT_DEAL)

        with _catalog(**{"p-floor": 15.0}):
            resp = await _create(client, order, "pricing", _price(price))

        assert resp.status_code == status, resp.text
        if status == 422:
            assert resp.json()["detail"]["error"] == "below_floor_price"
            assert resp.json()["detail"]["floor_cpm"] == 15.0
            assert _crs(mock_storage) == []

    async def test_quote_deal_reads_its_product(self, client, mock_storage):
        deal = {**QUOTE_DEAL, "product": {"product_id": "p-floor"}}
        order = _seed(mock_storage, deal)

        with _catalog(**{"p-floor": 15.0}):
            resp = await _create(client, order, "pricing", _price(12.0))

        assert resp.status_code == 422, resp.text

    @pytest.mark.parametrize(
        ("deal", "price", "status"),
        [
            (TEMPLATE_DEAL, 0.5, 422),
            (TEMPLATE_DEAL, 1.0, 200),
            ({**TEMPLATE_DEAL, "product_id": "gone"}, 0.99, 422),
            ({**TEMPLATE_DEAL, "product_id": "gone"}, 2.0, 200),
            ({**TEMPLATE_DEAL, "product_id": "unpriced"}, 2.0, 200),
        ],
        ids=["no-product-below", "no-product-at", "missing-below", "missing-above", "no-floor"],
    )
    async def test_global_floor_without_a_product_floor(
        self, client, mock_storage, deal, price, status
    ):
        order = _seed(mock_storage, deal)

        with _catalog(unpriced=None):
            resp = await _create(client, order, "pricing", _price(price))

        assert resp.status_code == status, resp.text

    async def test_operator_is_held_to_the_floor_too(self, client, mock_storage):
        order = _seed(mock_storage, self.PRODUCT_DEAL)

        with _catalog(**{"p-floor": 15.0}):
            resp = await _create(client, order, "pricing", _price(5.0))

        assert resp.status_code == 422

    async def test_floor_raised_after_approval_blocks_apply(self, client, mock_storage):
        order = _seed(mock_storage, self.PRODUCT_DEAL)
        with _catalog(**{"p-floor": 15.0}):
            cr = (await _create(client, order, "pricing", _price(16.0))).json()
        before = dict(mock_storage._store["deal:DEAL-TPL"])

        with _catalog(**{"p-floor": 18.0}):
            resp = await _approve_and_apply(client, cr["change_request_id"])

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["error"] == "below_floor_price"
        assert mock_storage._store["deal:DEAL-TPL"] == before
        assert mock_storage._store[f"change_request:{cr['change_request_id']}"]["status"] == (
            "approved"
        )
        assert mock_storage._store[f"order:{order}"]["metadata"] == {}

    async def test_other_change_types_skip_the_catalog(self, client, mock_storage):
        order = _seed(mock_storage, self.PRODUCT_DEAL)

        with _catalog() as catalog:
            resp = await _create(
                client, order, "impressions", [{"field": "impressions", "new_value": 10}]
            )

        assert resp.status_code == 200
        catalog.assert_not_awaited()


def _day(n):
    from datetime import datetime, timedelta

    return (datetime.utcnow().date() + timedelta(days=n)).isoformat()


@pytest.fixture
def events():
    captured = AsyncMock()
    with patch("ad_seller.events.helpers.emit_event", captured):
        yield captured


class TestCancellationThroughLifecycle:
    LIVE_DEAL = {**TEMPLATE_DEAL, "flight_start": _day(-5), "flight_end": _day(25)}

    async def _approved(self, client, mock_storage, deal=None, **extra):
        import copy

        for name in ("deal", "order", "change_request"):
            reader = getattr(mock_storage, f"get_{name}")
            reader.side_effect = lambda i, read=reader.side_effect: copy.deepcopy(read(i))
        order = _seed(mock_storage, deal or self.LIVE_DEAL)
        extra.setdefault("reason", "advertiser pulled out")
        created = await _create(client, order, "cancellation", **extra)
        assert created.status_code == 200, created.text
        cr_id = created.json()["change_request_id"]
        review = await client.post(
            f"/api/v1/change-requests/{cr_id}/review", json={"decision": "approve"}
        )
        assert review.status_code == 200, review.text
        return order, cr_id

    async def test_cancels_like_the_cancel_endpoint(self, client, mock_storage, events):
        order, cr_id = await self._approved(client, mock_storage)

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 200, resp.text
        assert resp.json()["deal_changes"] == [
            {"field": "status", "old_value": "confirmed", "new_value": "cancelled"}
        ]
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert deal["status"] == "cancelled"
        assert deal["cancel_reason"] == "advertiser pulled out"
        [record] = deal["cancellations"]
        assert (record["cancel_pct"], record["requested_by"]) == (1.0, "operator")
        assert record["effective_date"] == _day(0)
        assert [e["change_request_id"] for e in deal["change_history"]] == [cr_id]
        events.assert_awaited_once()
        assert events.await_args.kwargs["event_type"].value == "deal.cancelled"
        assert events.await_args.kwargs["payload"]["requested_by"] == "operator"
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "applied"

    async def test_notice_window_is_enforced(self, client, mock_storage, events):
        deal = {**self.LIVE_DEAL, "cancellation_window_days": 14}
        order, cr_id = await self._approved(client, mock_storage, deal)
        before = dict(mock_storage._store["deal:DEAL-TPL"])

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["error"] == "cancellation_window"
        assert mock_storage._store["deal:DEAL-TPL"] == before
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "approved"
        assert mock_storage._store[f"order:{order}"]["metadata"] == {}
        events.assert_not_awaited()

    async def test_effective_date_after_the_notice_shortens_the_flight(
        self, client, mock_storage, events
    ):
        deal = {**self.LIVE_DEAL, "cancellation_window_days": 14}
        _, cr_id = await self._approved(
            client, mock_storage, deal, proposed_values={"effective_date": _day(20)}
        )

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 200, resp.text
        assert resp.json()["deal_changes"] == [
            {"field": "flight_end", "old_value": _day(25), "new_value": _day(19)}
        ]
        stored = mock_storage._store["deal:DEAL-TPL"]
        assert (stored["status"], stored["flight_end"]) == ("confirmed", _day(19))

    @pytest.mark.parametrize("value", ["", "next week", "2027-02-30", 20270101, True, [], {}])
    async def test_bad_effective_date_is_refused_on_create(self, client, mock_storage, value):
        order = _seed(mock_storage, self.LIVE_DEAL)

        resp = await _create(
            client, order, "cancellation", reason="x", proposed_values={"effective_date": value}
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["error"] == "invalid_value"
        assert _crs(mock_storage) == []

    async def test_effective_date_in_the_past_is_refused_on_apply(
        self, client, mock_storage, events
    ):
        _, cr_id = await self._approved(
            client, mock_storage, proposed_values={"effective_date": _day(-3)}
        )

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "effective_date_in_past"
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "approved"

    async def test_deal_already_cancelled_is_not_cancelled_twice(
        self, client, mock_storage, events
    ):
        _, cr_id = await self._approved(client, mock_storage)
        deal = mock_storage._store["deal:DEAL-TPL"]
        deal.update(status="cancelled", cancellations=[{"cancel_pct": 1.0, "reason": "buyer"}])

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 200, resp.text
        assert resp.json()["deal_changes"] == []
        assert len(mock_storage._store["deal:DEAL-TPL"]["cancellations"]) == 1
        events.assert_not_awaited()

    async def test_retry_after_history_write_failed_cancels_once(
        self, client, mock_storage, events
    ):
        _, cr_id = await self._approved(client, mock_storage)
        real = mock_storage.set_deal.side_effect
        calls = []

        def second_write_fails(i, d):
            calls.append(i)
            if len(calls) == 2:
                raise RuntimeError("storage went away")
            real(i, d)

        mock_storage.set_deal.side_effect = second_write_fails
        with pytest.raises(RuntimeError):
            await client.post(f"/api/v1/change-requests/{cr_id}/apply")
        mock_storage.set_deal.side_effect = real

        retry = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert retry.status_code == 200, retry.text
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert deal["status"] == "cancelled"
        assert len(deal["cancellations"]) == 1
        assert [e["change_request_id"] for e in deal["change_history"]] == [cr_id]
        events.assert_awaited_once()
        assert mock_storage._store[f"change_request:{cr_id}"]["status"] == "applied"

    async def test_retry_of_a_dated_cancellation_shortens_the_flight_once(
        self, client, mock_storage, events
    ):
        _, cr_id = await self._approved(
            client, mock_storage, proposed_values={"effective_date": _day(10)}
        )
        real = mock_storage.set_deal.side_effect
        calls = []

        def second_write_fails(i, d):
            calls.append(i)
            if len(calls) == 2:
                raise RuntimeError("storage went away")
            real(i, d)

        mock_storage.set_deal.side_effect = second_write_fails
        with pytest.raises(RuntimeError):
            await client.post(f"/api/v1/change-requests/{cr_id}/apply")
        mock_storage.set_deal.side_effect = real

        retry = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert retry.status_code == 200, retry.text
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert (deal["status"], deal["flight_end"]) == ("confirmed", _day(9))
        assert len(deal["cancellations"]) == 1
        events.assert_awaited_once()

    async def test_order_written_during_cancellation_is_kept(self, client, mock_storage, events):
        order, cr_id = await self._approved(client, mock_storage)

        async def close_order(**kwargs):
            stored = mock_storage._store[f"order:{order}"]
            mock_storage._store[f"order:{order}"] = {**stored, "status": "cancelled"}

        events.side_effect = close_order

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 200, resp.text
        stored = mock_storage._store[f"order:{order}"]
        assert stored["status"] == "cancelled"

    @pytest.mark.parametrize(
        ("reason", "recorded"),
        [("", "Change request {cr}"), ("   ", "Change request {cr}"), ("x" * 1500, "x" * 1000)],
        ids=["empty", "blank", "too-long"],
    )
    async def test_reason_fits_the_cancellation_record(
        self, client, mock_storage, events, reason, recorded
    ):
        _, cr_id = await self._approved(client, mock_storage, reason=reason)

        resp = await client.post(f"/api/v1/change-requests/{cr_id}/apply")

        assert resp.status_code == 200, resp.text
        deal = mock_storage._store["deal:DEAL-TPL"]
        assert deal["cancel_reason"] == recorded.format(cr=cr_id)
