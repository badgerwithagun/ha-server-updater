"""Minimal OPNsense client: check for firmware updates and install them.

Talks to the firewall's own firmware API (the one its web interface uses)
instead of SSH, so an API key limited to the "System: Firmware" privilege is
enough. Offers the same check/apply methods as ServerConnection, so the
coordinator can use either.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import aiohttp
from yarl import URL

from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_PORT, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_API_SECRET, DEFAULT_OPNSENSE_PORT, UPDATE_TIMEOUT
from .ssh_client import (
    ServerAuthError,
    ServerCommandError,
    ServerConnectionError,
    UpdateCheckResult,
    UpgradablePackage,
)

REQUEST_TIMEOUT = 30
# The firewall itself aborts waiting for a check after 120 s.
CHECK_TIMEOUT = 150
# How long to wait for another firmware operation (e.g. a check started in
# the web interface) to finish.
READY_TIMEOUT = 180
# An update has to show up in the firmware log within this time.
START_TIMEOUT = 60
# The web interface restarts during an update; being unreachable for longer
# than this means the firewall is rebooting.
OFFLINE_TIMEOUT = 90
POLL_INTERVAL = 3

_PARTIAL_FAILURE = "Partial update failure detected"


class OPNsenseConnection:
    """Firmware API of a single OPNsense firewall."""

    def __init__(
        self, session: aiohttp.ClientSession, host: str, port: int, api_key: str, api_secret: str
    ) -> None:
        self._session = session
        self._host = host
        self._port = int(port)
        self._auth = aiohttp.BasicAuth(api_key, api_secret)

    @classmethod
    def from_data(cls, hass: HomeAssistant, data: Mapping[str, Any]) -> OPNsenseConnection:
        """Create a connection from config entry data."""
        return cls(
            async_get_clientsession(hass, verify_ssl=data.get(CONF_VERIFY_SSL, True)),
            data[CONF_HOST],
            data.get(CONF_PORT, DEFAULT_OPNSENSE_PORT),
            data[CONF_API_KEY],
            data[CONF_API_SECRET],
        )

    async def __aenter__(self) -> OPNsenseConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Nothing to close: the HTTP session is shared by Home Assistant."""

    async def _request(
        self, method: str, action: str, timeout: int = REQUEST_TIMEOUT
    ) -> dict[str, Any]:
        try:
            url = URL.build(
                scheme="https",
                host=self._host,
                port=self._port,
                path=f"/api/core/firmware/{action}",
            )
            async with self._session.request(
                method,
                url,
                auth=self._auth,
                json={} if method == "POST" else None,
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as response:
                if response.status == 401:
                    raise ServerAuthError("opnsense_key_rejected", host=self._host)
                if response.status == 403:
                    raise ServerAuthError("opnsense_privilege_missing", host=self._host)
                if response.status != 200:
                    raise ServerConnectionError(
                        "opnsense_http_status", host=self._host, status=response.status
                    )
                payload = await response.json(content_type=None)
        except aiohttp.ClientConnectorCertificateError as err:
            raise ServerConnectionError(
                "opnsense_certificate_untrusted", host=self._host
            ) from err
        except TimeoutError as err:
            raise ServerConnectionError(
                "connect_timeout", host=self._host, port=self._port
            ) from err
        except (aiohttp.ClientError, ValueError) as err:
            raise ServerConnectionError("connect_failed", host=self._host, error=err) from err
        if not isinstance(payload, dict):
            raise ServerConnectionError("opnsense_no_firmware_info", host=self._host)
        return payload

    async def async_test_connection(self) -> None:
        """Validate address, credentials and privilege without starting a check."""
        status = await self._request("GET", "status")
        if not isinstance(status.get("product"), dict):
            raise ServerConnectionError("opnsense_no_firmware_info", host=self._host)

    async def async_check_updates(self) -> UpdateCheckResult:
        """Let the firewall check its mirror and return the result."""
        status = await self._request("POST", "status", timeout=CHECK_TIMEOUT)
        if not _has_check_result(status):
            # The check took too long for one request, or another firmware
            # operation is running.
            await self._async_wait_ready()
            status = await self._request("GET", "status")
        # Without a result OPNsense also answers "none", the same as for "no
        # updates" - never report that as being up to date.
        if not _has_check_result(status) or status.get("status") not in (
            "none",
            "update",
            "upgrade",
        ):
            raise ServerCommandError(
                "opnsense_check_failed", error=status.get("status_msg") or "?"
            )
        return _parse_status(status)

    async def _async_wait_ready(self) -> None:
        """Wait until no firmware operation is running."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_TIMEOUT
        while (await self._request("GET", "running")).get("status") != "ready":
            if loop.time() >= deadline:
                raise ServerCommandError("server_busy", server=self._host)
            await asyncio.sleep(POLL_INTERVAL)

    async def async_apply_updates(self) -> bool:
        """Install pending updates within the current release series.

        Returns True if the firewall reboots: OPNsense does so by itself
        after updating its base system or kernel.
        """
        await self._async_wait_ready()
        # Until the update has started, the status still is that of the
        # previous operation, including its "done".
        previous_log = (await self._request("GET", "upgradestatus")).get("log")
        await self._request("POST", "update")

        loop = asyncio.get_running_loop()
        start = loop.time()
        started = False
        offline_since: float | None = None
        while loop.time() - start < UPDATE_TIMEOUT:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                progress = await self._request("GET", "upgradestatus")
            except ServerAuthError:
                raise
            except ServerConnectionError:
                if offline_since is None:
                    offline_since = loop.time()
                if loop.time() - offline_since < OFFLINE_TIMEOUT:
                    continue
                if started:
                    return True
                raise
            was_offline, offline_since = offline_since is not None, None
            log = progress.get("log")

            if not started:
                if log and log != previous_log:
                    started = True
                elif loop.time() - start >= START_TIMEOUT:
                    raise ServerCommandError("opnsense_update_not_started", host=self._host)
                else:
                    continue
            if not log:
                # The log is in /tmp, which is emptied on boot.
                if was_offline:
                    return True
                continue
            if _PARTIAL_FAILURE in log:
                raise ServerCommandError("opnsense_update_incomplete", log=_log_tail(log))
            if progress.get("status") == "reboot":
                return True
            if progress.get("status") == "done":
                return False
        raise ServerCommandError("opnsense_update_timeout", host=self._host)


def _has_check_result(status: dict[str, Any]) -> bool:
    product = status.get("product")
    return isinstance(product, dict) and bool(product.get("product_check"))


def _parse_status(status: dict[str, Any]) -> UpdateCheckResult:
    product = status["product"]
    # PHP encodes an empty map as a list.
    raw = status.get("all_packages") or {}
    packages = [
        UpgradablePackage(
            name=str(pkg.get("name")),
            new_version=pkg.get("new"),
            current_version=pkg.get("old"),
        )
        for pkg in (raw.values() if isinstance(raw, dict) else raw)
    ]
    # OPNsense's version is that of its core package. The target differs from
    # the installed one while changing the release type (e.g. to development).
    core_names = (status.get("product_target"), status.get("product_id"), "opnsense")
    new_versions = {pkg.name: pkg.new_version for pkg in packages}
    new_os_version = next(
        (new_versions[name] for name in core_names if name in new_versions), None
    )
    return UpdateCheckResult(
        new_os_version=new_os_version,
        update_count=len(packages),
        packages=packages,
        os_name=product.get("product_name") or "OPNsense",
        os_version=status.get("product_version") or product.get("product_version"),
        update_reboots=bool(packages) and str(status.get("needs_reboot")) == "1",
        major_upgrade=(
            status.get("upgrade_major_version") or None if status.get("upgrade_sets") else None
        ),
    )


def _log_tail(log: str, lines: int = 8) -> str:
    return "\n".join(
        [line for line in log.splitlines() if line.strip() and "***" not in line][-lines:]
    )
