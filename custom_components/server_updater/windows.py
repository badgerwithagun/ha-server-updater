"""Windows Server over WinRM: check for updates, install them and reboot.

Uses the Windows Update Agent, so the server gets its updates from wherever it
is configured to (Microsoft or a WSUS). Offers the same methods as
ServerConnection, so the coordinator can use either.

Windows refuses to download or install updates in a remote session. The
installation therefore is a scheduled task running as SYSTEM, which also makes
it independent of the connection. It leaves its outcome in the registry, in a
key only administrators can write to.
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping
import json
import logging
import re
import time
from typing import Any

from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant

from .const import CONNECT_TIMEOUT, DEFAULT_WINRM_PORT, UPGRADE_RECONNECT_TIMEOUT
from .ssh_client import (
    ServerAuthError,
    ServerCommandError,
    ServerConnectionError,
    ServerUpdaterError,
    UpdateCheckResult,
    UpgradablePackage,
)

_LOGGER = logging.getLogger(__name__)

COMMAND_TIMEOUT = 120
# Searching takes minutes if the server hasn't done so for a while.
SEARCH_TIMEOUT = 900
INSTALL_POLL_INTERVAL = 15
# The scheduled task has to be running within this time.
START_TIMEOUT = 60
# Cumulative updates can take hours on older servers.
INSTALL_TIMEOUT_HOURS = 4

TASK_NAME = "HA Server Updater"
REGISTRY_KEY = r"HKLM:\SOFTWARE\HA Server Updater"

# Windows' error code for "access denied" as a WS-Management fault.
_FAULT_ACCESS_DENIED = 5
# "The WSMan service could not launch a host process": happens now and then,
# e.g. right after another session. No script has been run then.
_FAULT_HOST_PROCESS = 0x80040154
_HOST_PROCESS_RETRY_DELAYS = (2, 5, 10)

_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Get-ErrorText($record) {
    $exception = $record.Exception.GetBaseException()
    '0x{0:X8}: {1}' -f $exception.HResult, $exception.Message
}
"""

# Left out: drivers, optional updates (including previews), upgrades to another
# Windows version, updates that ask questions, and Defender's signatures, which
# Windows keeps current by itself several times a day. An installed update that
# only waits for a reboot isn't pending any more either.
_FIND_UPDATES = r"""
function Find-PendingUpdates($session) {
    $excluded = '3689bdc8-b205-4af4-8d4a-a63924c5e9d5', 'e0789628-ce08-4437-be74-2495b842f43b'
    $search = $session.CreateUpdateSearcher().Search("IsInstalled=0 and IsHidden=0 and Type='Software'")
    $found = @(foreach ($update in $search.Updates) {
        $categories = @(foreach ($category in $update.Categories) { $category.CategoryID })
        if ($update.BrowseOnly -or $update.RebootRequired) { continue }
        if ($update.InstallationBehavior.CanRequestUserInput) { continue }
        if ($categories | Where-Object { $excluded -contains $_ }) { continue }
        $update
    })
    # 2 = succeeded, 3 = succeeded with errors: some update source may not have
    # answered, so finding nothing doesn't mean being up to date.
    if ($search.ResultCode -ne 2 -and -not ($search.ResultCode -eq 3 -and $found.Count)) {
        throw "Windows Update search ended with result code $($search.ResultCode)"
    }
    $found
}
"""

_SYSTEM_INFO = r"""
function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    ([Security.Principal.WindowsPrincipal]$identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Test-RebootRequired {
    $base = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion'
    if (Test-Path "$base\WindowsUpdate\Auto Update\RebootRequired") { return $true }
    if (Test-Path "$base\Component Based Servicing\RebootPending") { return $true }
    try { [bool](New-Object -ComObject Microsoft.Update.SystemInfo).RebootRequired } catch { $false }
}
"""

