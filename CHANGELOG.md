# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and version numbers
follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.12.1] - 2027-01-01

All changes in this version come from Graham Crockford
([badgerwithagun](https://github.com/badgerwithagun)).

### Security

- Compose labels (`com.docker.compose.*`) that a container inherited from its
  image are ignored. An image could set them itself and so choose the compose
  files that a container update runs with sudo, for a container not started by
  Compose.

### Changed

- **Faster Home Assistant start**: while Home Assistant starts, each server's
  first check leaves out `apt-get update` and the Docker scan with its registry
  lookups, which Home Assistant would otherwise wait for. On Proxmox VE it also
  leaves out the check for stopped autostart guests (a `pvesh` call per guest
  list and per stopped guest, about 2 seconds each), so that sensor is unknown
  until the full check. The Docker scan runs in the background right away, and
  a full check follows once Home Assistant has started. Servers added or
  reloaded later are checked fully during setup, as before.

### Fixed

- **Systems without apt** (e.g. Fedora, Arch Linux, Alpine) always seemed up to
  date, because a failing `apt list` was read as no updates. Adding such a server
  is now refused with a clear message. If a server loses `apt-get` later, its
  checks fail and a repair notice explains why. Any other failure of `apt list`
  is reported as an error as well.

## [0.12.0] - 2026-12-28

### Added

- **Windows Server** (2019, 2022 and 2025, with and without a domain): search for
  and install Windows updates, show whether a reboot is needed, and trigger
  reboots. Works over WinRM; nothing has to be installed on the server. Setup and
  behaviour are described in the README under "Windows Server".
- `run_maintenance` can maintain Windows servers too, but only ones selected
  explicitly.

### Changed

- The project is now in English: README, changelog, release notes and
  contribution guide. The German README lives on as `README.de.md`. The user
  interface remains available in English and German.

## [0.11.0] - 2026-12-27

Many ideas in this version come from the fork by Graham Crockford
(badgerwithagun), as does the English README. Many thanks!

### Added

- **Updates run independently of the SSH connection**, as a systemd unit of their
  own on the server. If the connection drops or Home Assistant restarts, the
  update runs to completion, its result is reported afterwards and a requested
  reboot is made up for. Needs the new sudoers rule from the README; otherwise the
  update runs in the SSH session as before.
- **Key file**: instead of pasting the private key, you can enter the path to a
  file. The key is then not stored in Home Assistant.
- The README is now also available in English (`README.en.md`).

### Changed

- The fingerprint of the SSH host key is confirmed in a step of its own, together
  with the command to compare it. Credentials already entered are kept.

### Fixed

- **Boot time in LXC containers**: "Last boot" showed the host's boot time, and
  reboots were reported as failed.
- **Kernel comparison** on Debian 13, backports and Raspberry Pi OS: a kernel of
  another flavour (e.g. `cloud-amd64`, `rpi-v8`) caused a permanent reboot notice.
- The sudo check during setup failed with the sudoers rule recommended in the
  README.

### Security

- **Narrower sudoers rule in the README, please adopt it on your servers.** The
  previous recommendation allowed arbitrary commands as root through options of
  `apt-get`. The new rule only allows the commands the integration runs.
- The host key now has to be confirmed when adding a server, before credentials are
  sent. Previously it was accepted unchecked the first time.
- Only administrators may run the `run_maintenance` action. Automations aren't
  affected, but scripts started by other users are.
- Redirects from container registries are only followed over HTTPS.

## [0.10.1] - 2026-12-26

### Changed

- **OPNsense and Proxmox VE**: "Latest version" now shows the actual new version
  (e.g. `26.1.11_10` or `Proxmox VE 9.0.11`) instead of the installed one with the
  number of packages. The number only appears if nothing but other packages is
  updated.

## [0.10.0] - 2026-12-26

### Changed

- **Completely in German and English**, including the OPNsense texts (thanks to
  badgerwithagun for most of the translation): error messages, notifications,
  reboot reasons and release notes appear in Home Assistant's language (German or
  English) instead of always in German. This also applies to `error` in
  `server_updater_event`.
- Log messages are now in English, as is customary in Home Assistant.

## [0.9.0] - 2026-12-26

### Added

- **OPNsense firewalls**: checking for and installing updates through the OPNsense
  API, with a single `update` entity, "Firmware". Only needs an API key with the
  `System: Firmware` privilege, no SSH. If OPNsense reboots by itself after an
  update, the entity warns about it beforehand. Major upgrades are only shown, not
  installed.

### Changed

- When adding an entry, you first choose between a Linux server and an OPNsense
  firewall.

## [0.8.1] - 2026-12-04

### Fixed

- Maintenance action: in newer Home Assistant versions, the selected device is
  matched to its server through `config_entry_id` instead of the deprecated
  `device.config_entries` (removed in 2027.10). Older versions keep using
  `config_entries`.
- In newer Home Assistant versions, the server device that containers are linked to
  is looked up with `async_get_device_by_identifier` instead of the deprecated
  `async_get_device` (removed in 2027.8).

## [0.8.0] - 2026-11-04

### Added

- **Reboot for services that only a server reboot updates**: if needrestart reports
  services such as `dbus.service` or `systemd-logind.service`, which are
  deliberately not restarted individually, the server counts as needing a reboot.
  `Reboot required` turns on (new attribute `services_requiring_reboot`), and
  *Repairs* shows the "Reboot required" notice, which reboots the server with one
  click, as with kernel updates. The maintenance action with `reboot: if_required`
  takes this into account as well.

### Changed

- The `Services to restart` sensor and the `Restart services` button now appear by
  themselves once needrestart is installed on the server; previously the
  integration had to be reloaded.
- README: note that needrestart has to be installed first on Debian and Proxmox VE
  (`apt install needrestart`).

## [0.7.2] - 2026-11-04

### Fixed

- The `Restart services` button is only available if there are services it may
  restart. If only protected services such as `dbus.service` or
  `systemd-logind.service` were pending (which need a reboot of the server),
  pressing it used to cause an error in the log.
- From Home Assistant 2026.12 on, container devices are linked to the server with
  `via_device_id` instead of the deprecated `via_device` (removed in 2027.8). Older
  versions keep using `via_device`.
- Fixed the warning "has an update listener and should use it for scheduling a
  reload" when reconfiguring: option changes now reload the entry through
  `OptionsFlowWithReload` (from HA 2025.8 on), without an update listener.

## [0.7.1] - 2026-11-04

### Fixed

- Package updates failed with `sudo: DEBIAN_FRONTEND=noninteractive: command not
  found`, among others with sudo-rs (the default from Ubuntu 25.10 on). The variable
  came after `--` and was therefore run as a command; it is now passed before the
  command.
- If sudo refuses to set the variable (e.g. a narrow sudoers rule for only
  `/usr/bin/apt-get` without `SETENV`), the update runs without it instead of
  aborting. Nothing had been installed up to that point.

## [0.7.0] - 2026-11-03

### Added

- **Reconfigure**: host/IP, port, name, user, password, private key, passphrase and
  sudo settings can be changed through "Reconfigure" without deleting the server.
  Empty password/key fields keep the stored values; the connection is tested before
  saving.
- **Reauthentication**: if the login is rejected or the host key has changed, Home
  Assistant starts a reauthentication dialog instead of only showing the server as
  unavailable.

### Security

- **SSH host keys are now verified.** Previously any host key was accepted, so an
  attacker in the network (man in the middle) could have captured the password and
  sudo password. The key is stored on first connection (for existing entries, on the
  first check after the update); a changed key must be confirmed explicitly, with
  its fingerprint shown, before credentials are sent.
- SSH connections only use the credentials stored in the integration: no keys, SSH
  agent or `~/.ssh/config` of the Home Assistant host.
- Container IDs, image names, Compose files/directories and Compose service names
  (which come from labels on the target server) are escaped with `shlex.quote`
  instead of being put in single quotes or used unescaped.
- Registry authentication endpoints (`WWW-Authenticate: realm`) are only contacted
  over HTTPS.

### Fixed

- With several Compose files, the check whether they exist only used sudo for the
  first one.
- Option changes still reload the entry, but pure data changes (e.g. storing the
  host key) no longer do.

## [0.6.0] - 2026-10-30

### Added

- **Reboot monitoring**: after every reboot command, the integration checks after
  about three minutes and then every minute (for up to 15 minutes) whether the server
  is reachable, has a new boot time and, on Proxmox VE, has all autostart guests
  running. Otherwise there is an error message with the reason.
- `binary_sensor.<server>_reachable` (connectivity, stays available even when the
  server is down) and `sensor.<server>_last_boot` (last boot).
- **Proxmox VE**: `binary_sensor.<server>_autostart_guests_stopped` reports guests
  with "Start at boot" that aren't running (through `pvesh`). Proxmox VE itself
  (`pve-guests`) still takes care of shutting down guests cleanly on a reboot.
- **needrestart**: `sensor.<server>_services_to_restart` and the `Restart services`
  button for services with outdated libraries, without rebooting the server. Critical
  services (dbus, systemd-*, getty, docker, containerd, pve-guests, lxc, qemu-server,
  pve-ha-*) are left out.
- **Docker**: `Running` switch per container (`docker start`/`stop`, with the
  attributes `state`/`status`) and the server button `Prune unused images`
  (`docker image prune -f`). Stopped containers with a restart policy (or stopped from
  Home Assistant) now stay in the inventory.
- **Maintenance action** `server_updater.run_maintenance` for scheduled automations:
  package updates, optionally container updates, pruning images and restarting
  services, reboot never/if required/always, for all or selected servers, with an
  optional summary as the response.
- **Events & notifications**: every action fires `server_updater_event` with its
  outcome; failures additionally create a notification in Home Assistant that
  disappears again after a later success (can be turned off in the options).
- Automated tests (`tests/`) with a simulated server, run in CI.

### Changed

- The containers' running state is read on every regular check with a `docker ps -a`
  over SSH (previously only registry requests).
- Update failures from the buttons are no longer only logged but also reported
  (event/notification). A second update while one is running is refused with an error
  message instead of being silently ignored.

## [0.5.0] - 2026-10-30

### Added

- `Reboot` button per server (`button.<server>_reboot`): reboots the server without
  installing updates first, in addition to `Update and reboot`.
- `Restart` button per Docker container (`button.<container>_restart`): runs
  `docker restart`. Available for every running container, including ones without an
  `update` entity (e.g. locally built images), which now get a device of their own for
  this.
- The "Reboot required" repair notice can now be fixed directly: "Fix" under
  Settings → System → Repairs reboots the server after confirmation.
- Kernel updates are recognised as a reason to reboot if `/boot` contains a newer
  kernel (of the same flavour, e.g. `-pve`) than the running one. The repair notice
  therefore now also appears on Proxmox VE, which doesn't create
  `/var/run/reboot-required` for kernel updates. New attributes `running_kernel` and
  `newest_kernel` on the `reboot_required` sensor.

### Changed

- After a reboot (button, `Update and reboot` or repair notice), the server is checked
  again after about three minutes instead of immediately; the immediate check used to
  hit the server while it was shutting down.

## [0.4.1] - 2026-10-12

### Changed

- If `apt-get dist-upgrade` fails to download individual packages (e.g.
  `404 Not Found` because the mirror is being synchronised), the package lists are
  fetched again after 30 s, bypassing HTTP caches, and the upgrade is retried once.
  This is safe, as apt doesn't install anything when a download fails. If the second
  attempt fails too, there is an understandable error message instead of apt's raw
  output.

## [0.4.0] - 2026-10-12

### Added

- "System packages" `update` entity per server: pending package updates appear under
  Settings → Updates next to Core, add-ons and HACS. Installed version = OS release
  (Proxmox VE from `pveversion`, Debian from `/etc/debian_version`, otherwise
  `/etc/os-release`), latest version = OS release plus the number of pending packages.
  The release notes list all packages with old → new version; "Install" runs
  `apt-get dist-upgrade`.
- "Reboot required" repair notice under Settings → System → Repairs while the server
  reports `/var/run/reboot-required`.

### Removed

- `binary_sensor.<server>_updates_available` (replaced by the "System packages"
  `update` entity). The orphaned registry entry is removed automatically on startup.

## [0.3.1] - 2026-10-12

### Fixed

- The install button never appeared: the `com.docker.compose.*` labels were read from
  the image labels instead of the container labels, so no Compose container was
  recognised as installable. Image and container labels are now merged.
- Duplicate container entities and devices (`update.<name>_2`, `_3`, …): entities were
  tied to the container ID, which changes every time a container is recreated. They are
  now tied to the container name; orphaned entities/devices (including those from older
  versions) are removed after every successful scan before new ones are created.
- Contrary to the documentation, a permanently unavailable entity was created for
  containers whose update state can't be determined (e.g. locally built images).
  Entities are now only created once the comparison with the registry has succeeded.

### Changed

- The `asyncssh` dependency is no longer pinned to exactly 2.23.1 (`>=2.23.1`), as Home
  Assistant itself now ships 2.24.0 and the exact pin conflicts with it (hassfest
  error).
- `update` entities show the progress state (`in_progress`) during an installation.

## [0.3.0] - 2026-08-13

### Added

- Install button for the `update` entities of Docker containers, provided the container
  is managed by Docker Compose (v2) (detected through the `com.docker.compose.*` labels)
  and its Compose file still existed at the recorded path during the last scan. Runs
  `docker compose pull` + `up -d` for exactly this service, so volumes, networks and
  environment are taken correctly from the original Compose file. The inventory is
  rescanned automatically after the update. Containers without these labels remain
  purely informational.

## [0.2.0] - 2026-08-13

### Added

- Docker container detection and update display per server: a new button,
  `Rescan containers`, lists running Docker containers over SSH; an `update` entity is
  created automatically for every container whose image update can be determined reliably
  through its registry (Docker Hub, GHCR etc.), and removed again when the container
  disappears. The regular check only re-checks known containers (by comparing digests,
  without SSH); the expensive inventory scan only runs when the integration starts and at
  the press of the button. Deliberately without automatic installation (see README).

## [0.1.2] - 2026-08-13

### Fixed

- The config flow's `NumberSelector` passed the SSH port as a floating-point number,
  which `asyncssh` answered with "Int or String expected". The port is now reliably
  treated as an integer.
- Copied private keys failed with "Invalid private key" if they contained CRLF line
  breaks or trailing spaces (e.g. from copying and pasting in some browsers/editors). The
  key text is normalised before parsing.

### Changed

- Config flow reduced to a single form (instead of four steps with no way back). If the
  connection test fails, all values entered are kept and can be corrected and submitted
  again directly.
- Error messages for a failed connection now show the actual cause (e.g. timeout, wrong
  password, invalid key) instead of a generic "Failed to connect".
- The description in the config flow now explains in detail how to paste a private SSH
  key correctly.

## [0.1.1] - 2026-08-13

### Fixed

- Config flow: the connection test always failed with "Not connected" when adding any
  server, regardless of the credentials, because the SSH connection was never actually
  established before the test.

## [0.1.0] - 2026-08-13

### Added

- First version of the Server Updater integration
- Config flow for any number of servers (password or key authentication, sudo options)
- `binary_sensor` for available updates and a pending reboot
- `button` for updating, and for updating and rebooting
- HACS compatibility (`hacs.json`, versioned `manifest.json`)

[Unreleased]: https://github.com/Internerd/ha-server-updater/compare/v0.12.1...HEAD
[0.12.1]: https://github.com/Internerd/ha-server-updater/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/Internerd/ha-server-updater/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/Internerd/ha-server-updater/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/Internerd/ha-server-updater/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/Internerd/ha-server-updater/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/Internerd/ha-server-updater/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/Internerd/ha-server-updater/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/Internerd/ha-server-updater/compare/v0.7.2...v0.8.0
[0.7.2]: https://github.com/Internerd/ha-server-updater/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/Internerd/ha-server-updater/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/Internerd/ha-server-updater/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Internerd/ha-server-updater/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Internerd/ha-server-updater/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/Internerd/ha-server-updater/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Internerd/ha-server-updater/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/Internerd/ha-server-updater/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Internerd/ha-server-updater/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Internerd/ha-server-updater/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/Internerd/ha-server-updater/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Internerd/ha-server-updater/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Internerd/ha-server-updater/releases/tag/v0.1.0
