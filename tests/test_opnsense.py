"""OPNsense firewalls: firmware check and installation through the API."""
from __future__ import annotations

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.server_updater import opnsense
from custom_components.server_updater.const import DOMAIN, EVENT_SERVER_UPDATER

from .conftest import setup_server

ENTITY = "update.fw_firmware"
DATA = {
    "system": "opnsense",
    "name": "fw",
    "host": "fw",
    "port": 443,
    "api_key": "key",
    "api_secret": "secret",
    "verify_ssl": True,
}
FORM = {k: v for k, v in DATA.items() if k != "system"}
CHECK_LOG = "***GOT REQUEST TO CHECK FOR UPDATES***\n***DONE***"
UPDATE_LOG = "***GOT REQUEST TO UPDATE***\n"


class FakeOPNsense:
    """Answers like FirmwareController.php, including its misleading states."""

    def __init__(self) -> None:
        self.version = "25.7.10"
        self.packages: dict[str, tuple[str, str]] = {}
        self.needs_reboot = False
        self.major: str | None = None
        self.connection_error: str | None = None
        self.http_status = 200
        self.checked = True
        self.probe_too_slow = False
        self.running = ["ready"]
        self.log = CHECK_LOG
        # What upgradestatus shows after an update was requested; None =
        # firewall unreachable. The last element repeats.
        self.progress: list[str | None] = [UPDATE_LOG + "***DONE***"]
        self.updating = False
        self.requests: list[tuple[str, str]] = []

    async def handle(self, method, url, data):
        action = url.path.rsplit("/", 1)[1]
        self.requests.append((method, action))
        if self.http_status != 200:
            return self._response(method, url, {}, self.http_status)
        return self._response(method, url, getattr(self, f"_{action}")(method))

    @staticmethod
    def _response(method, url, payload, status=200):
        return AiohttpClientMockResponse(method, url, status=status, json=payload)

    def _status(self, method):
        product = {"product_name": "OPNsense", "product_version": self.version}
        if method == "POST":
            self.checked = not self.probe_too_slow
        elif self.probe_too_slow:
            self.checked = True
        if not self.checked:
            return {
                "product": {**product, "product_check": None},
                "status_msg": "Firmware status requires to check for update first",
                "status": "none",
            }
        status = "update" if self.packages else "upgrade" if self.major else "none"
        return {
            "product": {**product, "product_check": {"connection": "ok"}},
            "product_version": self.version,
            "needs_reboot": "1" if self.needs_reboot else "0",
            "all_packages": {
                name: {"name": name, "old": old, "new": new, "reason": "upgrade"}
                for name, (old, new) in self.packages.items()
            }
            or [],
            "upgrade_sets": [{"name": "packages"}] if self.major else [],
            "upgrade_major_version": self.major or "",
            "status": "error" if self.connection_error else status,
            "status_msg": self.connection_error or "ok",
        }

    def _running(self, method):
        return {"status": self.running.pop(0) if len(self.running) > 1 else self.running[0]}

    def _update(self, method):
        assert method == "POST"
        self.updating = True
        return {"status": "ok", "msg_uuid": "x"}

    def _upgradestatus(self, method):
        if self.updating:
            step = self.progress.pop(0) if len(self.progress) > 1 else self.progress[0]
            if step is None:
                raise aiohttp.ServerDisconnectedError
            self.log = step
            if "***DONE***" in step and "UPDATE***" in step and "failure" not in step:
                self.packages = {}
        status = "running"
        if not self.log:
            status = "error"
        elif "***DONE***" in self.log:
            status = "done"
        elif "***REBOOT***" in self.log:
            status = "reboot"
        return {"status": status, "log": self.log}


@pytest.fixture
def fw(aioclient_mock, monkeypatch) -> FakeOPNsense:
    monkeypatch.setattr(opnsense, "POLL_INTERVAL", 0)
    fake = FakeOPNsense()
    for method in ("GET", "POST"):
        for action in ("status", "running", "update", "upgradestatus"):
            aioclient_mock.request(
                method,
                f"https://fw:443/api/core/firmware/{action}",
                side_effect=fake.handle,
            )
    return fake


async def setup_fw(hass) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="fw", data=DATA, unique_id="fw:443:opnsense")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def install(hass) -> None:
    await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)
    await hass.async_block_till_done()


