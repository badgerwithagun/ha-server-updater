"""SSH client wrapper handling update checks and updates on Linux servers.

Targets Debian, Ubuntu and Proxmox VE, which are all apt-based, so a single
set of commands works across all three.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import asyncssh

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    APT_FETCH_RETRY_DELAY,
    COMMAND_TIMEOUT,
    COMPOSE_CONFIG_FILES_LABEL,
    COMPOSE_LABEL_PREFIX,
    COMPOSE_WORKING_DIR_LABEL,
    CONNECT_TIMEOUT,
    CONTAINER_RESTART_TIMEOUT,
    DOMAIN,
    NEEDRESTART_TIMEOUT,
    REBOOT_TIMEOUT,
    SERVICE_RESTART_EXCLUDE_PATTERNS,
    SERVICE_RESTART_TIMEOUT,
    UPDATE_TIMEOUT,
    UPGRADE_POLL_INTERVAL,
    UPGRADE_RECONNECT_TIMEOUT,
    UPGRADE_UNIT,
    UPGRADE_UNIT_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


# sudoers rules can allow exactly this command: nothing in it varies.
# RemainAfterExit keeps the result until it was read, and KillMode leaves
# daemons alone that package scripts started within the unit. The language is
# fixed because apt's messages are evaluated.
_UPGRADE_UNIT_COMMAND = (
    f"systemd-run --quiet --unit={UPGRADE_UNIT} --property=RemainAfterExit=yes "
    "--property=KillMode=process --setenv=DEBIAN_FRONTEND=noninteractive "
    "--setenv=LC_ALL=C.UTF-8 "
    "/usr/bin/apt-get -y -o Dpkg::Options::=--force-confold dist-upgrade"
)

# States of the upgrade unit.
_UNIT_RUNNING = "running"
_UNIT_DONE = "done"
_UNIT_FAILED = "failed"
_UNIT_NONE = "none"
# The server has no (running) systemd.
_UNIT_UNSUPPORTED = "unsupported"
# No answer, e.g. while systemd or dbus themselves are being upgraded.
_UNIT_UNKNOWN = "unknown"

_SERVICE_RESTART_EXCLUDE_RE = re.compile("|".join(SERVICE_RESTART_EXCLUDE_PATTERNS))


def split_restartable_services(services: list[str]) -> tuple[list[str], list[str]]:
    """Split needrestart's services into (safe to restart, excluded)."""
    safe = [s for s in services if not _SERVICE_RESTART_EXCLUDE_RE.fullmatch(s)]
    excluded = [s for s in services if _SERVICE_RESTART_EXCLUDE_RE.fullmatch(s)]
    return safe, excluded


class ServerUpdaterError(HomeAssistantError):
    """Base error for this integration, with a translated message.

    key is the message's key under "exceptions" in the translations.
    """

    def __init__(self, key: str, **placeholders: object) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={k: str(v) for k, v in placeholders.items()},
        )


class ServerConnectionError(ServerUpdaterError):
    """Raised when the SSH connection cannot be established."""


class ServerAuthError(ServerConnectionError):
    """Raised when the server rejects the login credentials."""


class ServerHostKeyError(ServerConnectionError):
    """Raised when the server's host key doesn't match the pinned one.

    Either the server was reinstalled / its address now points to another
    machine, or someone is intercepting the connection. Credentials are
    never sent in that case: host key verification happens before
    authentication.
    """


class ServerCommandError(ServerUpdaterError):
    """Raised when a remote command fails."""


class ServerUnsupportedError(ServerUpdaterError):
    """Raised when the server has no apt-get, e.g. Fedora, Arch Linux or Alpine."""


def build_command(
    command: str,
    use_sudo: bool,
    sudo_password: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, str | None]:
    """Return (shell command, stdin data) for running command, optionally via sudo.

    Environment variables go before the command as VAR=value. With sudo they
    must come before the command but must not follow "--": sudo-rs (the
    default sudo on newer Ubuntu releases) treats everything after "--" as
    the command and would try to run "VAR=value" itself. Commands passed
    here are built by this module, never raw user input, so leaving out
    "--" doesn't open up option injection.
    """
    assignments = " ".join(
        f"{name}={shlex.quote(value)}" for name, value in (env or {}).items()
    )
    if not use_sudo:
        return (f"{assignments} {command}" if assignments else command), None
    if sudo_password:
        prefix, stdin_data = "sudo -S -p ''", f"{sudo_password}\n"
    else:
        prefix, stdin_data = "sudo -n", None
    if assignments:
        return f"{prefix} {assignments} {command}", stdin_data
    return f"{prefix} -- {command}", stdin_data


def host_key_fingerprint(host_key: str) -> str:
    """SHA256 fingerprint of an OpenSSH public key, as `ssh-keygen -l` shows it."""
    return asyncssh.import_public_key(host_key).get_fingerprint("sha256")


def host_key_file(host_key: str) -> str:
    """Where a server's OpenSSH usually stores this key."""
    algorithm = host_key.split(" ", 1)[0]
    kind = "ecdsa" if algorithm.startswith("ecdsa-") else algorithm.removeprefix("ssh-")
    return f"/etc/ssh/ssh_host_{kind}_key.pub"


