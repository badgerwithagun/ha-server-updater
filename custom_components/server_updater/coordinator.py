"""DataUpdateCoordinator for the Server Updater integration."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from homeassistant.exceptions import ConfigEntryAuthFailed

from .const import (
    BOOT_TIME_TOLERANCE,
    CONF_HOST_KEY,
    CONF_PENDING_UPGRADE,
    CONF_PRIVATE_KEY,
    CONF_PRIVATE_KEY_FILE,
    CONF_PRIVATE_KEY_PASSPHRASE,
    CONF_REFRESH_APT_CACHE,
    CONF_SUDO_PASSWORD,
    CONF_SYSTEM,
    CONF_USE_SUDO,
    DEFAULT_REFRESH_APT_CACHE,
    DEFAULT_USE_SUDO,
    DOMAIN,
    MAX_REBOOT_PACKAGES_IN_ISSUE,
    REBOOT_REFRESH_DELAY,
    REBOOT_RETRY_INTERVAL,
    REBOOT_WATCH_TIMEOUT,
    SYSTEM_OPNSENSE,
    SYSTEM_WINDOWS,
    UPGRADE_UNIT_TIMEOUT,
    WINDOWS_REBOOT_WATCH_TIMEOUT,
)
from .opnsense import OPNsenseConnection
from .reporting import async_report
from .ssh_client import (
    ServerAuthError,
    ServerConnection,
    ServerHostKeyError,
    ServerUnsupportedError,
    ServerUpdaterError,
    UpdateCheckResult,
    split_restartable_services,
)
from .texts import async_text
from .windows import WindowsConnection

_LOGGER = logging.getLogger(__name__)

Connection = ServerConnection | OPNsenseConnection | WindowsConnection


def _translation(err: ServerUpdaterError) -> dict[str, Any]:
    """Arguments for raising another Home Assistant error with err's message."""
    return {
        "translation_domain": err.translation_domain,
        "translation_key": err.translation_key,
        "translation_placeholders": err.translation_placeholders,
    }


def key_file_path(hass: HomeAssistant, data: Mapping[str, Any]) -> str | None:
    """Path of the configured key file; relative ones start at the config folder."""
    path = data.get(CONF_PRIVATE_KEY_FILE)
    return hass.config.path(path) if path else None


