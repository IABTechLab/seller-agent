"""Order-scoped Google Ad Manager REST reporting, without network access."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from ad_seller.clients.gam_rest_client import GAMRestClient

REPORT = "networks/123/reports/7"
OPERATION = "networks/123/operations/reports/runs/8"
RESULT = f"{REPORT}/results/9"
DONE = {"name": OPERATION, "done": True, "response": {"reportResult": RESULT}}
WINDOW = {"start_date": date(2026, 1, 30), "end_date": date(2026, 2, 1)}


@pytest.fixture
def client():
    client = GAMRestClient(network_code="123", credentials_path="unused")
    client._service = MagicMock()
    reports = client._service.networks().reports()
    reports.create.return_value.execute.return_value = {"name": REPORT}
    reports.run.return_value.execute.return_value = DONE
    # The GAM extra is optional in CI. Stand in for its per-request transport.
    auth = MagicMock()
    auth.AuthorizedHttp.side_effect = MagicMock
    with patch.dict("sys.modules", {"google_auth_httplib2": auth}):
        yield client


def row(order, impressions):
    return {
        "dimensionValues": [
            {"intValue": order},
            {"stringValue": "Acme, outdoor"},
            {"intValue": "42"},
            {"stringValue": "Spring"},
        ],
        "metricValueGroups": [
            {
                "primaryValues": [
                    {"intValue": impressions},
                    {"intValue": "7"},
                    {"intValue": "1234500"},
                ]
            }
        ],
    }


async def test_report_is_filtered_polled_and_read_to_the_last_page(client):
    reports = client._service.networks().reports()
    reports.run.return_value.execute.return_value = {"name": OPERATION}
    runs = client._service.networks().operations().reports().runs()
    runs.get.return_value.execute.side_effect = [{"name": OPERATION, "done": False}, DONE]
    first, second = row("111", "150"), row("222", "90")
    second["dimensionValues"][0] = {"stringValue": "222"}
    fetch = reports.results().fetchRows
    fetch.return_value.execute.side_effect = [
        {"totalRowCount": 2, "rows": [first], "nextPageToken": "next"},
        {"rows": [second]},
    ]
    with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
        rows = await client.run_delivery_report(["111", "222"], **WINDOW)

    assert rows == [first, second]
    assert sleep.await_args_list == [call(5), call(10)]
    assert runs.get.call_args_list == [call(name=OPERATION), call(name=OPERATION)]
    reports.run.assert_called_once_with(name=REPORT, body={})
    assert fetch.call_args_list == [call(name=RESULT), call(name=RESULT, pageToken="next")]
    assert reports.create.call_args.kwargs["parent"] == "networks/123"
    definition = reports.create.call_args.kwargs["body"]["reportDefinition"]
    assert definition["reportType"] == "HISTORICAL"
    assert definition["currencyCode"] == "USD"
    assert definition["dimensions"] == ["ORDER_ID", "ORDER_NAME", "LINE_ITEM_ID", "LINE_ITEM_NAME"]
    assert definition["metrics"] == [
        "AD_SERVER_IMPRESSIONS",
        "AD_SERVER_CLICKS",
        "AD_SERVER_REVENUE_WITHOUT_CPD",
    ]
    assert definition["dateRange"]["fixed"] == {
        "startDate": {"year": 2026, "month": 1, "day": 30},
        "endDate": {"year": 2026, "month": 2, "day": 1},
    }
    assert definition["filters"] == [
        {
            "fieldFilter": {
                "field": {"dimension": "ORDER_ID"},
                "operation": "IN",
                "values": [{"intValue": "111"}, {"intValue": "222"}],
            }
        }
    ]


async def test_completed_empty_report_needs_no_poll(client):
    networks = client._service.networks()
    networks.reports().results().fetchRows.return_value.execute.return_value = {}
    assert await client.run_delivery_report(["111"], **WINDOW) == []
    networks.operations.assert_not_called()


@pytest.mark.parametrize("ids", [[], [""], ["abc"], ["111", "0"], ["+11"], ["1.5"]])
async def test_bad_scope_never_creates_an_unfiltered_report(client, ids):
    with pytest.raises(ValueError):
        await client.run_delivery_report(ids, **WINDOW)
    client._service.networks().reports().create.assert_not_called()


async def test_invalid_dates_and_deadline_fail_before_creation(client):
    with pytest.raises(ValueError):
        await client.run_delivery_report(
            ["111"], start_date=date(2026, 2, 1), end_date=date(2026, 1, 1)
        )
    with pytest.raises(ValueError):
        await client.run_delivery_report(["111"], **WINDOW, timeout_seconds=0)
    client._service.networks().reports().create.assert_not_called()


@pytest.mark.parametrize(
    "operation",
    [
        {"done": True, "error": {"code": 7, "message": "Permission denied"}},
        {"done": True, "response": {}},
        {"done": False},
        {"done": True, "response": {"reportResult": "networks/456/reports/7/results/9"}},
    ],
)
async def test_failed_or_wrong_result_never_reads_rows(client, operation):
    reports = client._service.networks().reports()
    reports.run.return_value.execute.return_value = operation
    with pytest.raises(RuntimeError):
        await client.run_delivery_report(["111"], **WINDOW)
    reports.results.assert_not_called()


async def test_pending_operation_times_out(client):
    reports = client._service.networks().reports()
    reports.run.return_value.execute.return_value = {"name": OPERATION}
    with pytest.raises(TimeoutError):
        await client.run_delivery_report(["111"], **WINDOW, timeout_seconds=0.1)
    reports.results.assert_not_called()


@pytest.mark.parametrize(
    "pages",
    [
        [{"rows": [row("333", "20")]}],
        [{"totalRowCount": 2, "rows": [row("111", "20")]}],
        [{"nextPageToken": "loop"}, {"nextPageToken": "loop"}],
        [{"rows": [row("111", "20")], "nextPageToken": "next"}, RuntimeError("page failed")],
    ],
)
async def test_incomplete_or_unrelated_rows_are_never_returned(client, pages):
    client._service.networks().reports().results().fetchRows.return_value.execute.side_effect = (
        pages
    )
    with pytest.raises(RuntimeError):
        await client.run_delivery_report(["111"], **WINDOW)


async def test_existing_run_report_keeps_its_create_only_contract(client):
    query = {"reportDefinition": {"reportType": "HISTORICAL"}}
    assert await client.run_report(query) == {"name": REPORT}
    client._service.networks().reports().run.assert_not_called()


async def test_concurrent_requests_use_separate_transports_and_close_them_on_failure(client):
    execute = client._service.networks().reports().create.return_value.execute
    execute.side_effect = [{"name": REPORT}, RuntimeError("creation failed")]
    results = await asyncio.gather(
        client.run_report({}), client.run_report({}), return_exceptions=True
    )
    assert sum(isinstance(result, RuntimeError) for result in results) == 1
    first, second = [item.kwargs["http"] for item in execute.call_args_list]
    assert first is not second
    first.close.assert_called_once_with()
    second.close.assert_called_once_with()


async def test_stops_on_operation_error_instead_of_polling(client):
    networks = client._service.networks()
    networks.reports().run.return_value.execute.return_value = {"done": False, "name": OPERATION}
    networks.operations().reports().runs().get.return_value.execute.return_value = {
        "done": True,
        "error": {"code": 7, "message": "Permission denied"},
    }
    with patch("asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(RuntimeError, match="Permission denied"):
            await client.run_delivery_report(["111"], **WINDOW)
    networks.reports().results.assert_not_called()