async def async_fetch_host_key(host: str, port: int) -> str:
    """Return the host key a server presents, without authenticating.

    Used to show the user the fingerprint of a new or changed host key so
    they can decide whether to trust it - no credentials are sent.
    """
    try:
        key = await asyncio.wait_for(
            asyncssh.get_server_host_key(host, int(port), config=None),
            timeout=CONNECT_TIMEOUT,
        )
    except asyncio.TimeoutError as err:
        raise ServerConnectionError("connect_timeout", host=host, port=port) from err
    except (asyncssh.Error, OSError) as err:
        raise ServerConnectionError("connect_failed", host=host, error=err) from err
    if key is None:
        raise ServerConnectionError("no_host_key", host=host)
    return key.export_public_key("openssh").decode().strip()


@dataclass
class UpgradablePackage:
    """One package with a pending upgrade, or one Windows update."""

    name: str
    new_version: str | None = None
    current_version: str | None = None
    # Windows only: number of the update's support article, e.g. KB5066782.
    kb: str | None = None


@dataclass
class ProxmoxGuest:
    """A Proxmox VE VM or container."""

    vmid: int
    name: str
    kind: str  # "qemu" or "lxc"
    status: str

    def __str__(self) -> str:
        label = "VM" if self.kind == "qemu" else "CT"
        return f"{label} {self.vmid} ({self.name})"


@dataclass
class UpdateCheckResult:
    """Result of a check for available updates and reboot state."""

    update_count: int
    packages: list[UpgradablePackage] = field(default_factory=list)
    reboot_required: bool = False
    reboot_required_packages: list[str] = field(default_factory=list)
    running_kernel: str | None = None
    newest_kernel: str | None = None
    os_name: str | None = None
    os_version: str | None = None
    # Unix timestamp of the last boot, by Home Assistant's clock.
    boot_time: int | None = None
    # None if needrestart isn't installed.
    services_to_restart: list[str] | None = None
    # Proxmox VE only: guests with "start at boot" that aren't running. None
    # if not a Proxmox VE host, the guest list couldn't be read, or the check
    # was left out (the check during Home Assistant's start).
    autostart_guests_stopped: list[ProxmoxGuest] | None = None
    # OPNsense, Proxmox VE and Windows: os_version after the pending updates; None
    # if only other packages are updated.
    new_os_version: str | None = None
    # OPNsense only: installing the pending updates reboots the firewall.
    update_reboots: bool = False
    # OPNsense only: available new release series (never installed from here).
    major_upgrade: str | None = None

    @property
    def is_proxmox(self) -> bool:
        return bool(self.os_version and self.os_version.startswith("Proxmox VE"))

    @property
    def kernel_reboot_required(self) -> bool:
        """A newer kernel is installed than the one currently running.

        Proxmox VE (and Debian without update-notifier) doesn't create
        /var/run/reboot-required for kernel updates, so this is detected
        separately by comparing `uname -r` with the kernels in /boot.
        """
        return bool(
            self.running_kernel
            and self.newest_kernel
            and self.newest_kernel != self.running_kernel
        )

    @property
    def services_requiring_reboot(self) -> list[str]:
        """Outdated services that are never restarted on their own (dbus, logind, ...).

        Restarting them would end sessions or stop guests/containers, so
        only a reboot of the server brings them up to date.
        """
        return split_restartable_services(self.services_to_restart or [])[1]

    @property
    def any_reboot_required(self) -> bool:
        return (
            self.reboot_required
            or self.kernel_reboot_required
            or bool(self.services_requiring_reboot)
        )


@dataclass
class DockerContainerInfo:
    """A running Docker container and its image's known provenance.

    `labels` holds the image's labels merged with the container's own
    labels (the latter win on conflicts). com.docker.compose.* labels come
    from the container only, and only those Compose set itself.
    """

    id: str
    name: str
    image_ref: str
    image_digest: str | None
    labels: dict[str, str]
    state: str = "running"
    restart_policy: str = "no"