_TEST_SCRIPT = (
    _PRELUDE
    + _SYSTEM_INFO
    + r"""
$answer = @{ admin = Test-Administrator }
if ($answer.admin) {
    try { [void](New-Object -ComObject Microsoft.Update.Session).CreateUpdateSearcher() }
    catch { $answer.error = Get-ErrorText $_ }
}
ConvertTo-Json $answer -Compress
"""
)

_CHECK_SCRIPT = (
    _PRELUDE
    + _SYSTEM_INFO
    + _FIND_UPDATES
    + r"""
$answer = @{ admin = Test-Administrator }
if ($answer.admin) {
    try {
        $session = New-Object -ComObject Microsoft.Update.Session
        $answer.updates = @(foreach ($update in @(Find-PendingUpdates $session)) {
            @{ title = $update.Title; kb = @(foreach ($id in $update.KBArticleIDs) { $id }) }
        })
        $version = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
        $os = Get-CimInstance Win32_OperatingSystem
        $answer.name = $os.Caption
        $answer.build = '{0}.{1}' -f $version.CurrentBuildNumber, $version.UBR
        $answer.uptime = [int64]($os.LocalDateTime - $os.LastBootUpTime).TotalSeconds
        $answer.reboot = Test-RebootRequired
    } catch { $answer.error = Get-ErrorText $_ }
}
ConvertTo-Json $answer -Compress -Depth 5
"""
)

# Runs on the server as the scheduled task.
_INSTALL_SCRIPT = (
    _PRELUDE
    + _FIND_UPDATES
    + r"""
$status = @{ state = 'running' }
function Save-Status {
    Set-ItemProperty '%KEY%' Status (ConvertTo-Json $status -Compress -Depth 4)
}
try {
    Save-Status
    $session = New-Object -ComObject Microsoft.Update.Session
    $session.ClientApplicationID = '%TASK%'
    $pending = @(Find-PendingUpdates $session)
    # 2 = has to be installed on its own; the others follow next time.
    $exclusive = @($pending | Where-Object { $_.InstallationBehavior.Impact -eq 2 })
    if ($exclusive.Count) { $pending = @($exclusive[0]) }

    $failed = @()
    if ($pending.Count) {
        $installer = $session.CreateUpdateInstaller()
        if ($installer.RebootRequiredBeforeInstallation) {
            $status.reboot_first = $true
            throw 'A reboot is required before installing updates'
        }
        $downloads = New-Object -ComObject Microsoft.Update.UpdateColl
        foreach ($update in $pending) {
            if (-not $update.EulaAccepted) { $update.AcceptEula() }
            [void]$downloads.Add($update)
        }
        $downloader = $session.CreateUpdateDownloader()
        $downloader.Updates = $downloads
        $result = $downloader.Download()

        $ready = New-Object -ComObject Microsoft.Update.UpdateColl
        for ($i = 0; $i -lt $downloads.Count; $i++) {
            $update = $downloads.Item($i)
            if ($update.IsDownloaded) { [void]$ready.Add($update); continue }
            $failed += '{0} (0x{1:X8})' -f $update.Title, $result.GetUpdateResult($i).HResult
        }
        if ($ready.Count) {
            $installer.Updates = $ready
            $installer.ForceQuiet = $true
            $result = $installer.Install()
            for ($i = 0; $i -lt $ready.Count; $i++) {
                $single = $result.GetUpdateResult($i)
                if ($single.ResultCode -eq 2) { continue }
                $failed += '{0} (0x{1:X8})' -f $ready.Item($i).Title, $single.HResult
            }
        }
    }
    $status.failed = $failed
} catch {
    $status.error = Get-ErrorText $_
} finally {
    $status.state = 'done'
    Save-Status
    Unregister-ScheduledTask -TaskName '%TASK%' -Confirm:$false
}
"""
).replace("%KEY%", REGISTRY_KEY).replace("%TASK%", TASK_NAME)

