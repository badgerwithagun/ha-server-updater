# Contributing

Thanks for your interest in this project! Issues and pull requests are welcome,
preferably in English.

## Development

1. Fork and clone the repository
2. Symlink or copy `custom_components/server_updater` into a Home Assistant test
   instance (e.g. a
   [devcontainer](https://developers.home-assistant.io/docs/development_environment)
   or a separate HA instance in a VM/Proxmox container)
3. Make your changes and test them against at least one real system of the kind
   they affect

## Sanity checks before a PR

```bash
python3 -m py_compile custom_components/server_updater/*.py
python3 -m pyflakes custom_components/server_updater/*.py
```

## Tests

`tests/` contains logic tests against a simulated server (`tests/fake_server.py`)
that answers the integration's SSH commands and changes its state on updates,
reboots and container actions. This way, building commands and parsing their output
in `ssh_client.py` are tested as well.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
```

For Windows Server, `tests/test_windows.py` simulates the answers to the PowerShell
scripts. `tests/windows_e2e.py` runs the scripts themselves on GitHub's Windows
runners.

GitHub Actions (`.github/workflows/validate.yml`) also validates every pull request
against
[hassfest](https://developers.home-assistant.io/docs/creating_integration_manifest/#manifestjson)
and the [HACS requirements](https://hacs.xyz/docs/publish/integration/).

## Pull requests

- Small, focused changes are preferred
- Add an entry to `CHANGELOG.md` under `[Unreleased]`
- Make README changes in `README.md` **and** its German translation `README.de.md`.
  If you don't speak German, say so in the PR and leave the latter out
- Texts belong in `strings.json` and `translations/en.json` (identical) **and**
  `translations/de.json`

## Release process (for maintainers)

1. Increase the version in `custom_components/server_updater/manifest.json`
   (SemVer)
2. Update `CHANGELOG.md`, including the links at the bottom
3. Create the git tag `vX.Y.Z` and publish it as a GitHub release with English
   notes. HACS uses releases to show updates to users
