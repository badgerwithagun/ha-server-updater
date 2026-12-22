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

from .const import (
    APT_FETCH_RETRY_DELAY,
    COMMAND_TIMEOUT,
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


# Must match the sudoers entry in the READMEs. RemainAfterExit keeps a
# successful unit around so its result can be read. KillMode as in Debian's own
# apt-daily-upgrade.service: don't kill what package scripts started.
_UPGRADE_COMMAND = (
    f"systemd-run --quiet --unit={UPGRADE_UNIT} --property=RemainAfterExit=yes "
    "--property=KillMode=process --setenv=DEBIAN_FRONTEND=noninteractive "
    "apt-get -y -o Dpkg::Options::=--force-confold dist-upgrade"
)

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


async def async_fetch_host_key(host: str, port: int) -> str:
    """Return the host key a server presents, without authenticating.

    Used to show the user the fingerprint of a changed host key so they can
    decide whether to trust it - no credentials are sent.
    """
    try:
        key = await asyncio.wait_for(
            asyncssh.get_server_host_key(host, int(port)), timeout=CONNECT_TIMEOUT
        )
    except asyncio.TimeoutError as err:
        raise ServerConnectionError("connect_timeout", host=host, port=port) from err
    except (asyncssh.Error, OSError) as err:
        raise ServerConnectionError("connect_failed", host=host, error=err) from err
    if key is None:
        raise ServerConnectionError("no_host_key", host=host)
    return key.export_public_key("openssh").decode().strip()


@dataclass
class UpgradeResult:
    """Outcome of a dist-upgrade."""

    exit_status: int
    stderr: str = ""


@dataclass
class UpgradablePackage:
    """One package with a pending upgrade, as reported by apt."""

    name: str
    new_version: str | None = None
    current_version: str | None = None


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
    # Unix timestamp of the last boot, may vary by a second or two between checks.
    boot_time: int | None = None
    # None if needrestart isn't installed.
    services_to_restart: list[str] | None = None
    # Proxmox VE only: guests with "start at boot" that aren't running. None
    # if not a Proxmox VE host or the guest list couldn't be read.
    autostart_guests_stopped: list[ProxmoxGuest] | None = None
    # An upgrade started earlier is running, or its result wasn't read yet.
    upgrade_pending: bool = False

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
    labels (the latter win on conflicts).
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
        private_key_file: str | None = None,
        private_key_passphrase: str | None = None,
        use_sudo: bool = True,
        sudo_password: str | None = None,
        refresh_apt_cache: bool = True,
        host_key: str | None = None,
        on_host_key_learned: Callable[[str], None] | None = None,
    ) -> None:
        """Set up a connection.

        host_key is the server's pinned OpenSSH public key; the connection is
        refused if the server presents a different one. Without a pinned key
        (first contact), any key is accepted and handed to
        on_host_key_learned so it can be pinned from then on.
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
        self._host_key = host_key
        self._on_host_key_learned = on_host_key_learned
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
        private_key = self._private_key
        if self._private_key_file:
            try:
                private_key = await asyncio.to_thread(
                    Path(self._private_key_file).read_text, encoding="utf-8"
                )
            except (OSError, ValueError) as err:
                raise ServerConnectionError(
                    "key_file_unreadable",
                    path=self._private_key_file,
                    error=getattr(err, "strerror", None) or type(err).__name__,
                ) from err
        if private_key:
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

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            try:
                await self._conn.wait_closed()
            except (asyncssh.Error, OSError):
                pass
            self._conn = None

    def _abort(self) -> None:
        """Drop a broken connection without waiting for the server."""
        if self._conn is not None:
            self._conn.abort()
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
        except asyncssh.Error as err:
            raise ServerCommandError("command_failed", command=command, error=err) from err

    async def async_test_connection(self) -> str:
        """Connect and return the remote OS pretty name, validating sudo if configured."""
        os_name = await self._get_os_name()

        if self._use_sudo:
            # Harmless, and allowed by sudo rules that only permit apt-get.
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
            if os_version and os_version.startswith("Proxmox VE")
            else None
        )

        return UpdateCheckResult(
            upgrade_pending=await self._async_upgrade_pending(),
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
        """Return the last boot time, for containers the container's own.

        btime in /proc/stat would be the host's boot time in an LXC container.
        """
        result = await self._run("cat /proc/uptime && date +%s")
        try:
            uptime, _idle, now = str(result.stdout or "").split()
            return round(int(now) - float(uptime))
        except ValueError:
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

        upgrade = await self._async_dist_upgrade()
        if upgrade.exit_status != 0 and _is_fetch_failure(str(upgrade.stderr)):
            _LOGGER.warning(
                "Packages on %s could not be downloaded, refreshing the package "
                "lists and retrying in %s s: %s",
                self._host,
                APT_FETCH_RETRY_DELAY,
                str(upgrade.stderr).strip(),
            )
            await asyncio.sleep(APT_FETCH_RETRY_DELAY)
            await self._async_apt_update(
                "apt-get update -qq -o Acquire::http::No-Cache=true"
            )
            upgrade = await self._async_dist_upgrade()

        if upgrade.exit_status != 0:
            stderr = str(upgrade.stderr).strip()
            if _is_fetch_failure(stderr):
                raise ServerCommandError("package_download_failed", error=stderr)
            raise ServerCommandError(
                "command_failed", command="apt-get dist-upgrade", error=stderr
            )

    async def _async_apt_update(self, command: str) -> None:
        update = await self._run(command, use_sudo=True, timeout=COMMAND_TIMEOUT)
        if update.exit_status != 0:
            raise ServerCommandError(
                "command_failed",
                command="apt-get update",
                error=str(update.stderr).strip(),
            )

    async def _async_dist_upgrade(self) -> UpgradeResult | asyncssh.SSHCompletedProcess:
        """Run the upgrade as a systemd unit, so it survives a lost connection."""
        try:
            state = await self._async_upgrade_state()
        except ServerCommandError:
            state = None
        if state != "running":
            await self._async_clear_upgrade(state)
            try:
                start = await self._run(_UPGRADE_COMMAND, use_sudo=True)
            except ServerCommandError as err:
                # The unit may have been started before the connection was lost.
                _LOGGER.info("Starting the upgrade on %s: %s", self._host, err)
            else:
                if start.exit_status != 0:
                    _LOGGER.info(
                        "Can't run the upgrade on %s with systemd-run (%s), running it "
                        "in the SSH session",
                        self._host,
                        str(start.stderr).strip(),
                    )
                    return await self._async_dist_upgrade_in_session()
        return await self.async_finish_upgrade()

    async def async_finish_upgrade(self) -> UpgradeResult:
        """Wait for the upgrade unit, reconnecting as needed, and return its result."""
        now = asyncio.get_running_loop().time
        started = now()
        unreachable_since: float | None = None
        while True:
            try:
                if self._conn is None:
                    await self._connect()
                state = await self._async_upgrade_state()
            except ServerUpdaterError as err:
                # Expected while the upgrade restarts the network, sshd or systemd.
                if unreachable_since is None:
                    unreachable_since = now()
                    _LOGGER.info("Lost contact with %s during its upgrade: %s", self._host, err)
                elif now() - unreachable_since > UPGRADE_RECONNECT_TIMEOUT:
                    raise
                self._abort()
            else:
                unreachable_since = None
                if state != "running":
                    break
                if now() - started > UPGRADE_UNIT_TIMEOUT:
                    raise ServerCommandError("upgrade_still_running", server=self._host)
            await asyncio.sleep(UPGRADE_POLL_INTERVAL)

        if state is None:
            raise ServerCommandError("upgrade_interrupted", server=self._host)
        output = ""
        if state == "failed":
            try:
                log = await self._run(
                    f"journalctl --unit={UPGRADE_UNIT} --lines=20 --output=cat --no-pager",
                    use_sudo=True,
                )
                output = str(log.stdout or "").strip()
            except ServerCommandError as err:
                _LOGGER.warning("Couldn't read the upgrade log on %s: %s", self._host, err)
        await self._async_clear_upgrade(state)
        return UpgradeResult(1 if state == "failed" else 0, output)

    async def _async_upgrade_state(self) -> str | None:
        """Return "running", "done" or "failed", or None without an upgrade unit."""
        result = await self._run(
            f"systemctl show {UPGRADE_UNIT} --property=ActiveState,SubState"
        )
        if result.exit_status != 0:
            raise ServerCommandError(
                "command_failed", command="systemctl show", error=str(result.stderr).strip()
            )
        values = _parse_os_release(str(result.stdout or ""))
        match values.get("ActiveState"), values.get("SubState"):
            case "active", "exited":
                return "done"
            case "failed", _:
                return "failed"
            case ("inactive" | None), _:
                return None
        return "running"

    async def _async_upgrade_pending(self) -> bool:
        try:
            return await self._async_upgrade_state() is not None
        except ServerCommandError:
            return False  # no systemd

    async def _async_clear_upgrade(self, state: str | None) -> None:
        """Remove a finished unit, whose name would block the next upgrade."""
        if state is None:
            return
        action = "reset-failed" if state == "failed" else "stop"
        try:
            await self._run(f"systemctl {action} {UPGRADE_UNIT}", use_sudo=True)
        except ServerCommandError as err:
            _LOGGER.debug("systemctl %s on %s: %s", action, self._host, err)

    async def _async_dist_upgrade_in_session(self) -> asyncssh.SSHCompletedProcess:
        """Run the upgrade in the SSH session, for servers without systemd-run."""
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
            # container, not on the image, while OCI labels such as
            # org.opencontainers.image.source live on the image. Merge both,
            # with container labels taking precedence.
            labels = {
                **info.get("labels", {}),
                **((entry.get("Config") or {}).get("Labels") or {}),
            }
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
        return {"digest": digest, "labels": (image.get("Config") or {}).get("Labels") or {}}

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


def _parse_needrestart(output: str) -> list[str]:
    """Parse `needrestart -b` output (lines like `NEEDRESTART-SVC: ssh.service`)."""
    services = []
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "NEEDRESTART-SVC" and value.strip():
            services.append(value.strip())
    return sorted(set(services))


# Version, then a build number (-25, -0.deb11.13) or a vendor suffix (+deb13, +rpt).
_KERNEL_FLAVOR_RE = re.compile(r"^\d+(?:\.\d+)*(?:-\d[\w.]*|\+\w+)-(?P<flavor>.+)$")


def _kernel_flavor(release: str) -> str | None:
    """Return the flavor of a kernel release, e.g. "pve" for "6.8.12-4-pve"."""
    match = _KERNEL_FLAVOR_RE.match(release)
    return match.group("flavor") if match else None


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
    Raspberry Pi OS installs kernels for several board generations at once.
    """
    flavor = _kernel_flavor(running)
    if flavor is None:
        return running  # can't tell which of the installed kernels it would boot
    candidates = [k for k in installed if _kernel_flavor(k) == flavor]
    return max([running, *candidates], key=_version_key)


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
