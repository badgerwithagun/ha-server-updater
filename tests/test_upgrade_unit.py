"""Upgrades as a systemd unit: lost connections, restarts and leftovers."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.server_updater.const import DOMAIN, EVENT_SERVER_UPDATER
from custom_components.server_updater.ssh_client import (
    ServerCommandError,
    ServerConnection,
)

from .conftest import notifications, setup_server
from .fake_server import FakeServer

LOST = ServerCommandError("command_failed", command="systemctl show", error="Connection lost")


async def _press_update(hass) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.srv_update"}, blocking=True
    )
    await hass.async_block_till_done()


async def test_survives_lost_connection(hass, servers) -> None:
    fake = FakeServer()
    fake.add_upgrade("openssh-server")
    await setup_server(hass, servers, fake=fake)
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    fake.unit_progress = ["running", LOST, LOST, "running"]
    await _press_update(hass)

    assert events[-1].data["success"] is True
    assert fake.upgradable == []
    assert len(fake.commands_matching("^systemd-run ")) == 1
    assert fake.unit is None


async def test_connection_lost_while_starting(hass, servers) -> None:
    """The unit runs although the start command's reply never arrived."""
    fake = FakeServer()
    fake.add_upgrade("openssl")
    await setup_server(hass, servers, fake=fake)
    run = fake.run

    def _lose_reply(command, **kwargs):
        result = run(command, **kwargs)
        if command.startswith("systemd-run "):
            raise LOST
        return result

    with patch.object(fake, "run", _lose_reply):
        await _press_update(hass)
    assert len(fake.commands_matching("dist-upgrade")) == 1
    assert fake.upgradable == []


async def test_failure_reports_log_and_cleans_up(hass, servers) -> None:
    fake = FakeServer()
    fake.add_upgrade("openssl")
    fake.failures["dist-upgrade"] = (100, "E: dpkg was interrupted")
    entry, _ = await setup_server(hass, servers, fake=fake)
    await _press_update(hass)
    assert "dpkg was interrupted" in notifications(hass)[f"{DOMAIN}_{entry.entry_id}_update"]["message"]
    assert fake.unit is None

    fake.failures.clear()
    await _press_update(hass)
    assert fake.upgradable == []


async def test_server_gone_for_too_long(servers) -> None:
    fake = servers["h"] = FakeServer()
    fake.unit = "running"
    fake.unit_progress = [LOST] * 5
    conn = ServerConnection("h", 22, "u")
    with (
        patch("custom_components.server_updater.ssh_client.UPGRADE_RECONNECT_TIMEOUT", 0),
        pytest.raises(ServerCommandError) as raised,
    ):
        await conn.async_finish_upgrade()
    assert raised.value is LOST


async def test_unit_vanished_is_not_success(servers) -> None:
    """E.g. the server rebooted in the middle of the upgrade."""
    servers["h"] = FakeServer()
    with pytest.raises(ServerCommandError) as raised:
        await ServerConnection("h", 22, "u").async_finish_upgrade()
    assert raised.value.translation_key == "upgrade_interrupted"


async def test_joins_running_upgrade_and_clears_leftovers(servers) -> None:
    fake = servers["h"] = FakeServer()
    conn = ServerConnection("h", 22, "u")
    fake.unit, fake.unit_progress = "done", ["running", "running"]
    await conn.async_apply_updates()
    assert not fake.commands_matching("^systemd-run ")

    for leftover in ("done", "failed"):
        fake.unit = leftover
        await conn.async_apply_updates()
    assert len(fake.commands_matching("^systemd-run ")) == 2


@pytest.mark.parametrize("result", ["done", "failed"])
async def test_upgrade_is_followed_after_restart(hass, servers, result) -> None:
    fake = FakeServer()
    fake.unit, fake.unit_log = result, "E: broken"
    fake.unit_progress = ["running"] * 3
    events = async_capture_events(hass, EVENT_SERVER_UPDATER)
    await setup_server(hass, servers, fake=fake)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [event.data["success"] for event in events] == [result == "done"]
    assert fake.unit is None
    assert not fake.commands_matching("^systemd-run ")