class ServerConnection:
    """Wraps a short-lived SSH connection to a single server."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        private_key_passphrase: str | None = None,
        use_sudo: bool = True,
        sudo_password: str | None = None,
        refresh_apt_cache: bool = True,
        check_guests: bool = True,
        host_key: str | None = None,
        on_host_key_learned: Callable[[str], None] | None = None,
        private_key_file: str | None = None,
        on_upgrade_pending: Callable[[bool], None] | None = None,
    ) -> None:
        """Set up a connection.

        host_key is the server's pinned OpenSSH public key; the connection is
        refused if the server presents a different one. Without a pinned key
        (first contact), any key is accepted and handed to
        on_host_key_learned so it can be pinned from then on.

        private_key_file is read on every connect and takes precedence over
        private_key. on_upgrade_pending is called with True right before
        packages are upgraded and with False once the outcome is known.
        check_guests False leaves out the Proxmox VE check for stopped
        autostart guests, which takes a pvesh call per guest list and per
        stopped guest, about 2 seconds each.
        """
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._private_key = private_key
        self._private_key_file = private_key_file
        self._private_key_passphrase = private_key_passphrase
        self._use_sudo = use_sudo
        self._sudo_password = sudo_password
        self._refresh_apt_cache = refresh_apt_cache
        self._check_guests = check_guests
        self._host_key = host_key
        self._on_host_key_learned = on_host_key_learned
        self._on_upgrade_pending = on_upgrade_pending
        # The host key the server presented on the last connect.
        self.server_host_key: str | None = None
        # sudo refused DEBIAN_FRONTEND=... once; don't try again.
        self._env_rejected = False
        self._conn: asyncssh.SSHClientConnection | None = None

    async def __aenter__(self) -> "ServerConnection":
        await self._connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def _connect(self) -> None:
        client_keys = None
        if private_key := await self._async_load_private_key():
            # Normalize copy-pasted key content: web textareas commonly
            # introduce CRLF line endings or per-line trailing whitespace,
            # both of which make PEM/OpenSSH key parsers fail with an
            # unhelpful "Invalid private key" error.
            normalized_key = "\n".join(
                line.rstrip() for line in private_key.splitlines()
            ).strip()
            try:
                client_keys = [
                    asyncssh.import_private_key(
                        normalized_key, passphrase=self._private_key_passphrase or None
                    )
                ]
            except asyncssh.KeyImportError as err:
                raise ServerConnectionError("invalid_private_key", error=err) from err

        if self._host_key:
            try:
                pinned = asyncssh.import_public_key(self._host_key)
            except (asyncssh.KeyImportError, ValueError) as err:
                raise ServerHostKeyError(
                    "invalid_stored_host_key", host=self._host, error=err
                ) from err
            # Trusted host keys, trusted CA keys, revoked keys.
            known_hosts: object = ([pinned], [], [])
        else:
            known_hosts = None

        try:
            self._conn = await asyncio.wait_for(
                asyncssh.connect(
                    self._host,
                    port=int(self._port),
                    username=self._username,
                    password=self._password or None,
                    client_keys=client_keys,
                    known_hosts=known_hosts,
                    # Only use what's configured in the integration: no
                    # ~/.ssh/config, keys or agent of the Home Assistant host.
                    agent_path=None,
                    config=None,
                ),
                timeout=CONNECT_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise ServerConnectionError(
                "connect_timeout", host=self._host, port=self._port
            ) from err
        except asyncssh.HostKeyNotVerifiable as err:
            raise ServerHostKeyError("host_key_mismatch", host=self._host) from err
        except asyncssh.PermissionDenied as err:
            raise ServerAuthError(
                "login_rejected", host=self._host, username=self._username
            ) from err
        except (asyncssh.Error, OSError) as err:
            raise ServerConnectionError("connect_failed", host=self._host, error=err) from err

        server_key = self._conn.get_server_host_key()
        self.server_host_key = (
            server_key.export_public_key("openssh").decode().strip() if server_key else None
        )
        if not self._host_key and self.server_host_key and self._on_host_key_learned:
            self._on_host_key_learned(self.server_host_key)
        # Reconnecting must reach the same server.
        self._host_key = self._host_key or self.server_host_key

    async def _async_load_private_key(self) -> str | None:
        if not self._private_key_file:
            return self._private_key
        try:
            return await asyncio.to_thread(
                Path(self._private_key_file).read_text, encoding="utf-8"
            )
        except (OSError, ValueError) as err:
            reason = err.strerror if isinstance(err, OSError) else err
            raise ServerConnectionError(
                "key_file_unreadable", path=self._private_key_file, error=reason
            ) from err

    def _drop_connection(self) -> None:
        """Give up a broken connection without waiting for the server."""
        if self._conn is not None:
            self._conn.abort()
            self._conn = None

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            try:
                await self._conn.wait_closed()
            except (asyncssh.Error, OSError):
                pass
            self._conn = None

    async def _run(
        self,
        command: str,
        use_sudo: bool = False,
        timeout: int = COMMAND_TIMEOUT,
        env: dict[str, str] | None = None,
    ) -> asyncssh.SSHCompletedProcess:
        if self._conn is None:
            raise ServerConnectionError("not_connected")

        full_command, stdin_data = build_command(
            command,
            use_sudo=use_sudo and self._use_sudo,
            sudo_password=self._sudo_password,
            env=env,
        )

        try:
            return await asyncio.wait_for(
                self._conn.run(full_command, input=stdin_data, check=False),
                timeout=timeout,
            )
        except asyncio.TimeoutError as err:
            raise ServerCommandError("command_timeout", command=command) from err
        except (asyncssh.Error, OSError) as err:
            raise ServerCommandError("command_failed", command=command, error=err) from err

    async def async_test_connection(self) -> str:
        """Connect and return the remote OS pretty name, validating sudo if configured."""
        os_release = await self._get_os_release()
        await self._async_require_apt(os_release)
        os_name = os_release.get("PRETTY_NAME")

        if self._use_sudo:
            # apt-get rather than e.g. "true", which narrow sudoers rules don't allow.
            result = await self._run("apt-get --version", use_sudo=True)
            if result.exit_status != 0:
                raise ServerConnectionError("sudo_check_failed")

        return os_name

    async def _get_os_release(self) -> dict[str, str]:
        result = await self._run("cat /etc/os-release")
        if result.exit_status != 0:
            return {}
        return _parse_os_release(str(result.stdout or ""))

    async def _get_os_name(self) -> str | None:
        return (await self._get_os_release()).get("PRETTY_NAME")

    async def _async_require_apt(self, os_release: dict[str, str]) -> None:
        """Refuse servers without apt-get, whose updates this can't see.

        Checks for the command instead of the distribution's name, so that
        derivatives such as Raspberry Pi OS, Linux Mint or Armbian work.
        """
        result = await self._run("command -v apt-get >/dev/null && echo yes || echo no")
        if str(result.stdout or "").strip() != "yes":
            raise ServerUnsupportedError(
                "unsupported_system",
                host=self._host,
                system=os_release.get("PRETTY_NAME") or os_release.get("ID") or "?",
            )

    async def _get_os_version(self, os_release: dict[str, str]) -> str | None:
        """Return a human-readable, point-release-precise OS version.

        Proxmox VE reports its own version via pveversion; Debian's point
        release is only in /etc/debian_version; Ubuntu has it in VERSION.
        """
        pve = await self._run("pveversion 2>/dev/null || true")
        match = re.match(r"pve-manager/([^/\s]+)", str(pve.stdout or "").strip())
        if match:
            return f"Proxmox VE {match.group(1)}"

        if os_release.get("ID") == "debian":
            debian = await self._run("cat /etc/debian_version 2>/dev/null || true")
            if version := str(debian.stdout or "").strip():
                return version

        if version := os_release.get("VERSION"):
            return version.split(" (", 1)[0]
        return os_release.get("VERSION_ID")

    async def async_check_updates(self) -> UpdateCheckResult:
        """Check for available package updates and whether a reboot is required."""
        os_release = await self._get_os_release()
        os_version = await self._get_os_version(os_release)

        if self._refresh_apt_cache:
            refresh = await self._run(
                "apt-get update -qq", use_sudo=True, timeout=COMMAND_TIMEOUT
            )
            if refresh.exit_status != 0:
                _LOGGER.warning(
                    "apt-get update on %s failed (exit %s): %s",
                    self._host,
                    refresh.exit_status,
                    str(refresh.stderr).strip(),
                )

        list_result = await self._run("apt list --upgradable")
        if list_result.exit_status != 0:
            # Without this, a server without apt would always seem up to date.
            await self._async_require_apt(os_release)
            raise ServerCommandError(
                "command_failed",
                command="apt list --upgradable",
                error=str(list_result.stderr or "").strip() or f"exit {list_result.exit_status}",
            )
        packages = _parse_upgradable(str(list_result.stdout or ""))

        reboot_result = await self._run(
            "test -f /var/run/reboot-required && echo yes || echo no"
        )
        reboot_required = str(reboot_result.stdout or "").strip() == "yes"

        reboot_packages: list[str] = []
        if reboot_required:
            pkgs_result = await self._run(
                "cat /var/run/reboot-required.pkgs 2>/dev/null || true"
            )
            reboot_packages = [
                line.strip()
                for line in str(pkgs_result.stdout or "").splitlines()
                if line.strip()
            ]

        running_kernel, newest_kernel = await self._get_kernels()
        boot_time = await self._get_boot_time()
        services = await self._get_services_to_restart()
        guests = (
            await self._get_autostart_guests_stopped()
            if self._check_guests and os_version and os_version.startswith("Proxmox VE")
            else None
        )

        return UpdateCheckResult(
            update_count=len(packages),
            packages=packages,
            reboot_required=reboot_required,
            reboot_required_packages=reboot_packages,
            running_kernel=running_kernel,
            newest_kernel=newest_kernel,
            boot_time=boot_time,
            services_to_restart=services,
            autostart_guests_stopped=guests,
            os_name=os_release.get("PRETTY_NAME"),
            os_version=os_version,
            new_os_version=_new_proxmox_version(os_version, packages),
        )

    async def _get_kernels(self) -> tuple[str | None, str | None]:
        """Return the running kernel and the newest installed one of the same flavor."""
        result = await self._run(
            "uname -r && { ls -1 /boot/vmlinuz-* 2>/dev/null || true; }"
        )
        lines = [line.strip() for line in str(result.stdout or "").splitlines() if line.strip()]
        if result.exit_status != 0 or not lines:
            return None, None
        running = lines[0]
        installed = [
            line.removeprefix("/boot/vmlinuz-")
            for line in lines[1:]
            if line.startswith("/boot/vmlinuz-")
        ]
        return running, _newest_kernel(running, installed)

    async def _get_boot_time(self) -> int | None:
        """Return when the server booted, by Home Assistant's clock.

        Derived from the uptime rather than btime in /proc/stat, which in an
        LXC container is that of its host. Going by the own clock makes the
        time comparable to when a reboot was requested, even if the server's
        clock is off or gets adjusted.
        """
        result = await self._run("cat /proc/uptime")
        now = dt_util.utcnow().timestamp()
        try:
            return round(now - float(str(result.stdout or "").split()[0]))
        except (IndexError, ValueError):
            return None

    async def _get_services_to_restart(self) -> list[str] | None:
        """Services running outdated binaries/libraries, as listed by needrestart.

        Returns None if needrestart isn't installed. Needs root to see all
        processes, hence sudo.
        """
        check = await self._run("test -x /usr/sbin/needrestart && echo yes || echo no")
        if str(check.stdout or "").strip() != "yes":
            return None
        result = await self._run(
            "needrestart -b", use_sudo=True, timeout=NEEDRESTART_TIMEOUT
        )
        if result.exit_status != 0:
            _LOGGER.warning(
                "needrestart on %s failed (exit %s): %s",
                self._host,
                result.exit_status,
                str(result.stderr).strip(),
            )
            return []
        return _parse_needrestart(str(result.stdout or ""))

    async def _get_autostart_guests_stopped(self) -> list[ProxmoxGuest] | None:
        """Proxmox VE guests with onboot=1 that aren't running.

        Only stopped guests' configs are fetched, so this stays cheap on hosts
        where everything runs as expected.
        """
        node_result = await self._run("hostname -s")
        node = str(node_result.stdout or "").strip()
        if node_result.exit_status != 0 or not node:
            return None
        node_path = f"/nodes/{shlex.quote(node)}"

        stopped: list[ProxmoxGuest] = []
        for kind in ("qemu", "lxc"):
            guests = await self._pvesh_get(f"{node_path}/{kind}")
            if not isinstance(guests, list):
                return None
            for guest in guests:
                if guest.get("template") or guest.get("status") == "running":
                    continue
                try:
                    vmid = int(guest["vmid"])
                except (KeyError, TypeError, ValueError):
                    continue
                config = await self._pvesh_get(f"{node_path}/{kind}/{vmid}/config")
                if not isinstance(config, dict) or str(config.get("onboot", "0")) != "1":
                    continue
                stopped.append(
                    ProxmoxGuest(
                        vmid=vmid,
                        name=str(guest.get("name") or vmid),
                        kind=kind,
                        status=str(guest.get("status") or "unknown"),
                    )
                )
        return sorted(stopped, key=lambda guest: guest.vmid)

    async def _pvesh_get(self, path: str) -> object | None:
        result = await self._run(
            f"pvesh get {path} --output-format json", use_sudo=True
        )
        if result.exit_status != 0:
            _LOGGER.debug(
                "pvesh get %s on %s failed: %s",
                path,
                self._host,
                str(result.stderr).strip(),
            )
            return None
        try:
            return json.loads(str(result.stdout or "null"))
        except json.JSONDecodeError:
            return None

    async def async_restart_services(self, services: list[str]) -> None:
        """Restart the given systemd services."""
        quoted = " ".join(shlex.quote(service) for service in services)
        result = await self._run(
            f"systemctl restart {quoted}",
            use_sudo=True,
            timeout=SERVICE_RESTART_TIMEOUT,
        )
        if result.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="systemctl restart",
                error=str(result.stderr).strip(),
            )

    async def async_apply_updates(self) -> None:
        """Run apt-get update and a non-interactive dist-upgrade.

        If downloading packages fails (typically a 404 because the mirror's
        package index references files it doesn't serve yet), the package
        lists are refreshed once more, bypassing HTTP caches, and the upgrade
        is retried once - which is what apt itself suggests in that case.
        apt doesn't install anything when a download fails, so the retry is
        safe.
        """
        await self._async_apt_update("apt-get update -qq")

        error = await self._async_dist_upgrade()
        if error is not None and _is_fetch_failure(error):
            _LOGGER.warning(
                "Packages on %s could not be downloaded, refreshing the package "
                "lists and retrying in %s s: %s",
                self._host,
                APT_FETCH_RETRY_DELAY,
                error,
            )
            await asyncio.sleep(APT_FETCH_RETRY_DELAY)
            await self._async_apt_update(
                "apt-get update -qq -o Acquire::http::No-Cache=true"
            )
            error = await self._async_dist_upgrade()
        _raise_upgrade_error(error)

    async def async_finish_upgrade(self) -> None:
        """Wait for an upgrade started over an earlier connection."""
        _raise_upgrade_error(await self._async_follow_upgrade())

    async def _async_apt_update(self, command: str) -> None:
        update = await self._run(command, use_sudo=True, timeout=COMMAND_TIMEOUT)
        if update.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="apt-get update",
                error=str(update.stderr).strip(),
            )

    async def _async_dist_upgrade(self) -> str | None:
        """Upgrade all packages; return the error output if that failed.

        Runs as a systemd unit, so an upgrade isn't cut off halfway if the
        connection drops or Home Assistant restarts. Where that isn't possible
        (no systemd, or sudo doesn't allow it), it runs in the SSH session.
        """
        state = await self._async_upgrade_unit_state()
        if state == _UNIT_RUNNING:
            raise ServerCommandError("upgrade_already_running", host=self._host)
        if state in (_UNIT_DONE, _UNIT_FAILED):
            await self._async_clear_upgrade_unit(state)

        self._set_upgrade_pending(True)
        if state not in (_UNIT_UNSUPPORTED, _UNIT_UNKNOWN):
            if await self._async_start_upgrade_unit():
                return await self._async_follow_upgrade()

        try:
            result = await self._async_dist_upgrade_in_session()
        except ServerCommandError:
            # Nothing left on the server to follow.
            self._set_upgrade_pending(False)
            raise
        self._set_upgrade_pending(False)
        if result.exit_status == 0:
            return None
        return str(result.stderr or "").strip() or f"exit {result.exit_status}"

    def _set_upgrade_pending(self, pending: bool) -> None:
        if self._on_upgrade_pending:
            self._on_upgrade_pending(pending)

    async def _async_upgrade_unit_state(self) -> str:
        result = await self._run(
            f"systemctl show {UPGRADE_UNIT} --property=ActiveState,SubState"
        )
        if result.exit_status != 0:
            unsupported = result.exit_status == 127 or "not been booted" in str(result.stderr)
            return _UNIT_UNSUPPORTED if unsupported else _UNIT_UNKNOWN
        properties = dict(
            line.split("=", 1) for line in str(result.stdout or "").splitlines() if "=" in line
        )
        active, sub = properties.get("ActiveState"), properties.get("SubState")
        if active is None:
            return _UNIT_UNKNOWN
        if active == "active" and sub == "exited":
            return _UNIT_DONE
        return {"failed": _UNIT_FAILED, "inactive": _UNIT_NONE}.get(active, _UNIT_RUNNING)

    async def _async_start_upgrade_unit(self) -> bool:
        """Return False if the server refused to run the upgrade as a unit."""
        try:
            result = await self._run(_UPGRADE_UNIT_COMMAND, use_sudo=True)
        except ServerCommandError as err:
            # It may have been started nevertheless, so never start another one.
            _LOGGER.debug("No answer to starting the upgrade on %s: %s", self._host, err)
            self._drop_connection()
            return True
        if result.exit_status == 0:
            return True
        _LOGGER.info(
            "Can't run the upgrade of %s as a systemd unit (%s), so it depends on the "
            "SSH connection. The README lists the required sudoers rule",
            self._host,
            str(result.stderr or "").strip(),
        )
        return False

    async def _async_follow_upgrade(self) -> str | None:
        """Wait for the upgrade unit; return the end of its log if it failed."""
        loop = asyncio.get_running_loop()
        started = last_answer = loop.time()
        while True:
            try:
                if self._conn is None:
                    await self._connect()
                state = await self._async_upgrade_unit_state()
            except (ServerAuthError, ServerHostKeyError) as err:
                # Retrying could get Home Assistant locked out (e.g. fail2ban).
                raise ServerCommandError("upgrade_connection_lost", host=self._host) from err
            except ServerUpdaterError as err:
                _LOGGER.debug("Connection to %s lost during the upgrade: %s", self._host, err)
                self._drop_connection()
                state = _UNIT_UNKNOWN

            if state not in (_UNIT_RUNNING, _UNIT_UNKNOWN):
                self._set_upgrade_pending(False)
            if state == _UNIT_DONE:
                await self._async_clear_upgrade_unit(state)
                return None
            if state == _UNIT_FAILED:
                error = await self._async_upgrade_log()
                await self._async_clear_upgrade_unit(state)
                return error
            if state in (_UNIT_NONE, _UNIT_UNSUPPORTED):
                raise ServerCommandError("upgrade_interrupted", host=self._host)

            now = loop.time()
            if state != _UNIT_UNKNOWN:
                last_answer = now
            elif now - last_answer >= UPGRADE_RECONNECT_TIMEOUT:
                raise ServerCommandError("upgrade_connection_lost", host=self._host)
            if now - started >= UPGRADE_UNIT_TIMEOUT:
                raise ServerCommandError("upgrade_still_running", host=self._host)
            await asyncio.sleep(UPGRADE_POLL_INTERVAL)

    async def _async_upgrade_log(self) -> str:
        fallback = f"journalctl --unit={UPGRADE_UNIT}"
        try:
            result = await self._run(
                f"{fallback} --lines=20 --output=cat --no-pager", use_sudo=True
            )
        except ServerCommandError:
            return fallback
        return _parse_upgrade_log(str(result.stdout or "")) or fallback

    async def _async_clear_upgrade_unit(self, state: str) -> None:
        """Remove the finished unit, so that the next upgrade can start."""
        action = "reset-failed" if state == _UNIT_FAILED else "stop"
        try:
            result = await self._run(f"systemctl {action} {UPGRADE_UNIT}", use_sudo=True)
        except ServerCommandError as err:
            _LOGGER.debug("Couldn't clean up %s on %s: %s", UPGRADE_UNIT, self._host, err)
            return
        if result.exit_status != 0:
            _LOGGER.warning(
                "Couldn't clean up %s on %s: %s",
                UPGRADE_UNIT,
                self._host,
                str(result.stderr or "").strip(),
            )

    async def _async_dist_upgrade_in_session(self) -> asyncssh.SSHCompletedProcess:
        command = 'apt-get -y -o Dpkg::Options::="--force-confold" dist-upgrade'
        if not self._env_rejected:
            result = await self._run(
                command,
                use_sudo=True,
                timeout=UPDATE_TIMEOUT,
                env={"DEBIAN_FRONTEND": "noninteractive"},
            )
            if result.exit_status == 0 or not _is_env_rejection(str(result.stderr)):
                return result
            # sudo refused to set the variable (restricted sudoers without
            # SETENV, or a sudo that doesn't support VAR=value). Nothing has
            # been run yet; apt also runs non-interactively without it, as
            # there's no terminal and stdin is closed.
            _LOGGER.info(
                "sudo on %s doesn't allow DEBIAN_FRONTEND (%s), continuing without it",
                self._host,
                str(result.stderr).strip(),
            )
            self._env_rejected = True
        return await self._run(command, use_sudo=True, timeout=UPDATE_TIMEOUT)

    async def async_list_docker_containers(self) -> list[DockerContainerInfo] | None:
        """List all Docker containers (incl. stopped ones) and their image provenance.

        Returns None if Docker isn't installed or reachable rather than
        raising, since not every server configured in this integration is
        expected to run Docker. Which stopped containers are tracked is up to
        the caller.
        """
        ps_result = await self._run("docker ps -a --format '{{.ID}}'", use_sudo=True)
        if ps_result.exit_status != 0:
            _LOGGER.debug(
                "docker ps not available on %s (exit %s): %s",
                self._host,
                ps_result.exit_status,
                str(ps_result.stderr).strip(),
            )
            return None

        container_ids = [
            line.strip() for line in str(ps_result.stdout or "").splitlines() if line.strip()
        ]
        if not container_ids:
            return []

        inspect_result = await self._run(
            f"docker inspect {' '.join(shlex.quote(cid) for cid in container_ids)}", use_sudo=True
        )
        try:
            containers_raw = json.loads(str(inspect_result.stdout or "[]"))
        except json.JSONDecodeError as err:
            raise ServerCommandError("docker_inspect_unreadable", error=err) from err

        containers: list[DockerContainerInfo] = []
        image_cache: dict[str, dict] = {}
        for entry in containers_raw:
            image_ref = (entry.get("Config") or {}).get("Image", "")
            if image_ref and image_ref not in image_cache:
                image_cache[image_ref] = await self._async_inspect_docker_image(image_ref)
            info = image_cache.get(image_ref, {})
            # Docker Compose sets its com.docker.compose.* labels on the
            # container, while OCI labels such as
            # org.opencontainers.image.source live on the image. Merge both,
            # with container labels taking precedence. Docker copies an
            # image's labels into the container's own when it creates it, so
            # container labels include inherited image labels.
            container_labels = (entry.get("Config") or {}).get("Labels") or {}
            # Compose labels choose the compose files run with sudo, so an
            # image's author must not set them. Compose writes its own values,
            # which replace inherited ones; a Compose label still equal to the
            # creating image's label was inherited and is dropped. The image is
            # looked up by ID: the tag in Config.Image may now name a newer
            # image. If it can't be read, every Compose label is dropped.
            # "docker compose build" labels images with the project and service
            # too, so those may be equal although Compose set them. It never
            # puts the paths there: if they are the container's own, it was
            # started by Compose and keeps all of its labels.
            image_id = entry.get("Image") or ""
            if image_id and image_id not in image_cache:
                # Usually the tag still names the creating image: reuse it.
                image_cache[image_id] = (
                    info
                    if info.get("id") == image_id
                    else await self._async_inspect_docker_image(image_id)
                )
            creating_image = image_cache.get(image_id) or {}
            creating_labels = creating_image.get("labels") or {}
            started_by_compose = bool(creating_image) and all(
                container_labels.get(key) and container_labels[key] != creating_labels.get(key)
                for key in (COMPOSE_CONFIG_FILES_LABEL, COMPOSE_WORKING_DIR_LABEL)
            )
            labels = {
                key: value
                for key, value in info.get("labels", {}).items()
                if not key.startswith(COMPOSE_LABEL_PREFIX)
            }
            for key, value in container_labels.items():
                if (
                    key.startswith(COMPOSE_LABEL_PREFIX)
                    and not started_by_compose
                    and (not creating_image or creating_labels.get(key) == value)
                ):
                    continue
                labels[key] = value
            containers.append(
                DockerContainerInfo(
                    id=(entry.get("Id") or "")[:12],
                    name=(entry.get("Name") or "").lstrip("/"),
                    image_ref=image_ref,
                    image_digest=info.get("digest"),
                    labels=labels,
                    state=(entry.get("State") or {}).get("Status") or "unknown",
                    restart_policy=(
                        ((entry.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name")
                        or "no"
                    ),
                )
            )
        return containers

    async def _async_inspect_docker_image(self, image_ref: str) -> dict:
        result = await self._run(f"docker image inspect {shlex.quote(image_ref)}", use_sudo=True)
        if result.exit_status != 0:
            return {}
        try:
            images_raw = json.loads(str(result.stdout or "[]"))
        except json.JSONDecodeError:
            return {}
        if not images_raw:
            return {}

        image = images_raw[0]
        repo_digests = image.get("RepoDigests") or []
        digest = (
            repo_digests[0].split("@", 1)[1]
            if repo_digests and "@" in repo_digests[0]
            else None
        )
        return {
            "id": image.get("Id"),
            "digest": digest,
            "labels": (image.get("Config") or {}).get("Labels") or {},
        }

    async def async_check_paths_exist(self, paths: list[str]) -> bool:
        """Check whether all given absolute paths exist on the server."""
        if not paths:
            return False
        # Run all tests in one sudo'ed shell: with a bare "a && b" only the
        # first command would run under sudo.
        check = " && ".join(f"test -f {shlex.quote(path)}" for path in paths)
        result = await self._run(f"sh -c {shlex.quote(check)}", use_sudo=True)
        return result.exit_status == 0

    async def async_apply_compose_update(
        self, config_files: list[str], service: str, working_dir: str | None = None
    ) -> None:
        """Pull and recreate a single Docker Compose service.

        Uses `docker compose` (v2) against the container's own recorded
        compose files/service, so the original volumes/networks/env are
        preserved instead of being reconstructed by hand.
        """
        file_args = " ".join(f"-f {shlex.quote(path)}" for path in config_files)
        project_dir_arg = (
            f"--project-directory {shlex.quote(working_dir)} " if working_dir else ""
        )
        service = shlex.quote(service)

        pull = await self._run(
            f"docker compose {project_dir_arg}{file_args} pull {service}",
            use_sudo=True,
            timeout=UPDATE_TIMEOUT,
        )
        if pull.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="docker compose pull",
                error=str(pull.stderr).strip(),
            )

        up = await self._run(
            f"docker compose {project_dir_arg}{file_args} up -d {service}",
            use_sudo=True,
            timeout=UPDATE_TIMEOUT,
        )
        if up.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="docker compose up",
                error=str(up.stderr).strip(),
            )

    async def async_container_action(self, action: str, name: str) -> None:
        """Run `docker restart|stop|start <name>`."""
        if action not in ("restart", "stop", "start"):
            raise ValueError(f"Unknown container action {action}")
        result = await self._run(
            f"docker {action} {shlex.quote(name)}",
            use_sudo=True,
            timeout=CONTAINER_RESTART_TIMEOUT,
        )
        if result.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command=f"docker {action} {name}",
                error=str(result.stderr).strip(),
            )

    async def async_get_container_states(self) -> dict[str, tuple[str, str]]:
        """Return {name: (state, status text)} for all containers."""
        result = await self._run(
            "docker ps -a --format '{{.Names}}\t{{.State}}\t{{.Status}}'",
            use_sudo=True,
        )
        if result.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="docker ps",
                error=str(result.stderr).strip(),
            )
        states: dict[str, tuple[str, str]] = {}
        for line in str(result.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0]:
                states[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "")
        return states

    async def async_prune_images(self) -> str | None:
        """Remove dangling images (`docker image prune -f`).

        Returns docker's "Total reclaimed space" value, if reported.
        """
        result = await self._run(
            "docker image prune -f", use_sudo=True, timeout=CONTAINER_RESTART_TIMEOUT
        )
        if result.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="docker image prune",
                error=str(result.stderr).strip(),
            )
        match = re.search(r"Total reclaimed space:\s*(\S+)", str(result.stdout or ""))
        return match.group(1) if match else None

    async def async_reboot(self) -> None:
        """Reboot the remote server. The connection is expected to drop."""
        try:
            await self._run("reboot", use_sudo=True, timeout=REBOOT_TIMEOUT)
        except (ServerCommandError, asyncssh.Error, ConnectionResetError, OSError):
            # The SSH session is torn down by the reboot itself, which
            # commonly surfaces as a connection error rather than a
            # clean command result. This is the expected outcome.
            _LOGGER.debug(
                "Connection to %s dropped after the reboot command (expected)", self._host
            )


_UPGRADABLE_RE = re.compile(
    r"^(?P<name>[^/\s]+)/\S+\s+(?P<new>\S+)\s+\S+"
    r"(?:\s+\[upgradable from: (?P<current>[^\]]+)\])?"
)


def _parse_upgradable(output: str) -> list[UpgradablePackage]:
    """Parse `apt list --upgradable` output.

    Lines look like:
    openssl/stable-security 3.0.15-1~deb12u1 amd64 [upgradable from: 3.0.14-1~deb12u2]
    """
    packages: list[UpgradablePackage] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("Listing...") or "/" not in line:
            continue
        match = _UPGRADABLE_RE.match(line)
        if match:
            packages.append(
                UpgradablePackage(
                    name=match.group("name"),
                    new_version=match.group("new"),
                    current_version=match.group("current"),
                )
            )
        else:
            packages.append(UpgradablePackage(name=line.split("/", 1)[0].strip()))
    return packages


def _new_proxmox_version(
    os_version: str | None, packages: list[UpgradablePackage]
) -> str | None:
    """Proxmox VE's version is that of pve-manager, as shown by pveversion."""
    if not os_version or not os_version.startswith("Proxmox VE"):
        return None
    for package in packages:
        if package.name == "pve-manager" and package.new_version:
            return f"Proxmox VE {package.new_version}"
    return None


def _parse_needrestart(output: str) -> list[str]:
    """Parse `needrestart -b` output (lines like `NEEDRESTART-SVC: ssh.service`)."""
    services = []
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "NEEDRESTART-SVC" and value.strip():
            services.append(value.strip())
    return sorted(set(services))


def _kernel_flavor(release: str) -> str:
    """Return the flavor of a kernel release, e.g. "pve" for "6.8.12-4-pve".

    That is what remains without the leading version parts, whose number
    depends on the distribution: "6.12.41+deb13-cloud-amd64" (Debian 13),
    "6.5.0-0.deb12.4-amd64" (backports), "6.6.51+rpt-rpi-v8" (Raspberry Pi).
    Empty for self-built kernels without a suffix.
    """
    parts = release.split("-")
    while parts and re.match(r"\d|rc\d", parts[0]):
        parts.pop(0)
    return "-".join(parts)


def _version_key(release: str) -> list[tuple[int, int, str]]:
    """Natural sort key, comparable to `sort -V` for kernel release strings."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.findall(r"\d+|\D+", release)
    ]


def _newest_kernel(running: str, installed: list[str]) -> str:
    """Return the newest installed kernel of the running kernel's flavor.

    Only kernels of the same flavor are compared, so e.g. an additionally
    installed -cloud-amd64 kernel doesn't count as an update for -amd64.
    """
    flavor = _kernel_flavor(running)
    candidates = [k for k in installed if _kernel_flavor(k) == flavor]
    return max([running, *candidates], key=_version_key)


def _raise_upgrade_error(error: str | None) -> None:
    if error is None:
        return
    if _is_fetch_failure(error):
        raise ServerCommandError("package_download_failed", error=error)
    raise ServerCommandError("command_failed", command="apt-get dist-upgrade", error=error)


def _parse_upgrade_log(output: str) -> str:
    """Return what the last run of the upgrade unit wrote to the journal."""
    lines: list[str] = []
    for line in output.split("\n"):
        # Only the final state of dpkg's progress indicator.
        line = line.rstrip("\r").rsplit("\r", 1)[-1]
        # systemd's own messages; older versions name the command, not the unit.
        if re.match(rf"Started .*({re.escape(UPGRADE_UNIT)}|dist-upgrade)", line):
            lines = []
        elif line.strip() and not line.startswith(f"{UPGRADE_UNIT}: "):
            lines.append(line)
    return "\n".join(lines).strip()


def _is_env_rejection(stderr: str) -> bool:
    """Whether sudo refused a VAR=value assignment instead of running the command."""
    # Classic sudo: "sorry, you are not allowed to set the following
    # environment variables: DEBIAN_FRONTEND"; sudo-rs with "--":
    # "DEBIAN_FRONTEND=noninteractive: command not found".
    return "DEBIAN_FRONTEND" in stderr and bool(
        re.search(r"not allowed|not permitted|command not found|environment", stderr, re.I)
    )


def _is_fetch_failure(stderr: str) -> bool:
    """Return True if apt failed because package files couldn't be downloaded."""
    return "Unable to fetch some archives" in stderr or "Failed to fetch" in stderr


def _parse_os_release(output: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in output.splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"')
    return values