# By default, tasks don't run on battery, which is what a server with a UPS
# looks like during a power failure.
_START_SCRIPT = (
    r"""
param($Task, $Key, $Install, $Hours)
"""
    + _PRELUDE
    + r"""
$answer = @{}
try {
    $existing = Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
    if ($existing -and 'Running', 'Queued' -contains [string]$existing.State) {
        $answer.busy = $true
    } else {
        if (-not (Test-Path $Key)) { [void](New-Item $Key -Force) }
        Set-ItemProperty $Key Status '{"state":"starting"}'
        $definition = @{
            Action = New-ScheduledTaskAction `
                -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
                -Argument "-NoProfile -NonInteractive -EncodedCommand $Install"
            Principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' `
                -LogonType ServiceAccount -RunLevel Highest
            Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
                -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours $Hours)
            Description = 'Installs Windows updates requested by Home Assistant (Server Updater)'
        }
        [void](Register-ScheduledTask -TaskName $Task @definition -Force)
        Start-ScheduledTask -TaskName $Task
    }
} catch { $answer.error = Get-ErrorText $_ }
ConvertTo-Json $answer -Compress
"""
)

# The task's state is read first: if it ends in between, its outcome is there.
_STATUS_SCRIPT = (
    r"""
param($Task, $Key)
"""
    + _PRELUDE
    + r"""
$existing = Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
$running = [bool]($existing -and 'Running', 'Queued' -contains [string]$existing.State)
$status = (Get-ItemProperty $Key -ErrorAction SilentlyContinue).Status
ConvertTo-Json @{ running = $running; status = $status } -Compress
"""
)

# 1115 and 1190: already shutting down. Reason: planned, operating system hotfix.
_REBOOT_SCRIPT = r"""
$ErrorActionPreference = 'Continue'
$output = (& "$env:SystemRoot\System32\shutdown.exe" /r /f /t 5 /d p:2:17 2>&1 | Out-String).Trim()
$answer = @{}
if (0, 1115, 1190 -notcontains $LASTEXITCODE) { $answer.error = "$LASTEXITCODE $output" }
ConvertTo-Json $answer -Compress
"""


