"""Runs windows.py against real Windows over WinRM (see validate.yml).

Not a pytest test: Home Assistant doesn't run on Windows, so the few names
windows.py needs from it are replaced here.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

DEFENDER_SIGNATURES = "e0789628-ce08-4437-be74-2495b842f43b"
COMPONENT = Path(__file__).parent.parent / "custom_components" / "server_updater"


def _module(name: str, **names: object) -> None:
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(names)
    sys.modules[name] = module


class HomeAssistantError(Exception):
    def __init__(self, *, translation_key, translation_placeholders, **_) -> None:
        super().__init__(f"{translation_key}: {translation_placeholders}")
        self.translation_key = translation_key


_module("homeassistant")
_module("homeassistant.core", HomeAssistant=object)
_module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
_module(
    "homeassistant.const",
    CONF_HOST="host",
    CONF_PASSWORD="password",
    CONF_PORT="port",
    CONF_SSL="ssl",
    CONF_USERNAME="username",
    CONF_VERIFY_SSL="verify_ssl",
)
_module("homeassistant.util", dt=None)
_module("server_updater")
sys.modules["server_updater"].__path__ = [str(COMPONENT)]

from server_updater import windows  # noqa: E402

logging.basicConfig()
logging.getLogger("server_updater").setLevel(logging.DEBUG)


async def expect(key: str, coroutine) -> None:
    try:
        await coroutine
    except HomeAssistantError as err:
        assert err.translation_key == key, err
        print("as expected:", err)
    else:
        raise AssertionError(f"{key} not raised")


async def main() -> None:
    hass = SimpleNamespace(
        async_add_executor_job=lambda func, *args: asyncio.get_running_loop().run_in_executor(
            None, func, *args
        )
    )
    data = {
        "host": "localhost",
        "port": 5985,
        "username": os.environ["WINRM_USER"],
        "password": os.environ["WINRM_PASSWORD"],
    }
    pending: list[bool] = []

    def connect(on_upgrade_pending=None, **changes) -> windows.WindowsConnection:
        return windows.WindowsConnection(hass, {**data, **changes}, on_upgrade_pending)

    tls = {"port": 5986, "ssl": True}
    await connect().async_test_connection()
    await connect(username=f".\\{data['username']}").async_test_connection()
    await connect(**tls, verify_ssl=False).async_test_connection()
    await expect("windows_certificate_untrusted", connect(**tls).async_test_connection())
    await expect("windows_login_rejected", connect(password="wrong").async_test_connection())
    await expect("connect_failed", connect(port=1).async_test_connection())

    started = time.time()
    result = await connect().async_check_updates()
    print(f"search took {time.time() - started:.0f} s:", result)
    assert result.os_name.startswith("Windows Server")
    assert result.boot_time < started

    # Nothing has been started yet.
    await expect("windows_update_interrupted", connect().async_finish_upgrade())

    # Runners are up to date except for what is left out on purpose, so let
    # those small updates in to have something to install.
    for name in ("_CHECK_SCRIPT", "_INSTALL_SCRIPT"):
        script = getattr(windows, name)
        assert DEFENDER_SIGNATURES in script
        setattr(windows, name, script.replace(DEFENDER_SIGNATURES, "none"))
    available = await connect().async_check_updates()
    print("including signatures:", available.packages)

    windows.INSTALL_POLL_INTERVAL = 5
    started = time.time()
    try:
        await connect(pending.append).async_apply_updates()
    except HomeAssistantError as err:
        # Which updates a runner can install isn't up to us, but the outcome
        # has to have come from the task.
        print("installation:", err)
        assert err.translation_key in ("windows_updates_failed", "windows_reboot_first"), err
    print(f"installation took {time.time() - started:.0f} s")
    assert pending == [True, False]
    print("afterwards:", await connect().async_check_updates())

    # Leaves time to cancel it, which only works if a reboot is pending.
    assert "/t 5 " in windows._REBOOT_SCRIPT
    windows._REBOOT_SCRIPT = windows._REBOOT_SCRIPT.replace("/t 5 ", "/t 300 ")
    await connect().async_reboot()
    await connect().async_reboot()
    subprocess.run(["shutdown", "/a"], check=True)
    print("reboot requested and cancelled")


asyncio.run(main())
