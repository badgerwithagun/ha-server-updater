"""Upgrades as a systemd unit: lost connections, restarts of Home Assistant, fallback."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.server_updater.const import DOMAIN, EVENT_SERVER_UPDATER
from custom_components.server_updater.ssh_client import _parse_upgrade_log

from .conftest import notifications, setup_server
from .fake_server import FakeServer

SSH = "custom_components.server_updater.ssh_client"


@pytest.fixture
def fake() -> FakeServer:
    server = FakeServer()
    server.add_upgrade("openssl")
    return server


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["apt"]


def _outcomes(events) -> list[tuple[str, bool]]:
    return [(e.data["action"], e.data["success"]) for e in events]


async def _restart(hass, entry) -> None:
    """Load the entry again, as after a restart of Home Assistant."""
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _interrupt_upgrade(hass, entry, fake, *, reboot: bool) -> None:
    """Home Assistant is stopped while the upgrade runs."""

    class Stopped(BaseException):
        pass

    with (
        patch(f"{SSH}.ServerConnection._async_follow_upgrade", side_effect=Stopped),
        pytest.raises(Stopped),
    ):
        await _coordinator(hass, entry).async_apply_updates(reboot=reboot)
    assert fake.unit == "running"


async def test_runs_as_unit_and_cleans_up(hass, servers, fake) -> None:
    fake.upgrade_checks = 3
    entry, _ = await setup_server(hass, servers, fake=fake)
    # Ordinary checks don't look at the unit.
    assert not fake.commands_matching("systemctl")
    for _ in range(2):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.upgradable == []
    assert fake.unit is None
    assert len(fake.commands_matching("^systemd-run")) == 2
    assert not fake.commands_matching("^apt-get -y")
    assert "pending_upgrade" not in entry.data


async def test_lost_connection_is_reestablished(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    logins = fake.logins
    # The first one is before the start, the second one during the upgrade.
    fake.upgrade_checks = 1
    fake.breaks_after = ["^systemd-run", "^systemctl show"]
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    # A connection that breaks before anything was started is an error.
    with pytest.raises(HomeAssistantError, match="Connection lost"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.unit is None

    # Lost on starting the unit: must not be started a second time.
    await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert len(fake.commands_matching("^systemd-run")) == 1
    assert fake.logins >= logins + 3
    assert _outcomes(events) == [("update", False), ("update", True)]


async def test_server_unreachable_for_long_is_reported_later(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    original = fake.run

    def run(command, **kwargs):
        result = original(command, **kwargs)
        if command.startswith("systemd-run"):
            fake.reachable = False
        return result

    with (
        patch.object(fake, "run", run),
        patch(f"{SSH}.UPGRADE_RECONNECT_TIMEOUT", 0),
        pytest.raises(HomeAssistantError, match="continues there"),
    ):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert _outcomes(events) == [("update", False)]
    assert notifications(hass)
    assert entry.data["pending_upgrade"]

    # Unreachable at the next check, too: still not forgotten.
    await _coordinator(hass, entry).async_refresh()
    assert entry.data["pending_upgrade"]

    fake.reachable = True
    await _coordinator(hass, entry).async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _outcomes(events) == [("update", False), ("update", True)]
    assert events[-1].data["packages"] == 1
    assert not notifications(hass)
    assert fake.unit is None
    assert "pending_upgrade" not in entry.data


async def test_rejected_login_while_reconnecting_is_not_retried(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.breaks_after = ["^systemd-run"]
    fake.login_password = None
    original = fake.run

    def run(command, **kwargs):
        if command.startswith("systemd-run"):
            fake.login_password = "changed"
        return original(command, **kwargs)

    with patch.object(fake, "run", run), pytest.raises(HomeAssistantError, match="continues"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert entry.data["pending_upgrade"]


async def test_endless_upgrade(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.upgrade_checks = 100
    with (
        patch(f"{SSH}.UPGRADE_UNIT_TIMEOUT", 0),
        pytest.raises(HomeAssistantError, match="still running"),
    ):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.unit == "running"
    assert entry.data["pending_upgrade"]


async def test_home_assistant_restarted_during_update(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    await _interrupt_upgrade(hass, entry, fake, reboot=False)
    fake.upgrade_checks = 2
    await _restart(hass, entry)
    assert _outcomes(events) == [("update", True)]
    assert not fake.commands_matching("^reboot$")
    assert "pending_upgrade" not in entry.data
    assert len(fake.commands_matching("^systemd-run")) == 1


@pytest.mark.parametrize(("hours", "reboots"), [(1, True), (3, False)])
async def test_home_assistant_restarted_during_update_and_reboot(
    hass, servers, fake, freezer, hours, reboots
) -> None:
    """The reboot is made up for, unless it was requested too long ago."""
    entry, _ = await setup_server(hass, servers, fake=fake)
    await _interrupt_upgrade(hass, entry, fake, reboot=True)
    freezer.tick(timedelta(hours=hours))
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    await _restart(hass, entry)
    assert _outcomes(events) == [("update", True)]
    assert bool(fake.commands_matching("^reboot$")) is reboots
    assert _coordinator(hass, entry).rebooting is reboots


async def test_failure_after_restart_is_reported(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    await _interrupt_upgrade(hass, entry, fake, reboot=True)
    fake.upgrade_error = "E: dpkg broken"
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    await _restart(hass, entry)
    assert _outcomes(events) == [("update", False)]
    assert "dpkg broken" in events[0].data["error"]
    assert not fake.commands_matching("^reboot$")
    assert fake.unit is None


async def test_server_restarted_during_upgrade(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    await _interrupt_upgrade(hass, entry, fake, reboot=False)
    fake.unit = None
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    await _restart(hass, entry)
    assert _outcomes(events) == [("update", False)]
    assert "dpkg --configure -a" in events[0].data["error"]
    # Reported once.
    await _coordinator(hass, entry).async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(events) == 1


async def test_upgrade_of_another_home_assistant_is_left_alone(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.unit, fake.upgrade_checks = "running", 100
    await _coordinator(hass, entry).async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not fake.commands_matching("systemctl")
    with pytest.raises(HomeAssistantError, match="wasn't started from here"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.unit == "running"
    assert "pending_upgrade" not in entry.data


@pytest.mark.parametrize("state", ["done", "failed"])
async def test_leftover_unit_does_not_block(hass, servers, fake, state) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.unit = state
    await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.upgradable == []
    assert fake.unit is None


@pytest.mark.parametrize("systemd", [True, False])
async def test_fallback_to_ssh_session(hass, servers, fake, systemd) -> None:
    """Old sudoers rule or no systemd: upgraded as before."""
    fake.systemd = systemd
    fake.failures["^systemd-run"] = (1, "sudo: a password is required")
    entry, _ = await setup_server(hass, servers, fake=fake)
    await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert fake.upgradable == []
    assert len(fake.commands_matching("^apt-get -y")) == 1
    assert len(fake.commands_matching("^systemd-run")) == systemd
    assert "pending_upgrade" not in entry.data

    fake.upgrade_error = "E: dpkg broken"
    with pytest.raises(HomeAssistantError, match="dpkg broken"):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert "pending_upgrade" not in entry.data


async def test_download_failure_is_retried_once(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    original = fake.run

    def run(command, **kwargs):
        if "No-Cache" in command:
            fake.upgrade_error = None
        return original(command, **kwargs)

    fake.upgrade_error = "E: Unable to fetch some archives, maybe run apt-get update"
    with patch.object(fake, "run", run), patch(f"{SSH}.APT_FETCH_RETRY_DELAY", 0):
        await _coordinator(hass, entry).async_apply_updates(reboot=False)
    assert len(fake.commands_matching("^systemd-run")) == 2
    assert fake.upgradable == []


async def test_reload_during_upgrade_keeps_one_follower(hass, servers, fake) -> None:
    entry, _ = await setup_server(hass, servers, fake=fake)
    fake.upgrade_checks = 200
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    task = hass.async_create_task(_coordinator(hass, entry).async_apply_updates(reboot=False))
    while fake.unit != "running":
        await asyncio.sleep(0)
    await hass.config_entries.async_reload(entry.entry_id)
    fake.upgrade_checks = 0
    await task
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _outcomes(events) == [("update", True)]


def test_log_of_the_last_run_only() -> None:
    unit = "server-updater-upgrade.service"
    log = (
        "E: Unable to fetch some archives\n"
        f"{unit}: Failed with result 'exit-code'.\n"
        "Started {}.\n"
        "(Reading database ... \r(Reading database ... 50%\rSetting up foo (1.0) ...\n"
        "E: Sub-process /usr/bin/dpkg returned an error code (1)\n"
        f"{unit}: Main process exited, code=exited, status=100/n/a\n"
    )
    expected = "Setting up foo (1.0) ...\nE: Sub-process /usr/bin/dpkg returned an error code (1)"
    assert _parse_upgrade_log(log.format(f"{unit} - /usr/bin/apt-get -y dist-upgrade")) == expected
    # Older systemd.
    assert _parse_upgrade_log(log.format("/usr/bin/apt-get -y -o x dist-upgrade")) == expected

