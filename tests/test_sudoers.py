"""The sudoers rule in the READMEs allows exactly what the integration runs."""
from __future__ import annotations

import fnmatch
import re
import shlex
from pathlib import Path

import pytest

from .conftest import setup_server
from .fake_server import FakeContainer, FakeGuest, FakeServer

ROOT = Path(__file__).parent.parent


def _rules(readme: str) -> list[str]:
    """Commands allowed by the first sudoers block, unescaped."""
    text = (ROOT / readme).read_text(encoding="utf-8")
    blocks = re.findall(r"^```\w*\n(.*?)^```$", text, re.S | re.M)
    block = next(b for b in blocks if "NOPASSWD:" in b)
    block = re.sub(r"^\s*#.*\n", "", block, flags=re.M).replace("\\\n", " ")
    commands = []
    for line in block.splitlines():
        if match := re.match(r"Cmnd_Alias \w+ = (.*)", line):
            commands += re.split(r"(?<!\\),", match.group(1))
    return [re.sub(r"\\(.)", r"\1", " ".join(c.split())) for c in commands]


def _allowed(command: str, rules: list[str]) -> bool:
    name, *args = shlex.split(command)
    for rule in rules:
        path, _, rule_args = rule.partition(" ")
        if Path(path).name != name:
            continue
        if rule_args == '""':
            if not args:
                return True
        elif not rule_args or fnmatch.fnmatchcase(" ".join(args), rule_args):
            return True
    return False


@pytest.mark.parametrize("readme", ["README.md", "README.de.md"])
async def test_rule_covers_all_commands(hass, servers, readme, freezer) -> None:
    fakes = []
    for systemd in (True, False):
        fake = FakeServer(proxmox=True)
        fake.systemd = systemd
        fake.needrestart = ["cron.service"]
        fake.guests = [FakeGuest(100, "vm", status="stopped")]
        fake.docker = True
        fake.containers = [FakeContainer("web", "nginx:1")]
        host = f"srv{len(fakes)}"
        await setup_server(hass, servers, host=host, fake=fake)
        coordinator = hass.data["server_updater"][next(
            e.entry_id for e in hass.config_entries.async_entries("server_updater") if e.title == host
        )]["apt"]
        async with coordinator.build_connection() as conn:
            await conn.async_test_connection()
        # Failed download: refreshes the lists once more and reads the log.
        fake.upgrade_error = "E: Unable to fetch some archives"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("custom_components.server_updater.ssh_client.APT_FETCH_RETRY_DELAY", 0)
            with pytest.raises(Exception, match="mirror"):
                await coordinator.async_apply_updates(reboot=False)
        fake.upgrade_error = None
        await coordinator.async_apply_updates(reboot=False)
        await coordinator.async_restart_services()
        await coordinator.async_reboot()
        fakes.append(fake)

    commands = {c for fake in fakes for c in fake.sudo_commands if not c.startswith("docker")}
    names = {c.split()[0] for c in commands}
    assert names >= {"apt-get", "systemd-run", "systemctl", "journalctl", "needrestart", "pvesh", "reboot"}
    rules = _rules(readme)
    assert [c for c in commands if not _allowed(c, rules)] == []
    # Nothing superfluous, and nothing that would allow more than needed.
    assert [r for r in rules if not any(_allowed(c, [r]) for c in commands)] == []
    for command in (
        "apt-get -o APT::Update::Pre-Invoke::=/bin/sh update",
        "apt-get install x",
        "systemd-run /bin/sh",
        "needrestart -c /tmp/x",
        "pvesh create /nodes/x/execute",
        "reboot --force",
    ):
        assert not _allowed(command, rules), command


def test_same_rule_in_both_languages() -> None:
    assert _rules("README.md") == _rules("README.de.md")