async def test_only_the_update_entity(hass, fw) -> None:
    entry = await setup_fw(hass)
    assert hass.states.async_entity_ids() == [ENTITY]
    state = hass.states.get(ENTITY)
    assert state.state == STATE_OFF
    assert state.attributes["installed_version"] == "25.7.10"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("version", "new"),
    [("26.1.9", "26.1.11_10"), ("26.1.11_2", "26.1.11_10"), ("26.1.11", "26.1.11_2")],
)
async def test_pending_updates(hass, fw, hass_ws_client, version, new) -> None:
    fw.version = version
    fw.packages = {"opnsense": (version, new), "kernel": ("25.7.8", "25.7.11")}
    fw.needs_reboot = True
    await setup_fw(hass)
    state = hass.states.get(ENTITY)
    assert state.state == STATE_ON
    assert state.attributes["latest_version"] == new
    assert "reboots" in state.attributes["release_summary"]

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "update/release_notes", "entity_id": ENTITY})
    notes = (await client.receive_json())["result"]
    assert "reboots automatically" in notes and "| kernel | 25.7.8 | 25.7.11 |" in notes


async def test_only_other_packages_pending(hass, fw) -> None:
    fw.packages = {"curl": ("1", "2"), "openssl": ("1", "2")}
    await setup_fw(hass)
    state = hass.states.get(ENTITY)
    assert state.state == STATE_ON
    assert state.attributes["latest_version"] == "25.7.10 (+2 packages)"


async def test_major_upgrade_is_shown_but_not_offered(hass, fw) -> None:
    fw.major = "26.1"
    await setup_fw(hass)
    state = hass.states.get(ENTITY)
    assert state.state == STATE_OFF
    assert state.attributes["major_upgrade"] == "26.1"


