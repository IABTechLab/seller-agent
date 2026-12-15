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
    """The real cached settings, restored afterwards; .env written to tmp.

    The approval variables are cleared from the process environment: other
    test modules import the CLI, whose ``load_dotenv`` copies a local .env
    into it, and the tool reports environment overrides.
    """
    monkeypatch.chdir(tmp_path)
    for var in ("APPROVAL_GATE_ENABLED", "APPROVAL_REQUIRED_FLOWS", "APPROVAL_TIMEOUT_HOURS"):
        monkeypatch.delenv(var, raising=False)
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

        result = json.loads(await mcp_server.set_approval_gates(True, " proposal_decision ", 12))

        assert result["note"].startswith("Applied now")
        assert "warnings" not in result, result.get("warnings")
        assert all(c["saved_to_env_file"] for c in result["settings"])
        # Settings are per process: the note must say other workers need a restart.
        assert "worker" in result["note"] and "restart" in result["note"]
        current = get_settings()
        assert current.approval_gate_enabled is True
        assert current.approval_required_flows == "proposal_decision"
        assert current.approval_timeout_hours == 12

        env = (tmp_path / ".env").read_text()
        assert "APPROVAL_GATE_ENABLED=true" in env
        assert "APPROVAL_REQUIRED_FLOWS=proposal_decision" in env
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

        await mcp_server.set_approval_gates(True, " proposal_decision , ")

        assert get_settings().approval_required_flows == "proposal_decision"
        assert ProposalHandlingFlow._approval_required(flow, get_settings()) is True

    @pytest.mark.asyncio
    async def test_empty_required_flows_keeps_current_flows(self, live_settings):
        live_settings.approval_required_flows = "proposal_decision"

        result = json.loads(await mcp_server.set_approval_gates(True))

        assert result["required_flows"] == "(unchanged)"
        assert get_settings().approval_required_flows == "proposal_decision"


# ---------------------------------------------------------------------------
# Review follow-up: the gate change can't be silently lost or mislabelled,
# and a package that goes live has sane terms.
# ---------------------------------------------------------------------------


