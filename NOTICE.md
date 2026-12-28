# Legal notices

## Created with AI assistance

Large parts of this project (code, configuration, documentation) were created with the
help of an AI assistant (Claude Code / Claude, Anthropic). This can also be traced in
the commit history through the `Co-Authored-By: Claude ...` trailer.

Since this integration takes credentials and runs commands with root or administrator
rights on your servers, it is recommended to read and review the code yourself before
using it in production, rather than blindly trusting the description. The places to
look at first are `ssh_client.py` with the construction of the sudo commands in
`ServerConnection._run`, and the PowerShell scripts in `windows.py`.

## No affiliation with third-party trademarks

This project is an independent, unofficial community project. It is not affiliated with
or endorsed by:

- the Home Assistant Foundation / Open Home Foundation ("Home Assistant" is a trademark
  of the respective owners)
- Canonical Ltd. ("Ubuntu")
- the Debian project ("Debian")
- Proxmox Server Solutions GmbH ("Proxmox VE")
- Deciso B.V. ("OPNsense")
- Microsoft Corporation ("Windows", "Windows Server")

All names mentioned serve only to describe the supported target systems.

## License of this project

The original code in this repository is licensed under the [MIT license](LICENSE)
("AS IS", without warranty; see there for the full disclaimer).

## Licenses of dependencies

This integration is not shipped with Home Assistant or third-party libraries (no
vendoring). Home Assistant installs the libraries at runtime as separate packages
declared in `manifest.json`. Their authors' own licenses apply to them:

| Dependency | License | Note |
|---|---|---|
| [Home Assistant Core](https://github.com/home-assistant/core) | Apache License 2.0 | Only used as runtime environment/API, neither modified nor redistributed |
| [asyncssh](https://github.com/ronf/asyncssh) | EPL-2.0 *or* GPL-2.0-or-later (your choice) | Declared in `requirements` in `manifest.json`, installed separately by pip |
| [pypsrp](https://github.com/jborean93/pypsrp) | MIT | Declared in `requirements` in `manifest.json`, installed separately by pip |

## Disclaimer

On request, this software performs destructive/system-changing actions (updates,
reboots) on servers you configure. Test it on non-critical systems first, and make sure
you have current backups before using it on production servers. As stated in the
[MIT license](LICENSE), the authors give no warranty and accept no liability.
