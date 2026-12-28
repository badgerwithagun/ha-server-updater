"""Which entities a server gets depending on what is installed on it."""
from __future__ import annotations

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.server_updater.const import DOMAIN

from .conftest import setup_server
from .fake_server import FakeContainer, FakeGuest, FakeServer


async def test_plain_debian(hass, servers) -> None:
    await setup_server(hass, servers)
    ids = set(hass.states.async_entity_ids())
    assert {
        "update.srv_system_packages",
        "binary_sensor.srv_reboot_required",
        "binary_sensor.srv_reachable",
        "sensor.srv_last_boot",
        "button.srv_update",
        "button.srv_update_and_reboot",
        "button.srv_reboot",
        "button.srv_rescan_containers",
        "button.srv_prune_unused_images",
    } <= ids
    # Optional features stay hidden when not applicable.
    assert "sensor.srv_services_to_restart" not in ids
    assert "button.srv_restart_services" not in ids
    assert "binary_sensor.srv_autostart_guests_stopped" not in ids
    # No docker: pruning is not possible.
    assert hass.states.get("button.srv_prune_unused_images").state == STATE_UNAVAILABLE
    assert hass.states.get("binary_sensor.srv_reachable").state == STATE_ON
    assert hass.states.get("binary_sensor.srv_reboot_required").state == STATE_OFF
    assert hass.states.get("sensor.srv_last_boot").state == "2023-11-14T22:13:20+00:00"
    assert hass.services.has_service(DOMAIN, "run_maintenance")


async def test_proxmox_with_needrestart_and_docker(hass, servers, registry) -> None:
    fake = FakeServer(proxmox=True)
    fake.needrestart = ["ssh.service", "docker.service"]
    fake.guests = [FakeGuest(101, "dns", status="stopped")]
    fake.docker = True
    fake.containers = [
        FakeContainer("caddy", "caddy:2"),
        FakeContainer("local", "myapp:latest", digest=None),
    ]
    registry["caddy:2"] = "sha256:" + "a" * 64
    await setup_server(hass, servers, host="pve", fake=fake)

    services = hass.states.get("sensor.pve_services_to_restart")
    assert services.state == "2"
    assert services.attributes["services"] == ["ssh.service"]
    assert services.attributes["excluded_services"] == ["docker.service"]

    guests = hass.states.get("binary_sensor.pve_autostart_guests_stopped")
    assert guests.state == STATE_ON
    assert guests.attributes["guests"] == ["VM 101 (dns)"]

    # Restart button and run switch for every container; update entity only
    # for the one whose image can be checked against a registry.
    assert hass.states.get("button.caddy_restart") is not None
    assert hass.states.get("button.local_restart") is not None
    assert hass.states.get("switch.caddy_running").state == STATE_ON
    assert hass.states.get("update.caddy") is not None
    assert hass.states.get("update.local") is None
    assert hass.states.get("button.pve_prune_unused_images").state != STATE_UNAVAILABLE


async def test_options_flow_has_notify_option(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "notify_on_failure" in result["data_schema"].schema
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval_minutes": 60, "refresh_apt_cache": True, "notify_on_failure": False},
    )
    await hass.async_block_till_done()
    assert entry.options["notify_on_failure"] is False
    # Reloaded by the options flow itself, no update listener (deprecated
    # together with reconfigure/reauth reloads).
    assert not entry.update_listeners
    assert len(fake.commands_matching(r"^cat /etc/os-release$")) == 2


async def test_unload_cleans_up(hass, servers) -> None:
    fake = FakeServer()
    fake.reboot_required_file = True
    entry, _ = await setup_server(hass, servers, fake=fake)
    from homeassistant.helpers import issue_registry as ir

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reboot_required_{entry.entry_id}")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reboot_required_{entry.entry_id}") is None


