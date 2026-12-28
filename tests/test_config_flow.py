"""Config flow: adding a server, reconfiguring it, reauthentication and host key pinning."""
from __future__ import annotations

from pathlib import Path

import asyncssh
import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.server_updater.const import CONF_HOST_KEY, DOMAIN
from custom_components.server_updater.ssh_client import host_key_file, host_key_fingerprint

from .conftest import setup_server
from .fake_server import FakeServer, new_host_key, public_key

USER_INPUT = {
    "name": "Web",
    "host": "web",
    "port": 22,
    "username": "ha",
    "password": "secret",
    "private_key": "",
    "private_key_passphrase": "",
    "use_sudo": True,
    "sudo_password": "",
}


async def start_linux_flow(hass, user_input=USER_INPUT):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "linux"}
    )
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def accept_host_key(hass, result, accept=True):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"accept_new_host_key": accept}
    )


def fingerprint(fake) -> str:
    return host_key_fingerprint(public_key(fake.host_key))


def reconfigure_input(**changes) -> dict:
    data = {
        "name": "srv",
        "host": "srv",
        "port": 22,
        "username": "ha",
        "password": "",
        "private_key": "",
        "private_key_passphrase": "",
        "use_sudo": True,
        "sudo_password": "",
    }
    data.update(changes)
    return data


async def test_first_host_key_must_be_confirmed(hass, servers) -> None:
    fake = servers["web"] = FakeServer()
    result = await start_linux_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "new_host_key"
    assert result["description_placeholders"] == {
        "host": "web:22",
        "fingerprint": fingerprint(fake),
        "command": "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub",
    }

    result = await accept_host_key(hass, result, accept=False)
    assert result["errors"] == {"base": "host_key_not_accepted"}
    # Credentials weren't sent so far.
    assert fake.logins == 0

    result = await accept_host_key(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST_KEY] == public_key(fake.host_key)
    assert "accept_new_host_key" not in result["data"]
    assert result["result"].unique_id == "web:22:ha"


async def test_wrong_password_does_not_ask_for_the_host_key_again(hass, servers) -> None:
    fake = servers["web"] = FakeServer()
    fake.login_password = "other"
    result = await accept_host_key(hass, await start_linux_flow(hass))
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "linux"
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, "password": "other"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_confirmation_only_counts_for_the_address_shown(hass, servers) -> None:
    servers["web"] = FakeServer()
    servers["web"].login_password = "other"
    other = servers["db"] = FakeServer()
    result = await accept_host_key(hass, await start_linux_flow(hass))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, "host": "db"}
    )
    assert result["step_id"] == "new_host_key"
    assert result["description_placeholders"]["fingerprint"] == fingerprint(other)
    assert other.logins == 0


async def test_first_host_key_swapped_after_confirmation(hass, servers) -> None:
    fake = servers["web"] = FakeServer()
    result = await start_linux_flow(hass)
    fake.host_key = new_host_key()
    result = await accept_host_key(hass, result)
    assert result["step_id"] == "changed_host_key"
    assert result["description_placeholders"]["fingerprint"] == fingerprint(fake)
    assert fake.logins == 0


async def test_new_server_unreachable(hass, servers) -> None:
    result = await start_linux_flow(hass)
    assert result["step_id"] == "linux"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_sudo_is_checked_with_an_allowed_command(hass, servers) -> None:
    fake = servers["web"] = FakeServer()
    fake.failures["^apt-get --version$"] = (1, "sudo: a password is required")
    result = await accept_host_key(hass, await start_linux_flow(hass))
    assert result["errors"] == {"base": "cannot_connect"}
    assert "sudo" in result["description_placeholders"]["error"]


@pytest.mark.parametrize(
    ("algorithm", "file"),
    [
        ("ssh-ed25519", "ssh_host_ed25519_key.pub"),
        ("ecdsa-sha2-nistp256", "ssh_host_ecdsa_key.pub"),
        ("ssh-rsa", "ssh_host_rsa_key.pub"),
    ],
)
def test_host_key_file(algorithm, file) -> None:
    key = asyncssh.generate_private_key(algorithm)
    assert host_key_file(public_key(key)) == f"/etc/ssh/{file}"


# --- key file ----------------------------------------------------------------