class WindowsConnection:
    """Runs PowerShell on a single Windows server, one short session at a time."""

    def __init__(
        self,
        hass: HomeAssistant,
        data: Mapping[str, Any],
        on_upgrade_pending: Callable[[bool], None] | None = None,
    ) -> None:
        self._hass = hass
        self._host: str = data[CONF_HOST]
        self._port = int(data.get(CONF_PORT, DEFAULT_WINRM_PORT))
        self._username: str = data[CONF_USERNAME]
        self._password: str = data[CONF_PASSWORD]
        self._ssl: bool = data.get(CONF_SSL, False)
        self._verify_ssl: bool = data.get(CONF_VERIFY_SSL, True)
        self._on_upgrade_pending = on_upgrade_pending

    async def __aenter__(self) -> WindowsConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Nothing to close: every script runs in a session of its own."""

    async def async_test_connection(self) -> None:
        """Validate address, credentials and rights without searching for updates."""
        await self._async_run_as_admin("connection test", _TEST_SCRIPT, COMMAND_TIMEOUT)

    async def async_check_updates(self) -> UpdateCheckResult:
        """Let Windows search for updates and return the result."""
        answer = await self._async_run_as_admin("update search", _CHECK_SCRIPT, SEARCH_TIMEOUT)
        return _parse_check(answer, time.time())

    async def async_apply_updates(self) -> None:
        """Install the pending updates; never reboots."""
        self._set_upgrade_pending(True)
        try:
            answer = await self._async_run(
                "update installation",
                _START_SCRIPT,
                COMMAND_TIMEOUT,
                Task=TASK_NAME,
                Key=REGISTRY_KEY,
                Install=base64.b64encode(_INSTALL_SCRIPT.encode("utf-16-le")).decode(),
                Hours=INSTALL_TIMEOUT_HOURS,
            )
        except ServerAuthError:
            self._set_upgrade_pending(False)
            raise
        except ServerUpdaterError as err:
            # It may have been started nevertheless, so see what became of it.
            _LOGGER.debug("No answer to starting the updates on %s: %s", self._host, err)
            answer = {}
        if answer.get("busy"):
            self._set_upgrade_pending(False)
            raise ServerCommandError("upgrade_already_running", host=self._host)
        if error := answer.get("error"):
            self._set_upgrade_pending(False)
            raise ServerCommandError("windows_task_failed", host=self._host, error=error)
        await self.async_finish_upgrade()

    async def async_finish_upgrade(self) -> None:
        """Wait for the scheduled task; also one started over an earlier connection."""
        loop = asyncio.get_running_loop()
        started = last_answer = loop.time()
        while True:
            now = loop.time()
            try:
                answer = await self._async_run(
                    "update status",
                    _STATUS_SCRIPT,
                    COMMAND_TIMEOUT,
                    Task=TASK_NAME,
                    Key=REGISTRY_KEY,
                )
            except ServerAuthError as err:
                # Retrying could lock the account.
                raise ServerCommandError("upgrade_connection_lost", host=self._host) from err
            except ServerUpdaterError as err:
                _LOGGER.debug("Connection to %s lost during the update: %s", self._host, err)
                if now - last_answer >= UPGRADE_RECONNECT_TIMEOUT:
                    raise ServerCommandError("upgrade_connection_lost", host=self._host) from err
            else:
                last_answer = now
                status = json.loads(answer.get("status") or "{}")
                if status.get("state") == "done":
                    self._set_upgrade_pending(False)
                    self._raise_install_error(status)
                    return
                starting = status.get("state") == "starting" and now - started < START_TIMEOUT
                if not answer.get("running") and not starting:
                    self._set_upgrade_pending(False)
                    raise ServerCommandError("windows_update_interrupted", host=self._host)
            if now - started >= (INSTALL_TIMEOUT_HOURS * 60 + 10) * 60:
                raise ServerCommandError("upgrade_still_running", host=self._host)
            await asyncio.sleep(INSTALL_POLL_INTERVAL)

    def _raise_install_error(self, status: dict[str, Any]) -> None:
        if status.get("reboot_first"):
            raise ServerCommandError("windows_reboot_first", host=self._host)
        if error := status.get("error"):
            raise ServerCommandError("windows_install_failed", error=error)
        if failed := status.get("failed"):
            raise ServerCommandError("windows_updates_failed", updates="; ".join(failed))

    async def async_reboot(self) -> None:
        """Reboot the server within a few seconds."""
        answer = await self._async_run("reboot", _REBOOT_SCRIPT, COMMAND_TIMEOUT)
        if error := answer.get("error"):
            raise ServerCommandError("command_failed", command="shutdown.exe /r", error=error)

    def _set_upgrade_pending(self, pending: bool) -> None:
        if self._on_upgrade_pending:
            self._on_upgrade_pending(pending)

    async def _async_run_as_admin(self, label: str, script: str, timeout: int) -> dict[str, Any]:
        answer = await self._async_run(label, script, timeout)
        if not answer.get("admin"):
            raise ServerAuthError(
                "windows_not_admin", host=self._host, username=self._username
            )
        if error := answer.get("error"):
            raise ServerCommandError("windows_search_failed", host=self._host, error=error)
        return answer

    async def _async_run(
        self, label: str, script: str, timeout: int, **parameters: Any
    ) -> dict[str, Any]:
        """Run a script that answers with a JSON object."""
        output = await self._hass.async_add_executor_job(
            self._run, label, script, timeout, parameters
        )
        try:
            answer = json.loads(output)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise ServerCommandError(
                "command_failed", command=label, error=output[-500:].strip() or "?"
            )
        return answer

    def _run(self, label: str, script: str, timeout: int, parameters: dict[str, Any]) -> str:
        """Run a script and return its output; blocking."""
        # Only needed for Windows servers, so not loaded for everyone.
        import requests
        from pypsrp.exceptions import AuthenticationError, WinRMError, WSManFaultError
        from spnego.exceptions import SpnegoError

        try:
            for delay in _HOST_PROCESS_RETRY_DELAYS:
                try:
                    return self._run_once(label, script, timeout, parameters)
                except WSManFaultError as err:
                    if err.code != _FAULT_HOST_PROCESS:
                        raise
                    _LOGGER.debug("%s refused a session, retrying: %s", self._host, err)
                    time.sleep(delay)
            return self._run_once(label, script, timeout, parameters)
        except AuthenticationError as err:
            raise ServerAuthError(
                "windows_login_rejected", host=self._host, username=self._username
            ) from err
        except WSManFaultError as err:
            if err.code == _FAULT_ACCESS_DENIED:
                raise ServerAuthError(
                    "windows_not_admin", host=self._host, username=self._username
                ) from err
            raise ServerCommandError("command_failed", command=label, error=err) from err
        except requests.exceptions.SSLError as err:
            raise ServerConnectionError(
                "windows_certificate_untrusted", host=self._host, error=err
            ) from err
        except requests.exceptions.Timeout as err:
            raise ServerConnectionError(
                "connect_timeout", host=self._host, port=self._port
            ) from err
        except (requests.RequestException, WinRMError, SpnegoError, OSError, ValueError) as err:
            raise ServerConnectionError("connect_failed", host=self._host, error=err) from err

    def _run_once(
        self, label: str, script: str, timeout: int, parameters: dict[str, Any]
    ) -> str:
        from pypsrp.complex_objects import PSInvocationState
        from pypsrp.powershell import PowerShell, RunspacePool
        from pypsrp.wsman import WSMan

        deadline = time.monotonic() + timeout
        # Without HTTPS, the messages themselves are encrypted (NTLM).
        with (
            WSMan(
                self._host,
                port=self._port,
                # NTLM would look for a domain called "." otherwise.
                username=self._username.removeprefix(".\\"),
                password=self._password,
                ssl=self._ssl,
                cert_validation=self._verify_ssl,
                auth="negotiate",
                connection_timeout=CONNECT_TIMEOUT,
                no_proxy=True,
            ) as wsman,
            RunspacePool(wsman) as pool,
        ):
            shell = PowerShell(pool)
            shell.add_script(script).add_parameters(parameters)
            shell.begin_invoke()
            while shell.state == PSInvocationState.RUNNING:
                if time.monotonic() >= deadline:
                    shell.stop()
                    raise ServerCommandError("command_timeout", command=label)
                shell.poll_invoke()
            if shell.output:
                return str(shell.output[-1])
            return "; ".join(str(error) for error in shell.streams.error)


def _parse_check(answer: dict[str, Any], now: float) -> UpdateCheckResult:
    build = str(answer["build"])
    packages = [
        UpgradablePackage(
            name=update["title"],
            kb=f"KB{update['kb'][0]}" if update.get("kb") else None,
        )
        for update in answer["updates"]
    ]
    return UpdateCheckResult(
        update_count=len(packages),
        packages=packages,
        reboot_required=bool(answer["reboot"]),
        os_name=str(answer["name"]).removeprefix("Microsoft ").strip(),
        os_version=build,
        new_os_version=_new_build(build, [pkg.name for pkg in packages]),
        boot_time=int(now - answer["uptime"]),
    )


def _new_build(build: str, titles: list[str]) -> str | None:
    """The build after a cumulative update, which names it at the end of its title.

    e.g. "2025-10 Cumulative Update for ... (KB5066782) (20348.4294)"
    """
    major, _, revision = build.partition(".")
    revisions = [
        int(match) for title in titles for match in re.findall(rf"\({major}\.(\d+)\)", title)
    ]
    newest = max(revisions, default=0)
    return f"{major}.{newest}" if revision.isdigit() and newest > int(revision) else None
