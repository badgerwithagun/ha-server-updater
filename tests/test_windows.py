"""Windows Server: setup, update search and installation, with WinRM simulated.

tests/windows_e2e.py runs the PowerShell scripts themselves on real Windows.
"""
from __future__ import annotations

import base64
import json
import time
from unittest.mock import patch

import pytest
import requests
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pypsrp.exceptions import AuthenticationError, WSManFaultError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.server_updater import windows
from custom_components.server_updater.const import DOMAIN, EVENT_SERVER_UPDATER
from custom_components.server_updater.ssh_client import (
    ServerAuthError,
    ServerCommandError,
    ServerConnectionError,
)
from custom_components.server_updater.windows import WindowsConnection, _new_build

from .conftest import setup_server

ENTITY = "update.dc_windows_updates"
DATA = {
    "system": "windows",
    "name": "dc",
    "host": "dc",
    "port": 5985,
    "username": "LAB\\ha",
    "password": "secret",
    "ssl": False,
    "verify_ssl": True,
}
FORM = {k: v for k, v in DATA.items() if k != "system"}
CUMULATIVE = {
    "title": "2025-10 Cumulative Update for Microsoft server operating system version 21H2 "
    "for x64-based Systems (KB5066782) (20348.4294)",
    "kb": ["5066782"],
}
DOTNET = {"title": "2025-10 Cumulative Update for .NET Framework (KB5066139)", "kb": ["5066139"]}
LOST = ServerConnectionError("connect_timeout", host="dc", port=5985)


class FakeWindows:
    """Answers the integration's scripts the way they do on a server."""

    def __init__(self) -> None:
        self.updates = []
        self.admin = True
        self.error = None
        self.uptime = 86400
        self.reboot_required = False
        self.fail = None
        self.start: dict | Exception = {}
        # Task running, stored status; the last element repeats. An exception
        # = no answer.
        self.progress: list = [(False, {"state": "done", "failed": []})]
        self.calls: list[str] = []

    def run(self, connection, label, script, timeout, parameters):
        self.calls.append(label)
        if self.fail:
            raise self.fail
        return json.dumps(getattr(self, "_" + label.replace(" ", "_"))(parameters))

    def _connection_test(self, _):
        return {"admin": self.admin, "error": self.error}

    def _update_search(self, _):
        if not self.admin or self.error:
            return {"admin": self.admin, "error": self.error}
        return {
            "admin": True,
            "updates": self.updates,
            "name": "Microsoft Windows Server 2022 Standard",
            "build": "20348.4171",
            "uptime": self.uptime,
            "reboot": self.reboot_required,
        }

    def _update_installation(self, parameters):
        assert "CreateUpdateInstaller" in base64.b64decode(parameters["Install"]).decode("utf-16-le")
        if isinstance(self.start, Exception):
            raise self.start
        return self.start

    def _update_status(self, _):
        step = self.progress.pop(0) if len(self.progress) > 1 else self.progress[0]
        if isinstance(step, Exception):
            raise step
        running, status = step
        if status and status.get("state") == "done" and not status.get("failed"):
            self.updates = []
        return {"running": running, "status": json.dumps(status) if status else None}

    def _reboot(self, _):
        self.uptime = 0
        self.reboot_required = False
        return {}


@pytest.fixture
def server(monkeypatch) -> FakeWindows:
    fake = FakeWindows()
    monkeypatch.setattr(windows, "INSTALL_POLL_INTERVAL", 0)
    monkeypatch.setattr(WindowsConnection, "_run", lambda self, *args: fake.run(self, *args))
    return fake


async def setup_windows(hass, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="dc", data={**DATA, **data}, unique_id="dc:5985:windows"
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def coordinator_of(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["apt"]


async def install(hass) -> None:
    await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    await hass.async_block_till_done()


async def test_entities(hass, server) -> None:
    entry = await setup_windows(hass)
    assert set(hass.states.async_entity_ids()) == {
        ENTITY,
        "binary_sensor.dc_reachable",
        "binary_sensor.dc_reboot_required",
        "button.dc_update",
        "button.dc_update_and_reboot",
        "button.dc_reboot",
        "sensor.dc_last_boot",
    }
    state = hass.states.get(ENTITY)
    assert state.state == STATE_OFF
    assert state.attributes["title"] == "Windows Server 2022 Standard"
    assert state.attributes["installed_version"] == "20348.4171"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pending_updates(hass, server, hass_ws_client) -> None:
    server.updates = [CUMULATIVE, DOTNET, {"title": "No article", "kb": []}]
    await setup_windows(hass)
    state = hass.states.get(ENTITY)
    assert state.state == STATE_ON
    assert state.attributes["latest_version"] == "20348.4294"
    assert state.attributes["release_summary"] == "KB5066782, KB5066139, No article"
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "update/release_notes", "entity_id": ENTITY})
    notes = (await client.receive_json())["result"]
    assert "(https://support.microsoft.com/help/5066139)" in notes
    assert notes.endswith("- No article")


