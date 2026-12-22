"""The sudoers entry recommended in the README allows exactly what is run."""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from unittest.mock import patch

from custom_components.server_updater.ssh_client import ServerConnection

from .fake_server import FakeServer

README = Path(__file__).parent.parent / "README.md"


def _documented_apt_commands() -> set[tuple[str, ...]]:
    rule = re.search(
        r"^Cmnd_Alias HA_APT = (.*?)\nha_updater ", README.read_text(encoding="utf-8"), re.M | re.S
    ).group(1)
    commands = rule.replace("\\\n", "").split(",")
    return {
        tuple(re.sub(r"\\(.)", r"\1", command).replace("/usr/bin/", "").split())
        for command in commands
    }


async def test_readme_rule_matches_commands(servers) -> None:
    fake = servers["h"] = FakeServer()
    # Also triggers the retry that bypasses HTTP caches.
    fake.failures["dist-upgrade"] = (100, "E: Unable to fetch some archives")
    conn = ServerConnection("h", 22, "u")
    await conn.async_test_connection()
    await conn.async_check_updates()
    with patch("custom_components.server_updater.ssh_client.APT_FETCH_RETRY_DELAY", 0):
        try:
            await conn.async_apply_updates()
        except Exception:  # noqa: BLE001 - only the commands matter here
            pass
    await conn.async_reboot()

    run = {tuple(shlex.split(command)) for command in fake.sudo_commands}
    assert run == _documented_apt_commands() | {("reboot",)}
