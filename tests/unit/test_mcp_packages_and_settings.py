"""MCP setup tools take effect: packages are visible, settings apply live.

Before this, ``create_package`` stored a ``DRAFT`` package with no
placements. Buyers only see ``ACTIVE`` packages and MCP has no tool to
activate one, so a package made over MCP never showed up anywhere.
``set_approval_gates`` only wrote ``.env``, so the gate did not change until
the server restarted.
"""

import json
import types
import uuid

import pytest

from ad_seller.config import get_settings
from ad_seller.interfaces import mcp_server
from ad_seller.services import catalog_service


async def _catalog():
    return (await catalog_service.get_static_product_catalog())["products"]


def _name(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:6]}"


class TestCreatePackageVisible:
    @pytest.mark.asyncio
    async def test_package_is_active_and_listed_for_buyers(self):
        name = _name("MCP Display")
        result = json.loads(await mcp_server.create_package(name, "display", 12.0, 8.0))

        assert result["status"] == "created"
        assert result["package_status"] == "active"

        listed = json.loads(await mcp_server.list_packages())
        assert name in [p["name"] for p in listed["packages"]]

        service = await mcp_server._media_kit_service()
        public = await service.get_package_public(result["package_id"])
        assert public is not None
        assert public.name == name

    @pytest.mark.asyncio
    async def test_placements_are_the_catalog_products_of_the_inventory_type(self):
        catalog = await _catalog()
        expected = [pid for pid, p in catalog.items() if p.inventory_type == "ctv"]
        assert expected, "test catalog has no ctv products"

        result = json.loads(await mcp_server.create_package(_name("MCP CTV"), "ctv", 30.0, 20.0))
        assert result["product_ids"] == expected

        service = await mcp_server._media_kit_service()
        stored = await service._load_package(result["package_id"])
        assert [pl.product_id for pl in stored.placements] == expected
        assert stored.placements[0].ad_formats == ["video"]
        assert stored.placements[0].device_types == [3, 7]

    @pytest.mark.asyncio
    async def test_product_ids_override_inventory_type_and_report_unknown_ids(self):
        catalog = await _catalog()
        pid = next(iter(catalog))

        result = json.loads(
            await mcp_server.create_package(
                _name("MCP Picked"), "display", 12.0, 8.0, product_ids=f" {pid} , prod-nope "
            )
        )

        assert result["product_ids"] == [pid]
        assert result["unresolved_product_ids"] == ["prod-nope"]

    @pytest.mark.asyncio
    async def test_no_matching_products_is_an_error_and_stores_nothing(self):
        name = _name("MCP Nothing")
        bad_type = json.loads(await mcp_server.create_package(name, "radio", 12.0, 8.0))
        bad_ids = json.loads(
            await mcp_server.create_package(name, "display", 12.0, 8.0, product_ids="prod-nope")
        )

        assert "radio" in bad_type["error"]
        assert "display" in bad_type["error"]  # lists what is available
        assert "prod-nope" in bad_ids["error"]
        listed = json.loads(await mcp_server.list_packages())
        assert name not in [p["name"] for p in listed["packages"]]

    def test_rest_package_defaults_unchanged(self):
        from ad_seller.interfaces.api.routers import media_kit as router

        assert router._default_ad_formats("ctv") == ["video"]
        assert router._default_device_types("ctv") == [3, 7]
        assert router._default_ad_formats("unknown") == ["banner"]
        assert router._default_device_types("unknown") == [2]


_LIVE_ATTRS = (
    "approval_gate_enabled",
    "approval_required_flows",
    "approval_timeout_hours",
    "approval_required_above_value",
)


@pytest.fixture
def live_settings(tmp_path, monkeypatch):
    """The real cached settings, restored afterwards; .env written to tmp."""
    monkeypatch.chdir(tmp_path)
    settings = get_settings()
    saved = {a: getattr(settings, a) for a in _LIVE_ATTRS}
    yield settings
    for attr, value in saved.items():
        setattr(settings, attr, value)


class TestSettingsApplyWithoutRestart:
    @pytest.mark.asyncio
    async def test_approval_gates_apply_to_running_server(self, live_settings, tmp_path):
        live_settings.approval_gate_enabled = False
        live_settings.approval_required_flows = ""

        result = json.loads(
            await mcp_server.set_approval_gates(True, "proposal_decision, deal_registration", 12)
        )

        assert result["note"].startswith("Applied now")
        # Settings are per process: the note must say other workers need a restart.
        assert "worker" in result["note"] and "restart" in result["note"]
        current = get_settings()
        assert current.approval_gate_enabled is True
        assert current.approval_required_flows == "proposal_decision,deal_registration"
        assert current.approval_timeout_hours == 12

        env = (tmp_path / ".env").read_text()
        assert "APPROVAL_GATE_ENABLED=true" in env
        assert "APPROVAL_REQUIRED_FLOWS=proposal_decision,deal_registration" in env
        assert "APPROVAL_TIMEOUT_HOURS=12" in env

    @pytest.mark.asyncio
    async def test_proposal_flow_gates_right_after_the_tool_call(self, live_settings):
        from ad_seller.flows.proposal_handling_flow import ProposalHandlingFlow

        live_settings.approval_gate_enabled = False
        live_settings.approval_required_above_value = 0.0
        flow = types.SimpleNamespace(_deal_value=lambda: 1000.0)
        assert ProposalHandlingFlow._approval_required(flow, get_settings()) is False

        await mcp_server.set_approval_gates(True, "proposal_decision")
        assert ProposalHandlingFlow._approval_required(flow, get_settings()) is True

        await mcp_server.set_approval_gates(False)
        assert ProposalHandlingFlow._approval_required(flow, get_settings()) is False

    @pytest.mark.asyncio
    async def test_spaces_in_required_flows_do_not_hide_a_gate(self, live_settings):
        from ad_seller.flows.proposal_handling_flow import ProposalHandlingFlow

        live_settings.approval_required_above_value = 0.0
        flow = types.SimpleNamespace(_deal_value=lambda: 1000.0)

        await mcp_server.set_approval_gates(True, "deal_registration, proposal_decision")

        assert get_settings().approval_required_flows == "deal_registration,proposal_decision"
        assert ProposalHandlingFlow._approval_required(flow, get_settings()) is True

    @pytest.mark.asyncio
    async def test_empty_required_flows_keeps_current_flows(self, live_settings):
        live_settings.approval_required_flows = "proposal_decision"

        result = json.loads(await mcp_server.set_approval_gates(True))

        assert result["required_flows"] == "(unchanged)"
        assert get_settings().approval_required_flows == "proposal_decision"