async def test_count_without_a_new_build(hass, server) -> None:
    server.updates = [DOTNET]
    await setup_windows(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "20348.4171 (+1 update)"


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        (["x (KB1) (20348.10)", "x (KB2) (20348.99)"], "20348.99"),
        (["x (KB1) (20348.5)"], None),  # not newer
        (["x (KB1) (26100.99)"], None),  # another Windows version
        (["x (KB1)"], None),
    ],
)
def test_new_build(titles, expected) -> None:
    assert _new_build("20348.5", titles) == expected


async def test_failed_search_is_not_up_to_date(hass, server) -> None:
    entry = await setup_windows(hass)
    server.error = "0x8024402C: name not resolved"
    await coordinator_of(hass, entry).async_refresh()
    assert hass.states.get(ENTITY).state == STATE_UNAVAILABLE
    assert "0x8024402C" in str(coordinator_of(hass, entry).last_exception)


async def test_install(hass, server) -> None:
    server.updates = [CUMULATIVE]
    running = (True, {"state": "running"})
    # Task not visible yet, connection lost in between.
    server.progress = [
        (False, {"state": "starting"}), running, LOST, running, (True, {"state": "done"}),
    ]
    entry = await setup_windows(hass)
    await install(hass)
    assert hass.states.get(ENTITY).state == STATE_OFF
    assert len(server.progress) == 1
    assert "reboot" not in server.calls
    assert "pending_upgrade" not in entry.data


async def test_unanswered_start_is_followed(hass, server) -> None:
    server.updates = [CUMULATIVE]
    server.start = LOST
    await setup_windows(hass)
    await install(hass)
    assert server.calls.count("update installation") == 1
    assert hass.states.get(ENTITY).state == STATE_OFF


@pytest.mark.parametrize(
    ("start", "status", "error"),
    [
        ({"busy": True}, None, "already running"),
        ({"error": "0x80070005: denied"}, None, "0x80070005"),
        ({}, {"state": "done", "failed": ["KB1 (0x800F0922)"]}, "0x800F0922"),
        ({}, {"state": "done", "error": "0x80240438: offline"}, "0x80240438"),
        ({}, {"state": "done", "error": "x", "reboot_first": True}, "has to be rebooted"),
        ({}, {"state": "running"}, "interrupted"),
        ({}, None, "interrupted"),
    ],
)
async def test_install_errors(hass, server, start, status, error) -> None:
    server.updates = [CUMULATIVE]
    server.start = start
    server.progress = [(False, status)]
    entry = await setup_windows(hass)
    with pytest.raises(HomeAssistantError, match=error):
        await install(hass)
    assert "pending_upgrade" not in entry.data


async def test_outcome_after_restart_of_home_assistant(hass, server) -> None:
    server.updates = [CUMULATIVE]
    events = []
    hass.bus.async_listen(EVENT_SERVER_UPDATER, lambda e: events.append(e.data))
    pending = {"started": time.time() - 60, "packages": 1, "reboot": True}
    entry = await setup_windows(hass, pending_upgrade=pending)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "update installation" not in server.calls
    assert server.calls.count("reboot") == 1
    assert [(e["action"], e["success"]) for e in events] == [("update", True)]
    assert "pending_upgrade" not in entry.data


async def test_reboot(hass, server) -> None:
    server.reboot_required = True
    entry = await setup_windows(hass)
    coordinator = coordinator_of(hass, entry)
    assert hass.states.get("binary_sensor.dc_reboot_required").state == STATE_ON
    issue = ir.async_get(hass).async_get_issue(DOMAIN, coordinator.reboot_issue_id)
    assert "pending reboot" in issue.translation_placeholders["reason"]

    await coordinator.async_reboot()
    # Logins fail until the domain is available; that needs no new password.
    server.fail = ServerAuthError("windows_login_rejected", host="dc", username="ha")
    await coordinator._async_check_reboot()
    await hass.async_block_till_done()
    assert coordinator.rebooting
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    server.fail = None
    server.uptime = -5
    await coordinator._async_check_reboot()
    await hass.async_block_till_done()
    assert not coordinator.rebooting
    assert hass.states.get("binary_sensor.dc_reboot_required").state == STATE_OFF