class ServerUpdaterCoordinator(DataUpdateCoordinator[UpdateCheckResult]):
    """Coordinates polling a single server for update / reboot state."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, update_interval: timedelta
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=update_interval,
        )
        self.entry = entry
        self.busy = False
        # True from a reboot command until the server is confirmed back (or
        # the reboot watch gave up).
        self.rebooting = False
        self.reboot_issue_placeholders: dict[str, str] = {}
        # Entries with an upgrade being followed; outlives reloads of the entry.
        self._upgrading: set[str] = hass.data.setdefault(f"{DOMAIN}_upgrading", set())
        self._cancel_delayed_refresh: Callable[[], None] | None = None
        self._reboot_requested: datetime | None = None
        self._reboot_deadline: datetime | None = None
        # Set for the check during setup, so that apt-get update and the
        # Proxmox VE guest check don't hold up Home Assistant's start; a full
        # check follows once it has started.
        self.quick_check = False
        entry.async_on_unload(self._async_cancel_delayed_refresh)

    @property
    def is_opnsense(self) -> bool:
        return self.entry.data.get(CONF_SYSTEM) == SYSTEM_OPNSENSE

    @property
    def is_windows(self) -> bool:
        return self.entry.data.get(CONF_SYSTEM) == SYSTEM_WINDOWS

    @property
    def is_linux(self) -> bool:
        return not self.is_opnsense and not self.is_windows

    def build_connection(
        self, on_upgrade_pending: Callable[[bool], None] | None = None
    ) -> Connection:
        data = self.entry.data
        if self.is_opnsense:
            return OPNsenseConnection.from_data(self.hass, data)
        if self.is_windows:
            return WindowsConnection(self.hass, data, on_upgrade_pending)
        return ServerConnection(
            host=data[CONF_HOST],
            port=data.get(CONF_PORT, 22),
            username=data[CONF_USERNAME],
            password=data.get(CONF_PASSWORD),
            private_key=data.get(CONF_PRIVATE_KEY),
            private_key_passphrase=data.get(CONF_PRIVATE_KEY_PASSPHRASE),
            use_sudo=data.get(CONF_USE_SUDO, DEFAULT_USE_SUDO),
            sudo_password=data.get(CONF_SUDO_PASSWORD),
            refresh_apt_cache=not self.quick_check
            and self.entry.options.get(CONF_REFRESH_APT_CACHE, DEFAULT_REFRESH_APT_CACHE),
            check_guests=not self.quick_check,
            host_key=data.get(CONF_HOST_KEY),
            on_host_key_learned=self._async_pin_host_key,
            private_key_file=key_file_path(self.hass, data),
            on_upgrade_pending=on_upgrade_pending,
        )

    def _async_pin_host_key(self, host_key: str) -> None:
        """Pin the host key seen on first contact (entries from before 0.7.0)."""
        if self.entry.data.get(CONF_HOST_KEY):
            return
        _LOGGER.info("The host key of %s is checked from now on", self.entry.title)
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_HOST_KEY: host_key}
        )

    async def _async_update_data(self) -> UpdateCheckResult:
        if not self.is_linux and self.busy and self.data is not None:
            # OPNsense and Windows run one update operation at a time, so a check
            # can't run during an update; it follows once that is finished.
            return self.data
        try:
            async with self.build_connection() as conn:
                result = await conn.async_check_updates()
        except (ServerAuthError, ServerHostKeyError) as err:
            if self.is_windows and self.rebooting:
                # Logging in fails until the domain can be reached again.
                raise UpdateFailed(**_translation(err)) from err
            # Starts the reauthentication flow (Settings > Devices & services).
            raise ConfigEntryAuthFailed(**_translation(err)) from err
        except ServerUnsupportedError as err:
            self._async_create_unsupported_issue(err)
            raise UpdateFailed(**_translation(err)) from err
        except ServerUpdaterError as err:
            raise UpdateFailed(**_translation(err)) from err
        ir.async_delete_issue(self.hass, DOMAIN, self.unsupported_issue_id)
        self._async_steady_boot_time(result)
        self._async_update_reboot_issue(result)
        if self._pending_upgrade and self.entry.entry_id not in self._upgrading:
            # Home Assistant was restarted or lost the connection during an
            # upgrade. Ends with the entry; the next check then starts over.
            self.entry.async_create_background_task(
                self.hass, self._async_finish_upgrade(), f"{self.name}_finish_upgrade"
            )
        return result

    def _async_steady_boot_time(self, result: UpdateCheckResult) -> None:
        """Keep the known boot time unless the server really was restarted."""
        known = self.data.boot_time if self.data else None
        if known is None or result.boot_time is None or self.rebooting:
            return
        if abs(result.boot_time - known) <= BOOT_TIME_TOLERANCE:
            result.boot_time = known

    @property
    def _pending_upgrade(self) -> dict[str, Any] | None:
        return self.entry.data.get(CONF_PENDING_UPGRADE)

    def _async_set_pending_upgrade(self, pending: dict[str, Any] | None) -> None:
        if self.hass.config_entries.async_get_entry(self.entry.entry_id) is None:
            # The server was removed meanwhile.
            return
        data = {k: v for k, v in self.entry.data.items() if k != CONF_PENDING_UPGRADE}
        if pending is not None:
            data[CONF_PENDING_UPGRADE] = pending
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    @property
    def reboot_issue_id(self) -> str:
        return f"reboot_required_{self.entry.entry_id}"

    @property
    def unsupported_issue_id(self) -> str:
        return f"unsupported_system_{self.entry.entry_id}"

    def _async_create_unsupported_issue(self, err: ServerUnsupportedError) -> None:
        """Explain under Settings > Repairs why the server has no data.

        Happens when a server was reinstalled with a system without apt, since
        adding one is refused.
        """
        placeholders = err.translation_placeholders or {}
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.unsupported_issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="unsupported_system",
            translation_placeholders={
                "name": self.entry.title,
                "system": placeholders.get("system", "?"),
            },
        )

    def _async_update_reboot_issue(self, result: UpdateCheckResult) -> None:
        """Show a pending reboot under Settings > Repairs, alongside other system notices.

        The issue is fixable: its repair flow reboots the server (see repairs.py).
        """
        if not result.any_reboot_required:
            ir.async_delete_issue(self.hass, DOMAIN, self.reboot_issue_id)
            return

        reasons = []
        if self.is_windows:
            reasons.append(async_text(self.hass, "reboot_reason_windows"))
        if result.kernel_reboot_required:
            reasons.append(
                async_text(
                    self.hass,
                    "reboot_reason_kernel",
                    newest=result.newest_kernel,
                    running=result.running_kernel,
                )
            )
        packages = result.reboot_required_packages
        if packages:
            package_text = ", ".join(packages[:MAX_REBOOT_PACKAGES_IN_ISSUE])
            if len(packages) > MAX_REBOOT_PACKAGES_IN_ISSUE:
                package_text += f" (+{len(packages) - MAX_REBOOT_PACKAGES_IN_ISSUE})"
            reasons.append(
                async_text(self.hass, "reboot_reason_packages", packages=package_text)
            )
        if services := result.services_requiring_reboot:
            reasons.append(
                async_text(
                    self.hass, "reboot_reason_services", services=", ".join(services)
                )
            )

        self.reboot_issue_placeholders = {
            "name": self.entry.title,
            "reason": "; ".join(reasons) or "-",
        }
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.reboot_issue_id,
            data={"entry_id": self.entry.entry_id},
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="reboot_required",
            translation_placeholders=self.reboot_issue_placeholders,
        )

    @asynccontextmanager
    async def _async_busy(self) -> AsyncIterator[None]:
        """Mark the server busy for one operation; refuse overlapping ones."""
        if self.busy:
            raise ServerUpdaterError("server_busy", server=self.entry.title)
        self.busy = True
        self.async_update_listeners()
        try:
            yield
        finally:
            self.busy = False
            self.async_update_listeners()

    async def async_apply_updates(self, reboot: bool) -> None:
        """Apply updates and optionally reboot, then refresh state."""
        package_count = self.data.update_count if self.data else None

        def _async_upgrade_pending(pending: bool) -> None:
            self._async_set_pending_upgrade(
                {
                    "started": dt_util.utcnow().timestamp(),
                    "packages": package_count,
                    "reboot": reboot,
                }
                if pending
                else None
            )

        await self._async_upgrade(
            self.build_connection(_async_upgrade_pending),
            # OPNsense returns whether it reboots, which it does by itself.
            lambda conn: conn.async_apply_updates(),
            reboot,
            package_count,
        )

    async def _async_finish_upgrade(self) -> None:
        """Follow an upgrade whose outcome Home Assistant missed so far."""
        pending = self._pending_upgrade
        if pending is None:
            return
        _LOGGER.info("Checking the outcome of the last upgrade of %s", self.entry.title)
        started = dt_util.utc_from_timestamp(pending["started"])
        # Don't surprise with a reboot that was requested long ago.
        recent = dt_util.utcnow() - started < timedelta(seconds=UPGRADE_UNIT_TIMEOUT)
        try:
            await self._async_upgrade(
                self.build_connection(lambda _: self._async_set_pending_upgrade(None)),
                lambda conn: conn.async_finish_upgrade(),
                pending["reboot"] and recent,
                pending["packages"],
            )
        except ServerUpdaterError:
            # Already logged and reported.
            pass

    async def _async_upgrade(
        self,
        connection: Connection,
        run: Callable[[Any], Awaitable[bool | None]],
        reboot: bool,
        package_count: int | None,
    ) -> None:
        async with self._async_busy():
            self._upgrading.add(self.entry.entry_id)
            try:
                async with connection as conn:
                    rebooting = bool(await run(conn))
                    self._reboot_requested = dt_util.utcnow()
                    if reboot and not rebooting:
                        await conn.async_reboot()
                        rebooting = True
            except ServerUpdaterError as err:
                _LOGGER.error("Update of %s failed: %s", self.entry.title, err)
                async_report(self.hass, self.entry, "update", err)
                raise
            finally:
                self._upgrading.discard(self.entry.entry_id)

        async_report(self.hass, self.entry, "update", packages=package_count)
        if rebooting:
            self._async_start_reboot_watch()
        else:
            await self.async_request_refresh()

    async def async_reboot(self) -> None:
        """Reboot the server without installing updates first."""
        async with self._async_busy():
            try:
                async with self.build_connection() as conn:
                    self._reboot_requested = dt_util.utcnow()
                    await conn.async_reboot()
            except ServerUpdaterError as err:
                _LOGGER.error("Reboot of %s failed: %s", self.entry.title, err)
                async_report(self.hass, self.entry, "reboot", err)
                raise

        _LOGGER.info("Reboot of %s triggered", self.entry.title)
        self._async_start_reboot_watch()

    async def async_restart_services(self) -> list[str]:
        """Restart the services needrestart reports, except excluded ones.

        Returns the restarted services.
        """
        services = self.data.services_to_restart if self.data else None
        if not services:
            raise ServerUpdaterError("no_services_to_restart", server=self.entry.title)
        safe, excluded = split_restartable_services(services)
        if not safe:
            raise ServerUpdaterError(
                "only_excluded_services", services=", ".join(excluded)
            )

        async with self._async_busy():
            try:
                async with self.build_connection() as conn:
                    await conn.async_restart_services(safe)
            except ServerUpdaterError as err:
                _LOGGER.error(
                    "Restarting services on %s failed: %s", self.entry.title, err
                )
                async_report(self.hass, self.entry, "services_restart", err)
                raise

        async_report(
            self.hass, self.entry, "services_restart", services=safe, excluded=excluded
        )
        await self.async_refresh()
        return safe

    def _async_start_reboot_watch(self) -> None:
        """Watch for the server to come back after a reboot command.

        Re-checks after REBOOT_REFRESH_DELAY (refreshing right away would hit
        the shutting-down server), then every REBOOT_RETRY_INTERVAL until the
        server is reachable, was booted since and - on Proxmox VE - all
        autostart guests run again, or the timeout has passed.
        """
        timeout = WINDOWS_REBOOT_WATCH_TIMEOUT if self.is_windows else REBOOT_WATCH_TIMEOUT
        self._reboot_deadline = dt_util.utcnow() + timedelta(seconds=timeout)
        self.rebooting = True
        self.async_update_listeners()
        self._async_schedule_reboot_check(REBOOT_REFRESH_DELAY)

    def _async_schedule_reboot_check(self, delay: float) -> None:
        self._async_cancel_delayed_refresh()

        async def _async_check(_now: datetime) -> None:
            self._cancel_delayed_refresh = None
            await self._async_check_reboot()

        self._cancel_delayed_refresh = async_call_later(self.hass, delay, _async_check)

    async def _async_check_reboot(self) -> None:
        await self.async_refresh()
        problem = self.reboot_problem()
        if problem is not None and self._reboot_deadline and dt_util.utcnow() < self._reboot_deadline:
            self._async_schedule_reboot_check(REBOOT_RETRY_INTERVAL)
            return

        self.rebooting = False
        self._reboot_deadline = None
        self.async_update_listeners()
        if problem is None:
            _LOGGER.info("%s is ready again after the reboot", self.entry.title)
        else:
            _LOGGER.error("Reboot of %s: %s", self.entry.title, problem)
        async_report(self.hass, self.entry, "reboot", problem)

    def reboot_problem(self) -> ServerUpdaterError | None:
        """Why the server isn't (yet) back after a reboot, or None if it is."""
        if not self.last_update_success or self.data is None:
            return ServerUpdaterError("unreachable_after_reboot")
        boot_time = self.data.boot_time
        if (
            boot_time is not None
            and self._reboot_requested is not None
            and boot_time <= self._reboot_requested.timestamp()
        ):
            return ServerUpdaterError("boot_time_unchanged")
        if self.data.autostart_guests_stopped:
            guests = ", ".join(str(guest) for guest in self.data.autostart_guests_stopped)
            return ServerUpdaterError("guests_not_running", guests=guests)
        return None

    def _async_cancel_delayed_refresh(self) -> None:
        if self._cancel_delayed_refresh is not None:
            self._cancel_delayed_refresh()
            self._cancel_delayed_refresh = None