async def test_failed_check_is_not_reported_as_up_to_date(hass, fw) -> None:
    entry = await setup_fw(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    fw.connection_error = "No address record found"
    await coordinator.async_refresh()
    assert hass.states.get(ENTITY).state == STATE_UNAVAILABLE
    assert "No address record" in str(coordinator.last_exception)


async def test_missing_check_result_is_an_error(hass, fw) -> None:
    fw._status = lambda method: {"product": {"product_check": None}, "status": "none"}
    entry = await setup_fw(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_slow_check_waits_for_the_result(hass, fw) -> None:
    fw.probe_too_slow = True
    fw.running = ["busy", "busy", "ready"]
    fw.packages = {"curl": ("1", "2")}
    await setup_fw(hass)
    assert hass.states.get(ENTITY).state == STATE_ON
    assert fw.requests.count(("GET", "running")) == 3


async def test_install_without_reboot(hass, fw) -> None:
    fw.packages = {"curl": ("1", "2")}
    # The previous operation's "done" must not count, nor the web interface
    # restarting or the log being truncated in between.
    fw.progress = [
        CHECK_LOG, CHECK_LOG, "", UPDATE_LOG, None, None, UPDATE_LOG, UPDATE_LOG + "***DONE***",
    ]
    entry = await setup_fw(hass)
    await install(hass)
    assert hass.states.get(ENTITY).state == STATE_OFF
    assert len(fw.progress) == 1
    assert fw.requests.count(("POST", "update")) == 1
    assert not hass.data[DOMAIN][entry.entry_id]["apt"].rebooting


@pytest.mark.parametrize(
    "after",
    [
        [UPDATE_LOG + "***REBOOT***"],  # marker seen
        [None, ""],  # back up, log gone with /tmp
        [None],  # still down
    ],
)
async def test_install_with_reboot_starts_watch(hass, fw, monkeypatch, after) -> None:
    monkeypatch.setattr(opnsense, "OFFLINE_TIMEOUT", 0.05)
    fw.packages = {"kernel": ("1", "2")}
    fw.needs_reboot = True
    fw.progress = [UPDATE_LOG, *after]
    events = []
    hass.bus.async_listen(EVENT_SERVER_UPDATER, lambda e: events.append(e.data))
    entry = await setup_fw(hass)
    await install(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    assert coordinator.rebooting
    assert hass.states.get(ENTITY).attributes["in_progress"] is True

    fw.packages = {}
    await coordinator._async_check_reboot()
    await hass.async_block_till_done()
    assert not coordinator.rebooting
    assert hass.states.get(ENTITY).state == STATE_OFF
    assert [(e["action"], e["success"]) for e in events] == [("update", True), ("reboot", True)]


async def test_partial_failure_is_reported(hass, fw) -> None:
    fw.packages = {"curl": ("1", "2")}
    fw.progress = [
        UPDATE_LOG + "pkg: disk full\nPartial update failure detected: report\n***DONE***"
    ]
    await setup_fw(hass)
    with pytest.raises(HomeAssistantError, match="disk full"):
        await install(hass)
    assert hass.states.get(ENTITY).state == STATE_ON


async def test_update_that_never_starts(hass, fw, monkeypatch) -> None:
    monkeypatch.setattr(opnsense, "START_TIMEOUT", 0.05)
    fw.packages = {"curl": ("1", "2")}
    fw.progress = [CHECK_LOG]
    await setup_fw(hass)
    with pytest.raises(HomeAssistantError, match="did not start"):
        await install(hass)


async def test_no_check_during_update(hass, fw) -> None:
    entry = await setup_fw(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    before = len(fw.requests)
    async with coordinator._async_busy():
        await coordinator.async_refresh()
    assert len(fw.requests) == before
    assert coordinator.last_update_success


async def test_maintenance_leaves_firewall_alone(hass, fw, servers) -> None:
    fw.packages = {"curl": ("1", "2")}
    entry = await setup_fw(hass)
    await setup_server(hass, servers)
    result = await hass.services.async_call(
        DOMAIN, "run_maintenance", {}, blocking=True, return_response=True
    )
    assert [r["server"] for r in result["servers"]] == ["srv"]
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    with pytest.raises(ServiceValidationError, match="update.install"):
        await hass.services.async_call(
            DOMAIN, "run_maintenance", {"servers": [device.id]}, blocking=True
        )
    assert ("POST", "update") not in fw.requests


async def start_flow(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "opnsense"}
    )


async def test_user_flow(hass, fw) -> None:
    result = await start_flow(hass)
    for status, error in ((401, "invalid_auth"), (403, "invalid_auth"), (500, "cannot_connect")):
        fw.http_status = status
        result = await hass.config_entries.flow.async_configure(result["flow_id"], FORM)
        assert result["errors"] == {"base": error}
    fw.http_status = 200
    result = await hass.config_entries.flow.async_configure(result["flow_id"], FORM)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == DATA
    assert result["result"].unique_id == "fw:443:opnsense"

    result = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], FORM)
    assert result["reason"] == "already_configured"


async def test_rejected_key_starts_reauth(hass, fw) -> None:
    entry = await setup_fw(hass)
    fw.http_status = 401
    await hass.data[DOMAIN][entry.entry_id]["apt"].async_refresh()
    await hass.async_block_till_done()
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert flow["step_id"] == "reauth_opnsense"
    fw.http_status = 200
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "new", "api_secret": "", "verify_ssl": False}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert (entry.data["api_key"], entry.data["api_secret"]) == ("new", "secret")
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_keeps_secrets_and_options_hide_apt(hass, fw) -> None:
    entry = await setup_fw(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_opnsense"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {**FORM, "name": "Firewall", "api_key": "", "api_secret": ""},
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.title == "Firewall"
    assert entry.data["api_secret"] == "secret"

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert set(result["data_schema"].schema) == {"scan_interval_minutes", "notify_on_failure"}


@pytest.mark.parametrize(
    ("language", "error", "warning"),
    [
        ("de", "fw hat den API-Schlüssel oder das Secret abgelehnt", "automatisch neu"),
        ("en", "fw rejected the API key or secret", "reboots automatically"),
    ],
)
async def test_texts_in_configured_language(hass, fw, language, error, warning) -> None:
    hass.config.language = language
    result = await start_flow(hass)
    fw.http_status = 401
    result = await hass.config_entries.flow.async_configure(result["flow_id"], FORM)
    assert result["description_placeholders"]["error"] == error

    fw.http_status = 200
    fw.packages = {"kernel": ("1", "2")}
    fw.needs_reboot = True
    await setup_fw(hass)
    state = hass.states.async_all("update")[0]
    entity = hass.data["entity_components"]["update"].get_entity(state.entity_id)
    assert warning in await entity.async_release_notes()