async def test_maintenance_only_if_selected(hass, server, servers) -> None:
    server.updates = [CUMULATIVE]
    entry = await setup_windows(hass)
    await setup_server(hass, servers)

    async def maintain(**data):
        result = await hass.services.async_call(
            DOMAIN, "run_maintenance", data, blocking=True, return_response=True
        )
        return result["servers"]

    assert [r["server"] for r in await maintain()] == ["srv"]
    assert "update installation" not in server.calls
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    result = (
        await maintain(servers=[device.id], update_containers=True, prune_images=True)
    )[0]
    assert (result["error"], result["packages_updated"], result["rebooted"]) == (None, 1, False)


async def start_flow(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "windows"}
    )


async def test_user_flow(hass, server) -> None:
    async def submit(**changes):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {**FORM, **changes}
        )

    result = await start_flow(hass)
    assert (await submit(ssl=True))["errors"] == {"port": "winrm_port_mismatch"}
    assert (await submit(port=5986))["errors"] == {"port": "winrm_port_mismatch"}
    assert not server.calls
    server.admin = False
    answer = await submit()
    assert answer["errors"] == {"base": "invalid_auth"}
    assert "LocalAccountTokenFilterPolicy" in answer["description_placeholders"]["error"]
    server.admin = True
    server.fail = LOST
    assert (await submit())["errors"] == {"base": "cannot_connect"}
    server.fail = None
    answer = await submit()
    await hass.async_block_till_done()
    assert answer["type"] is FlowResultType.CREATE_ENTRY
    assert answer["data"] == DATA
    assert answer["result"].unique_id == "dc:5985:windows"


async def test_reauth_and_reconfigure_keep_the_password(hass, server) -> None:
    entry = await setup_windows(hass)
    server.fail = ServerAuthError("windows_login_rejected", host="dc", username="ha")
    await coordinator_of(hass, entry).async_refresh()
    await hass.async_block_till_done()
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    assert (flow["context"]["source"], flow["step_id"]) == (SOURCE_REAUTH, "reauth_windows")
    server.fail = None
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "ha@lab", "password": ""}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert (entry.data["username"], entry.data["password"]) == ("ha@lab", "secret")

    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_windows"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**FORM, "name": "DC1", "password": "", "port": 5986, "ssl": True}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert (entry.title, entry.data["password"], entry.data["ssl"]) == ("DC1", "secret", True)
    assert entry.state is ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert set(result["data_schema"].schema) == {"scan_interval_minutes", "notify_on_failure"}


@pytest.mark.parametrize(
    ("raised", "expected", "key"),
    [
        (AuthenticationError("no"), ServerAuthError, "windows_login_rejected"),
        (WSManFaultError(5, "dc", "denied", None, None, None), ServerAuthError, "windows_not_admin"),
        (WSManFaultError(9, "dc", "quota", None, None, None), ServerCommandError, "command_failed"),
        (requests.exceptions.SSLError("x"), ServerConnectionError, "windows_certificate_untrusted"),
        (requests.exceptions.ConnectTimeout("x"), ServerConnectionError, "connect_timeout"),
        (requests.exceptions.ConnectionError("x"), ServerConnectionError, "connect_failed"),
    ],
)
async def test_error_mapping(hass, raised, expected, key) -> None:
    with (
        patch("pypsrp.wsman._TransportHTTP.send", side_effect=raised),
        pytest.raises(expected) as caught,
    ):
        await WindowsConnection(hass, DATA).async_test_connection()
    assert caught.value.translation_key == key


@pytest.mark.parametrize("failures", [1, 99])
async def test_retry_if_windows_cannot_start_a_session(hass, monkeypatch, failures) -> None:
    monkeypatch.setattr(windows, "_HOST_PROCESS_RETRY_DELAYS", (0, 0))
    attempts = []

    def _run_once(*args):
        attempts.append(1)
        if len(attempts) <= failures:
            raise WSManFaultError(0x80040154, "dc", "no host process", None, None, None)
        return '{"admin": true}'

    monkeypatch.setattr(WindowsConnection, "_run_once", _run_once)
    connection = WindowsConnection(hass, DATA)
    if failures == 1:
        await connection.async_test_connection()
        assert len(attempts) == 2
    else:
        with pytest.raises(ServerCommandError) as caught:
            await connection.async_test_connection()
        assert "no host process" in caught.value.translation_placeholders["error"]
        assert len(attempts) == 3
