"""Update entities for a server's system packages and its Docker containers.

The system package entity is fixed per server. Container entities are
created and removed dynamically as the container coordinator's inventory
changes (on the initial scan and whenever the "rescan containers" button
runs) rather than being fixed at platform setup time.
"""
from __future__ import annotations

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ATTR_MAJOR_UPGRADE, DOMAIN
from .coordinator import ServerUpdaterCoordinator
from .docker_coordinator import ContainerCoordinator
from .entity import (
    ContainerEntity,
    ServerUpdaterEntity,
    async_track_container_entities,
    container_device_id,
)
from .ssh_client import UpdateCheckResult
from .texts import async_text

# HA truncates release_summary at 255 characters.
MAX_RELEASE_SUMMARY = 255

ATTR_IMAGE = "image"
ATTR_COMPOSE_SERVICE = "compose_service"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the system package entity and container update entities for a server."""
    system: ServerUpdaterCoordinator = hass.data[DOMAIN][entry.entry_id]["apt"]
    if system.is_opnsense:
        async_add_entities([OPNsenseUpdateEntity(system)])
        return
    if system.is_windows:
        async_add_entities([WindowsUpdateEntity(system)])
        return
    async_add_entities([SystemUpdateEntity(system)])

    coordinator: ContainerCoordinator = hass.data[DOMAIN][entry.entry_id]["docker"]
    async_track_container_entities(
        hass,
        entry,
        coordinator,
        "update",
        lambda: coordinator.tracked_names,
        lambda name: container_device_id(entry, name),
        lambda name: ContainerUpdateEntity(coordinator, entry, name),
        async_add_entities,
    )


class SystemUpdateEntity(ServerUpdaterEntity, UpdateEntity):
    """Pending apt package upgrades of the server itself.

    The installed version is the OS release (e.g. "12.7" or "Proxmox VE
    9.0.10"). If the updates include a new release of Proxmox VE or OPNsense,
    that is the latest version. Otherwise there is no single new version, so it
    is the installed one plus the number of pending packages. That way the
    entity is "on" exactly while upgrades are pending.
    """

    _attr_translation_key = "system"
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, coordinator: ServerUpdaterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_system_update"

    @property
    def _data(self) -> UpdateCheckResult | None:
        return self.coordinator.data

    @property
    def title(self) -> str | None:
        data = self._data
        return data.os_name if data else None

    @property
    def installed_version(self) -> str | None:
        data = self._data
        if data is None:
            return None
        return data.os_version or async_text(self.hass, "version_unknown")

    @property
    def latest_version(self) -> str | None:
        data = self._data
        installed = self.installed_version
        if data is None or installed is None:
            return None
        if data.update_count == 0:
            return installed
        if data.new_os_version and data.new_os_version != installed:
            return data.new_os_version
        return self._version_with_count(installed, data.update_count)

    def _version_with_count(self, version: str, count: int) -> str:
        key = "version_one_package" if count == 1 else "version_packages"
        return async_text(self.hass, key, version=version, count=count)

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Any other version is a pending update.

        Home Assistant's comparison ignores the hotfix number of OPNsense, so
        26.1.11_10 wouldn't count as newer than 26.1.11_2.
        """
        return latest_version != installed_version

    @property
    def release_summary(self) -> str | None:
        data = self._data
        if data is None or data.update_count == 0:
            return None
        summary = ", ".join(pkg.kb or pkg.name for pkg in data.packages)
        if len(summary) > MAX_RELEASE_SUMMARY:
            summary = summary[: MAX_RELEASE_SUMMARY - 1].rsplit(", ", 1)[0] + " …"
        return summary

    @property
    def in_progress(self) -> bool:
        return self.coordinator.busy

    async def async_release_notes(self) -> str | None:
        data = self._data
        if data is None or data.update_count == 0:
            return None
        rows = [
            f"| {pkg.name} | {pkg.current_version or '?'} | {pkg.new_version or '?'} |"
            for pkg in data.packages
        ]
        return "\n".join(
            [
                async_text(self.hass, "release_notes_title", count=data.update_count),
                "",
                async_text(self.hass, "release_notes_header"),
                "|---|---|---|",
                *rows,
            ]
        )

    async def async_install(self, version: str | None, backup: bool, **kwargs) -> None:
        """Install the pending updates (without reboot)."""
        await self.coordinator.async_apply_updates(reboot=False)


class OPNsenseUpdateEntity(SystemUpdateEntity):
    """Pending updates of an OPNsense firewall within its release series."""

    _attr_translation_key = "firmware"

    @property
    def release_summary(self) -> str | None:
        summary = super().release_summary
        if summary is None or not self._data.update_reboots:
            return summary
        return async_text(self.hass, "opnsense_reboots")

    @property
    def in_progress(self) -> bool:
        return self.coordinator.busy or self.coordinator.rebooting

    @property
    def extra_state_attributes(self) -> dict:
        data = self._data
        return {ATTR_MAJOR_UPGRADE: data.major_upgrade if data else None}

    async def async_release_notes(self) -> str | None:
        notes = await super().async_release_notes()
        if notes is None or not self._data.update_reboots:
            return notes
        return f"{async_text(self.hass, 'opnsense_reboot_warning')}\n\n{notes}"


class WindowsUpdateEntity(SystemUpdateEntity):
    """Pending Windows updates; the versions are builds of Windows."""

    _attr_translation_key = "windows"

    def _version_with_count(self, version: str, count: int) -> str:
        key = "version_one_update" if count == 1 else "version_updates"
        return async_text(self.hass, key, version=version, count=count)

    async def async_release_notes(self) -> str | None:
        data = self._data
        if data is None or data.update_count == 0:
            return None
        return "\n".join(
            f"- [{pkg.name}](https://support.microsoft.com/help/{pkg.kb.removeprefix('KB')})"
            if pkg.kb
            else f"- {pkg.name}"
            for pkg in data.packages
        )


class ContainerUpdateEntity(ContainerEntity, UpdateEntity):
    """Represents one Docker container's image update status."""

    _attr_name = None

    def __init__(
        self, coordinator: ContainerCoordinator, entry: ConfigEntry, name: str
    ) -> None:
        super().__init__(coordinator, entry, name)
        self._attr_unique_id = container_device_id(entry, name)

    @property
    def available(self) -> bool:
        status = self._status
        return super().available and status is not None and status.checkable

    @property
    def title(self) -> str | None:
        status = self._status
        return status.container.image_ref if status else None

    @property
    def installed_version(self) -> str | None:
        status = self._status
        if status is None or not status.container.image_digest:
            return None
        return _short_digest(status.container.image_digest)

    @property
    def latest_version(self) -> str | None:
        status = self._status
        if status is None:
            return None
        if status.update_available is False:
            return self.installed_version
        return _short_digest(status.latest_digest) if status.latest_digest else None

    @property
    def release_url(self) -> str | None:
        status = self._status
        if status is None:
            return None
        return status.container.labels.get("org.opencontainers.image.source")

    @property
    def in_progress(self) -> bool:
        status = self._status
        return status is not None and status.installing

    @property
    def supported_features(self) -> UpdateEntityFeature:
        status = self._status
        if status is not None and status.compose_installable:
            return UpdateEntityFeature.INSTALL
        return UpdateEntityFeature(0)

    @property
    def extra_state_attributes(self) -> dict:
        status = self._status
        if status is None:
            return {}
        return {
            ATTR_IMAGE: status.container.image_ref,
            ATTR_COMPOSE_SERVICE: status.compose_service,
        }

    async def async_install(self, version: str | None, backup: bool, **kwargs) -> None:
        """Pull and recreate this container via its Docker Compose service."""
        await self.coordinator.async_install_update(self._container_name)


def _short_digest(digest: str) -> str:
    prefix = "sha256:"
    if digest.startswith(prefix):
        digest = digest[len(prefix) :]
    return digest[:12]