async def test_key_file(hass, servers, tmp_path) -> None:
    servers["web"] = FakeServer()
    key = tmp_path / "id"
    user_input = {**USER_INPUT, "password": "", "private_key_file": str(key)}

    result = await accept_host_key(hass, await start_linux_flow(hass, user_input))
    assert result["errors"] == {"base": "cannot_connect"}
    assert str(key) in result["description_placeholders"]["error"]

    key.write_bytes(asyncssh.generate_private_key("ssh-ed25519").export_private_key())
    both = {**user_input, "private_key": key.read_text()}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], both)
    assert result["errors"] == {"base": "key_and_key_file"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.data["private_key"] == ""
    assert entry.state is ConfigEntryState.LOADED

    # Read again on every connection.
    key.write_text("broken")
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    await coordinator.async_refresh()
    assert not coordinator.last_update_success


async def test_key_file_replaces_stored_key_and_can_be_removed(hass, servers) -> None:
    entry, _ = await setup_server(hass, servers)
    key = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
    hass.config_entries.async_update_entry(entry, data={**entry.data, "private_key": key})
    path = Path(hass.config.path("server_updater_test_key"))
    path.write_text(key)
    try:
        result = await entry.start_reconfigure_flow(hass)
        # Relative paths start at the configuration folder.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], reconfigure_input(private_key_file=path.name)
        )
        await hass.async_block_till_done()
    finally:
        path.unlink()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["private_key_file"] == path.name
    assert entry.data["private_key"] == ""

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input()
    )
    assert result["errors"] == {"base": "auth_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(password="pw")
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert not entry.data["private_key_file"]


# --- existing servers ----------------------------------------------------------


async def test_existing_entry_gets_host_key_pinned_without_reload(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    assert entry.data[CONF_HOST_KEY] == public_key(fake.host_key)
    assert entry.state is ConfigEntryState.LOADED
    # Pinning must not have triggered a reload (only option changes do).
    assert len(fake.commands_matching(r"^cat /etc/os-release$")) == 1


async def test_changed_host_key_starts_reauth_and_requires_confirmation(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    old_key = entry.data[CONF_HOST_KEY]
    fake.host_key = new_host_key()
    fake.login_password = "secret"

    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    flow_id = flows[0]["flow_id"]
    commands_before = len(fake.commands)

    # Credentials are not sent to a server with an unconfirmed host key.
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"username": "ha", "password": "secret", "use_sudo": True}
    )
    assert result["step_id"] == "changed_host_key"
    assert result["description_placeholders"]["fingerprint"] == fingerprint(fake)
    assert len(fake.commands) == commands_before
    assert entry.data[CONF_HOST_KEY] == old_key

    result = await accept_host_key(hass, result)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_HOST_KEY] == public_key(fake.host_key)
    assert entry.data["password"] == "secret"
    assert entry.state is ConfigEntryState.LOADED


async def test_rejected_login_starts_reauth(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    fake.login_password = "new"
    await hass.data[DOMAIN][entry.entry_id]["apt"].async_refresh()
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"username": "ha", "password": "wrong", "use_sudo": True}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"username": "ha", "password": "new", "use_sudo": True}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"


async def test_reconfigure_new_ip_same_server(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "password": "keep-me", "sudo_password": "sudo-pw"}
    )
    servers["10.0.0.5"] = fake

    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    # Secrets are never sent back to the form.
    defaults = {
        str(key): key.default() for key in result["data_schema"].schema if callable(key.default)
    }
    assert defaults["password"] == "" and defaults["sudo_password"] == ""
    assert defaults["host"] == "srv"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(host="10.0.0.5", port=2222, name="Neu")
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "10.0.0.5"
    assert entry.data["port"] == 2222
    assert entry.data["password"] == "keep-me"
    assert entry.data["sudo_password"] == "sudo-pw"
    assert entry.unique_id == "10.0.0.5:2222:ha"
    assert entry.title == "Neu"
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_other_machine_requires_confirmation(hass, servers) -> None:
    entry, _ = await setup_server(hass, servers)
    other = servers["new-host"] = FakeServer()

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(password="pw", host="new-host")
    )
    assert result["step_id"] == "changed_host_key"
    assert other.commands == []
    assert entry.data["host"] == "srv"

    result = await accept_host_key(hass, result)
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "new-host"
    # Entered before the confirmation, not lost by it.
    assert entry.data["password"] == "pw"
    assert entry.data[CONF_HOST_KEY] == public_key(other.host_key)


async def test_reconfigure_rejects_key_swapped_after_confirmation(hass, servers) -> None:
    entry, _ = await setup_server(hass, servers)
    other = servers["new-host"] = FakeServer()
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(password="pw", host="new-host")
    )
    # The key changes again between showing and confirming the fingerprint.
    other.host_key = new_host_key()
    result = await accept_host_key(hass, result)
    assert result["step_id"] == "changed_host_key"
    assert result["description_placeholders"]["fingerprint"] == fingerprint(other)
    assert entry.data["host"] == "srv"


async def test_reconfigure_duplicate_and_unreachable(hass, servers) -> None:
    entry, _ = await setup_server(hass, servers)
    MockConfigEntry(domain=DOMAIN, unique_id="other:22:ha", data={}).add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(password="pw", host="other")
    )
    assert result["errors"] == {"base": "already_configured"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(password="pw", host="nowhere")
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data["host"] == "srv"


async def test_system_without_apt_is_refused(hass, servers) -> None:
    fake = servers["web"] = FakeServer()
    fake.apt = False
    fake.os_release = 'PRETTY_NAME="Fedora Linux 41 (Server Edition)"\nID=fedora\n'
    result = await accept_host_key(hass, await start_linux_flow(hass))
    assert result["errors"] == {"base": "unsupported_system"}
    assert "Fedora Linux 41" in result["description_placeholders"]["error"]
    assert not hass.config_entries.async_entries(DOMAIN)