async def test_needrestart_entities_appear_once_installed(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    assert hass.states.get("sensor.srv_services_to_restart") is None

    fake.needrestart = ["cron.service"]
    await hass.data[DOMAIN][entry.entry_id]["apt"].async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.srv_services_to_restart").state == "1"
    assert hass.states.get("button.srv_restart_services").state != STATE_UNAVAILABLE
    # Added once only, also across further refreshes.
    await hass.data[DOMAIN][entry.entry_id]["apt"].async_refresh()
    await hass.async_block_till_done()
    assert len(hass.states.async_entity_ids("sensor")) == 2


async def test_proxmox_latest_version(hass, servers) -> None:
    """The new Proxmox VE version if pve-manager is updated, else a package count."""
    fake = FakeServer(proxmox=True)
    fake.add_upgrade("openssl")
    entry, _ = await setup_server(hass, servers, host="pve", fake=fake)

    def state():
        return hass.states.get("update.pve_system_packages")

    assert state().attributes["installed_version"] == "Proxmox VE 9.0.10"
    assert state().attributes["latest_version"] == "Proxmox VE 9.0.10 (+1 package)"
    assert state().state == STATE_ON

    fake.add_upgrade("pve-manager", "9.0.10", "9.0.11")
    await hass.data[DOMAIN][entry.entry_id]["apt"].async_refresh()
    await hass.async_block_till_done()
    assert state().attributes["latest_version"] == "Proxmox VE 9.0.11"
    assert state().state == STATE_ON


async def test_startup_leaves_slow_parts_to_the_background(hass, servers) -> None:
    """While Home Assistant starts, setup skips apt-get update and the Docker scan."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    fake = FakeServer()
    fake.add_upgrade("openssl")
    fake.docker = True
    fake.containers = [FakeContainer("caddy", "caddy:2")]
    servers["srv"] = fake
    hass.set_state(CoreState.starting)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="srv",
        data={"host": "srv", "port": 22, "username": "ha", "use_sudo": True},
        unique_id="srv:22:ha",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # The first check ran without apt-get update; its data is there already.
    assert not fake.commands_matching(r"^apt-get update")
    assert hass.states.get("update.srv_system_packages").state == STATE_ON

    # The Docker scan runs in the background.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("button.caddy_restart") is not None

    # Once Home Assistant has started, a full check follows, with apt-get update.
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(fake.commands_matching(r"^apt-get update -qq$")) == 1
    assert len(fake.commands_matching(r"^apt list --upgradable$")) == 2


async def test_startup_leaves_proxmox_guest_check_to_the_full_check(hass, servers) -> None:
    """While Home Assistant starts, setup skips the pvesh guest check, even with apt-get update off."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_UNKNOWN
    from homeassistant.core import CoreState

    fake = FakeServer(proxmox=True)
    fake.guests = [FakeGuest(101, "dns", status="stopped")]
    servers["srv"] = fake
    hass.set_state(CoreState.starting)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="srv",
        data={"host": "srv", "port": 22, "username": "ha", "use_sudo": True},
        options={"refresh_apt_cache": False},
        unique_id="srv:22:ha",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not fake.commands_matching(r"pvesh")
    sensor = "binary_sensor.srv_autostart_guests_stopped"
    assert hass.states.get(sensor).state == STATE_UNKNOWN

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fake.commands_matching(r"pvesh get /nodes/pve1/qemu ")
    assert hass.states.get(sensor).state == STATE_ON
    assert not fake.commands_matching(r"^apt-get update")


async def test_entry_loaded_later_checks_fully_during_setup(hass, servers) -> None:
    fake = FakeServer()
    fake.docker = True
    fake.containers = [FakeContainer("caddy", "caddy:2")]
    await setup_server(hass, servers, fake=fake)
    # Home Assistant is running, so nothing waits for setup: as before.
    assert len(fake.commands_matching(r"^apt-get update -qq$")) == 1
    assert hass.states.get("button.caddy_restart") is not None


async def test_server_without_apt_raises_a_repair_issue(hass, servers) -> None:
    from homeassistant.helpers import issue_registry as ir

    entry, fake = await setup_server(hass, servers)
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    issue_id = f"unsupported_system_{entry.entry_id}"

    # Reinstalled with a system without apt: no longer "up to date".
    fake.apt = False
    fake.os_release = 'PRETTY_NAME="Arch Linux"\nID=arch\n'
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert hass.states.get("update.srv_system_packages").state == STATE_UNAVAILABLE
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue.translation_placeholders == {"name": "srv", "system": "Arch Linux"}

    fake.apt = True
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_failing_apt_list_is_an_error(hass, servers) -> None:
    entry, fake = await setup_server(hass, servers)
    coordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    fake.failures["^apt list --upgradable$"] = (100, "E: The package lists are damaged")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert "damaged" in str(coordinator.last_exception)