class TestApprovalGateSettingsAreHonest:
    @pytest.mark.asyncio
    async def test_unknown_flow_name_is_rejected_and_nothing_changes(self, live_settings):
        live_settings.approval_gate_enabled = False
        live_settings.approval_required_flows = ""

        result = json.loads(
            await mcp_server.set_approval_gates(True, "deal_registration, proposal_decison")
        )

        assert result["error"] == "invalid_approval_settings"
        assert "proposal_decison" in result["problems"][0]
        assert "proposal_decision" in result["problems"][0]  # lists the known flows
        assert get_settings().approval_gate_enabled is False
        assert get_settings().approval_required_flows == ""

    @pytest.mark.asyncio
    async def test_timeout_under_one_hour_is_rejected(self, live_settings):
        live_settings.approval_timeout_hours = 24
        result = json.loads(await mcp_server.set_approval_gates(True, timeout_hours=-5))
        assert result["error"] == "invalid_approval_settings"
        assert get_settings().approval_timeout_hours == 24

    @pytest.mark.asyncio
    async def test_unwritable_env_file_still_applies_and_says_so(self, live_settings, monkeypatch):
        def read_only(key, value):
            raise PermissionError(13, "Permission denied", ".env")

        monkeypatch.setattr(mcp_server, "_update_env", read_only)
        live_settings.approval_gate_enabled = False

        result = json.loads(await mcp_server.set_approval_gates(True, "proposal_decision"))

        assert result["status"] == "updated"
        assert get_settings().approval_gate_enabled is True
        assert get_settings().approval_required_flows == "proposal_decision"
        assert not any(c["saved_to_env_file"] for c in result["settings"])
        assert any("reverts on restart" in w for w in result["warnings"])

    @pytest.mark.asyncio
    async def test_environment_override_is_reported(self, live_settings, monkeypatch):
        monkeypatch.setenv("APPROVAL_GATE_ENABLED", "false")

        result = json.loads(await mcp_server.set_approval_gates(True, "proposal_decision"))

        assert get_settings().approval_gate_enabled is True
        warning = next(w for w in result["warnings"] if "APPROVAL_GATE_ENABLED" in w)
        assert "wins on restart" in warning

    @pytest.mark.asyncio
    async def test_matching_environment_value_is_not_a_warning(self, live_settings, monkeypatch):
        monkeypatch.setenv("APPROVAL_GATE_ENABLED", "true")
        result = json.loads(await mcp_server.set_approval_gates(True, "proposal_decision"))
        assert not any("APPROVAL_GATE_ENABLED" in w for w in result.get("warnings", []))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw", "enabled", "overrides"),
        [
            ("True", True, False),
            ("1", True, False),
            ("off", False, False),
            ("0", True, True),
            ("True", False, True),
            ("not-a-bool", True, True),
        ],
    )
    async def test_environment_value_is_compared_as_settings_read_it(
        self, live_settings, monkeypatch, raw, enabled, overrides
    ):
        monkeypatch.setenv("APPROVAL_GATE_ENABLED", raw)
        result = json.loads(await mcp_server.set_approval_gates(enabled, "proposal_decision"))
        warned = any("APPROVAL_GATE_ENABLED" in w for w in result.get("warnings", []))
        assert warned is overrides

    @pytest.mark.asyncio
    async def test_saves_to_the_env_file_settings_loaded(
        self, live_settings, tmp_path, monkeypatch
    ):
        """A .env in a parent directory is updated, not hidden by a new one."""
        (tmp_path / ".env").write_text("SELLER_DOMAIN=pub.example\nAPPROVAL_GATE_ENABLED=false\n")
        (tmp_path / "app").mkdir()
        monkeypatch.chdir(tmp_path / "app")

        await mcp_server.set_approval_gates(True, "proposal_decision")

        assert not (tmp_path / "app" / ".env").exists()
        lines = (tmp_path / ".env").read_text().splitlines()
        assert lines[:2] == ["SELLER_DOMAIN=pub.example", "APPROVAL_GATE_ENABLED=true"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("configured", ["", "deal_registration", " proposal_decision"])
    async def test_enabling_with_nothing_gated_warns(self, live_settings, configured):
        live_settings.approval_required_flows = configured

        result = json.loads(await mcp_server.set_approval_gates(True))

        assert any("no known flow is selected" in w for w in result["warnings"])

    @pytest.mark.asyncio
    async def test_no_flow_warning_when_gating_or_disabling(self, live_settings):
        live_settings.approval_required_flows = "proposal_decision"
        assert "warnings" not in json.loads(await mcp_server.set_approval_gates(True))

        live_settings.approval_required_flows = ""
        assert "warnings" not in json.loads(await mcp_server.set_approval_gates(False))

    @pytest.mark.asyncio
    async def test_known_flows_are_listed(self):
        result = json.loads(await mcp_server.list_configurable_flows())
        assert "proposal_decision" in result["approval_gates"]["known_flows"]

    @pytest.mark.asyncio
    async def test_timeout_setting_reaches_the_approval_gate(self, live_settings):
        from datetime import datetime, timedelta

        from ad_seller.events.approval import ApprovalGate

        class Store(dict):
            async def set(self, key, value, ttl=None):
                self[key] = value

            async def get(self, key):
                return self.get_item(key)

            def get_item(self, key):
                return dict.get(self, key)

        live_settings.approval_timeout_hours = 2
        request = await ApprovalGate(Store()).request_approval(
            flow_id="f",
            flow_type="t",
            gate_name="proposal_decision",
            context={},
            flow_state_snapshot={},
        )
        assert request.expires_at - datetime.utcnow() < timedelta(hours=2, minutes=1)
        assert request.expires_at - datetime.utcnow() > timedelta(hours=1, minutes=59)


class TestCreatePackageTerms:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name, base, floor, problem",
        [
            ("  ", 12.0, 8.0, "name"),
            ("Bad floor", 5.0, 50.0, "floor_price must not be above"),
            ("Negative", -5.0, -10.0, "base_price must be greater"),
            ("Zero floor", 12.0, 0.0, "floor_price must be greater"),
        ],
    )
    async def test_bad_terms_are_rejected_and_nothing_is_published(
        self, name, base, floor, problem
    ):
        before = json.loads(await mcp_server.list_packages())["packages"]
        result = json.loads(await mcp_server.create_package(name, "display", base, floor))

        assert result["error"] == "invalid_package"
        assert any(problem in p for p in result["problems"])
        after = json.loads(await mcp_server.list_packages())["packages"]
        assert len(after) == len(before)

    @pytest.mark.asyncio
    async def test_floor_equal_to_base_is_allowed(self):
        result = json.loads(await mcp_server.create_package(_name("Flat"), "display", 10.0, 10.0))
        assert result["status"] == "created"

    @pytest.mark.asyncio
    async def test_mcp_and_rest_share_the_product_lookup(self, monkeypatch):
        calls = []
        from ad_seller.services import catalog_service as svc

        real = svc.resolve_product_ids

        async def spy(ids, catalog, storage):
            calls.append(list(ids))
            return await real(ids, catalog, storage)

        monkeypatch.setattr(svc, "resolve_product_ids", spy)
        pid = next(iter(await _catalog()))
        await mcp_server.create_package(_name("Shared"), "display", 12.0, 8.0, product_ids=pid)

        from ad_seller.interfaces.api.routers import media_kit as router
        from ad_seller.storage.factory import get_storage

        await router._resolve_package_products([pid], await get_storage())
        assert calls == [[pid], [pid]]
