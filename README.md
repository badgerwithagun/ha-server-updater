# ha-server-updater

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)
[![Validate](https://github.com/Internerd/ha-server-updater/actions/workflows/validate.yml/badge.svg)](https://github.com/Internerd/ha-server-updater/actions/workflows/validate.yml)
[![GitHub Release](https://img.shields.io/github/v/release/Internerd/ha-server-updater?include_prereleases)](https://github.com/Internerd/ha-server-updater/releases)
[![License](https://img.shields.io/github/license/Internerd/ha-server-updater)](LICENSE)

**English** | [Deutsch](README.de.md)

A Home Assistant custom integration that checks Linux servers (Debian, Ubuntu,
Proxmox VE) for available package updates over SSH, and can start updates and
reboots directly from Home Assistant. The same goes for Windows updates
on [Windows Server](#windows-server) over WinRM and firmware updates on
[OPNsense](#opnsense) firewalls through their API.

You can configure any number of servers, each as its own config entry with its
own device and entities.

The user interface is available in **English and German**. Setup dialogs follow
the language of the user's profile; entity names, notifications, release notes
and events follow Home Assistant's system language. Every other language gets
English. Log messages are always in English.

## Contents

- [Entities](#entities-per-server)
- [Reboot monitoring, events & notifications](#reboot-monitoring-events--notifications)
- [Restarting services (needrestart)](#restarting-services-needrestart)
- [Proxmox VE: autostart guests](#proxmox-ve-autostart-guests)
- [Maintenance action for automations](#maintenance-action-for-automations)
- [Docker container updates](#docker-container-updates)
- [Windows Server](#windows-server)
- [OPNsense](#opnsense)
- [Installation](#installation)
- [Setup](#setup)
- [Sudo configuration](#sudo-configuration)
- [Requirements on the target server](#requirements-on-the-target-server)
- [Security notes](#security-notes)
- [Technical background](#technical-background)
- [Troubleshooting](#troubleshooting)
- [Add-on vs. integration](#add-on-vs-integration)
- [Contributing](#contributing)
- [Thanks](#thanks)
- [Legal & AI notice](#legal--ai-notice)

## Entities (per server)

| Entity | Type | Description |
|---|---|---|
| `update.<server>_system_packages` | update | The server's pending package updates. Shown under **Settings → Updates** next to Core, add-ons and HACS (see below) |
| `binary_sensor.<server>_reboot_required` | binary_sensor | On when the server needs a reboot (`/var/run/reboot-required`, or a newer kernel installed than the one running). Attributes: `reboot_required_packages`, `running_kernel`, `newest_kernel` |
| `button.<server>_update` | button | Runs `apt-get update && apt-get dist-upgrade` on the server |
| `button.<server>_update_and_reboot` | button | As above, then reboots the server |
| `button.<server>_reboot` | button | Reboots the server **without** installing updates first |
| `binary_sensor.<server>_reachable` | binary_sensor | Whether the last check reached the server over SSH. Stays available when the server is down (then "off"). Attribute: `rebooting` |
| `sensor.<server>_last_boot` | sensor | Time of the last boot (calculated from the uptime, also in LXC containers) |
| `sensor.<server>_services_to_restart` | sensor | Only with `needrestart`: number of services using outdated libraries. Attributes: `services`, `excluded_services` |
| `button.<server>_restart_services` | button | Only with `needrestart`: restarts those services (see below) |
| `binary_sensor.<server>_autostart_guests_stopped` | binary_sensor | Proxmox VE only: on while guests with "Start at boot" are not running. Attribute: `guests` |
| `button.<server>_rescan_containers` | button | Scans the server for Docker containers again (see below) |
| `button.<server>_prune_unused_images` | button | Removes unused (dangling) Docker images (`docker image prune -f`) |
| `button.<container>_restart` | button | Per Docker container: restarts the container (`docker restart`) |
| `switch.<container>_running` | switch | Per Docker container: on while it runs; switching runs `docker start`/`docker stop`. Attributes: `state`, `status` |
| `update.<container>` | update | Per recognized Docker container: shows whether a newer image is available; Docker Compose containers also get an install button (see below) |

After pressing a button, the update or reboot runs in the background; the
entities are refreshed automatically afterwards.

## System packages in Home Assistant's update overview

Each server has one `update` entity called "System packages". Pending package
updates therefore appear where Home Assistant also shows Core, add-on, HACS and
firmware updates (Settings → Updates, including the counter on the settings
icon).

- **Installed version**: the operating system release. On Proxmox VE this is
  the version from `pveversion` (e.g. `Proxmox VE 9.0.10`), on Debian the point
  release from `/etc/debian_version` (e.g. `12.7`), on Ubuntu the one from
  `/etc/os-release` (e.g. `24.04.1 LTS`).
- **Latest version**: the same plus the number of pending packages, e.g.
  `12.7 (+5 packages)`. "Skip" applies to exactly this state; if more packages
  are added, the update is offered again. If a new **Proxmox VE** version is
  among them (package `pve-manager`), that version is shown instead, e.g.
  `Proxmox VE 9.0.11`; "Skip" then applies until the next version comes out.
  The entity is "on" exactly while updates are pending.
- **Release notes**: a table of all packages with their installed and new
  version (from `apt list --upgradable`).
- **Install**: runs `apt-get update && apt-get dist-upgrade` (without a reboot,
  progress is shown). To update and then reboot, use the `Update and reboot`
  button. If some packages fail to download (e.g. `404 Not Found` because the
  mirror is being synchronized), the package lists are refreshed after 30 s,
  bypassing HTTP caches, and the upgrade is retried once.

**Reboot required**: when the server needs a reboot, the integration also
creates a notice under **Settings → System → Repairs**, including the reason.
This is detected in two ways:

- `/var/run/reboot-required` exists (Ubuntu, and Debian with
  `update-notifier-common`/`unattended-upgrades`). The notice then lists the
  packages that asked for it, from `/var/run/reboot-required.pkgs`.
- A newer kernel is installed under `/boot` than the one running (`uname -r`).
  This mainly covers **Proxmox VE**, which does not create a `reboot-required`
  file for kernel updates. Only kernels of the same flavor are compared (e.g.
  `-pve`, `-amd64`), so an additionally installed `-cloud-amd64` kernel does
  not trigger a notice.

The notice is **directly fixable**: "Fix" opens a confirmation dialog that
reboots the server (without installing updates first). The notice then
disappears; the server is checked again about three minutes later, and the
notice only returns if a reboot is still required. If you don't click it, it
disappears at the next check once a reboot is no longer needed.
`binary_sensor.<server>_reboot_required` remains available for automations.

**Rebooting the server**: the `Reboot` button reboots the server immediately,
regardless of pending updates, separately from `Update and reboot`. After every
reboot, however it was started, the server is checked again automatically after
about three minutes, so the sensors and the repair notice show the new state.

## Reboot monitoring, events & notifications

**Reboot monitoring**: after every reboot command (button, "Update and reboot",
repair notice, maintenance action) the integration checks after about three
minutes, and then every minute for up to 15 minutes, whether the server is
back. The reboot only counts as successful once

1. the server is reachable over SSH,
2. its boot time is later than before the reboot (otherwise the command was
   blocked, e.g. by an inhibitor), and
3. on Proxmox VE, all autostart guests are running (see below).

If that doesn't happen within the 15 minutes, there is a failure event and a
notification with the specific reason. Meanwhile,
`binary_sensor.<server>_reachable` has the attribute `rebooting: true`.

If Home Assistant itself runs on the rebooted Proxmox host, monitoring ends
when Home Assistant restarts; the entities are refreshed when the integration
loads again.

**Events**: every action fires a Home Assistant event called
`server_updater_event`, for example:

```yaml
entry_id: 01J...
server: pve1
action: reboot        # update, reboot, services_restart, container_update,
                      # container_restart, container_stop, container_start,
                      # image_prune
success: false
error: "Autostart guests are not running: VM 101 (dns)"
container: null       # the container name for container actions
```

`error` is in the language Home Assistant is set to. Depending on the action
there are further fields (`packages`, `services`, `excluded_services`,
`reclaimed`). Example automation that sends a push message on failures:

```yaml
triggers:
  - trigger: event
    event_type: server_updater_event
    event_data:
      success: false
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "{{ trigger.event.data.server }}: {{ trigger.event.data.action }} failed"
      message: "{{ trigger.event.data.error }}"
```

**Notifications**: when an action fails, a notification also appears in Home
Assistant (the bell in the sidebar). If the same action succeeds later, it
disappears automatically. You can turn this off in the server's options ("Show
a Home Assistant notification on failures"); the event is still fired.

## Restarting services (needrestart)

After library updates (e.g. OpenSSL, libc), services often keep running with
the old version in memory. That doesn't need a full reboot; restarting the
affected services is enough. This requires
[`needrestart`](https://github.com/liske/needrestart) on the server. **Ubuntu
includes it by default, Debian and Proxmox VE don't:**

```bash
apt install needrestart
```

The integration then finds the affected services at every check with
`needrestart -b`. The `Services to restart` sensor and the `Restart services`
button appear by themselves at the next check after installing it (no reload
needed).

The button restarts the services with `systemctl restart`, **except** those
whose restart would end sessions or affect guests/containers: `dbus`,
`systemd-*`, `user@*`, `getty@*`, display managers, `docker`/`containerd`
(would stop all containers), `pve-guests`, `lxc*`, `qemu-server`, `pve-ha-*`.
These are listed in the `excluded_services` attribute. The button is only
available when there is at least one service it may restart.

If such services that only a reboot updates are pending, the server counts as
**needing a reboot**: `Reboot required` turns on (attribute
`services_requiring_reboot`), and the "reboot required" notice appears under
*Settings → Repairs*, as for kernel updates. It reboots the server with one
click on *Submit*. The maintenance action with `reboot: if_required` then
reboots the server too.

## Proxmox VE: autostart guests

**Clean shutdown**: when the host reboots, Proxmox VE itself shuts down all
guests in an orderly way (the `pve-guests` service, in reverse start order and
with the shutdown timeouts set per guest under *Options → Start/Shutdown
order*). The integration uses the normal `reboot` for this and doesn't
intervene; if you need longer timeouts, set them there on the guest.

**Check after booting**: on Proxmox VE hosts, the integration reads all VMs and
containers with `pvesh` at every check. It reports through
`binary_sensor.<server>_autostart_guests_stopped` which guests with "Start at
boot" (`onboot: 1`) are not running (templates excluded). The configuration is
only read for stopped guests, so the check stays fast with many guests. After
a reboot, this sensor is part of the reboot monitoring (see above); guests with
a start delay have up to 15 minutes.

This needs `pvesh` with root rights (see
[Sudo configuration](#sudo-configuration)).

## Maintenance action for automations

The action `server_updater.run_maintenance` performs a complete maintenance
run, meant for a scheduled automation ("Sundays at 3 am"). For each server, one
after another:

1. check the current state and install package updates (if any),
2. optionally update Compose containers with an available image update
   (`update_containers`),
3. optionally remove unused Docker images (`prune_images`),
4. check again and reboot depending on `reboot`: `never`, `if_required`
   (default: only when a reboot is needed) or `always`,
5. if no reboot follows: optionally restart outdated services
   (`restart_services`, see needrestart).

Without `servers`, all Linux servers are maintained.
[Windows servers](#windows-server) have to be selected, OPNsense isn't
supported. A failure on one server doesn't stop the others; at the end the action raises an error listing all failed
servers or, with `response_variable`, returns a summary per server:

```yaml
triggers:
  - trigger: time
    at: "03:00:00"
conditions:
  - condition: time
    weekday: sun
actions:
  - action: server_updater.run_maintenance
    data:
      reboot: if_required
      update_containers: true
      restart_services: true
      prune_images: true
    response_variable: maintenance
  - action: notify.mobile_app_my_phone
    data:
      message: >
        {% for s in maintenance.servers %}{{ s.server }}: {{ s.packages_updated }} packages,
        {{ s.containers_updated | count }} containers,
        {{ 'rebooted' if s.rebooted else 'no reboot' }}
        {{ ('ERROR: ' ~ s.error) if s.error else '' }}
        {% endfor %}
```

Only administrators may run this action. That doesn't apply to automations, but
it does to scripts started by a user without administrator rights. The update and
reboot buttons are not affected.

Fields of the summary: `server`, `packages_updated`, `containers_updated`,
`images_pruned`, `services_restarted`, `reboot_required`, `rebooted`, `error`.

> Up to version 0.3.x there was `binary_sensor.<server>_updates_available`
> instead. It was removed in 0.4.0; its registry entry is cleaned up
> automatically at startup.

## Docker container updates

If Docker runs on the server, the integration also takes an inventory of the
running containers and checks whether a newer version of their image is
available, e.g. for a Caddy container or your own images built by GitHub Actions
workflows (GHCR).

**How detection works:**

1. When the integration first loads (and through the `Rescan containers`
   button), `docker ps -a`/`docker inspect` is run over SSH to find the
   containers and their image references. Included are running containers, and
   stopped ones that are meant to run (restart policy `always`,
   `unless-stopped` or `on-failure`) or were already known. A container stopped
   from Home Assistant can therefore still be controlled, while old finished
   one-off containers don't get a device. This scan does **not** run at every
   regular check, only at startup or when you press the button, so newly
   deployed containers are found without searching the whole server each time.
2. For each container found, Home Assistant itself (not over SSH) asks the
   container registry (Docker Hub, GHCR or any other registry that allows
   anonymous Docker Registry v2 requests) for the current manifest digest of
   the tag in use, and compares it with the image running locally. This happens
   at every regular check (see the polling interval in the options).
3. An `update` entity is only created for the container **if this comparison is
   reliably possible**. No update entity is created for: containers whose image
   is pinned to an exact digest instead of a tag; images from private registries
   or ones that need a login; or locally built images without a known registry
   origin (e.g. created with `docker build` / Compose `build:`, which lack the
   `RepoDigest` needed for the comparison). If a container is gone at the next
   rescan, its entity and device are removed automatically.

Entities and devices are tied to the **container name**, not the container ID.
If a container is recreated (update through the install button, `docker compose
up --force-recreate`, …), it gets a new ID but keeps its name, entity and entity
ID. Orphaned entities/devices from older versions (≤ 0.3.0, which were still
tied to the container ID and so created duplicates such as `update.<name>_2`)
are removed automatically at the first successful scan after the update.

**Controlling containers**: every container found gets its own device, including
those without an `update` entity (e.g. locally built images), with

- a `Restart` button (`docker restart <name>`; the container keeps its ID and
  configuration, so no rescan is needed), and
- a `Running` switch (`docker start`/`docker stop`). Attributes: `state` (e.g.
  `running`, `exited`) and `status` (e.g. `Up 3 hours`).

The run state is read at every regular check with a single `docker ps -a` over
SSH (and right after each action of its own). If the server isn't reachable at
that point, the switch becomes `unavailable`; the `update` entities (registry
check) are not affected.

**Cleaning up images**: the server's `Prune unused images` button runs `docker
image prune -f`, which removes untagged images such as those left behind by
updates. Tagged images that aren't currently in use are kept. The reclaimed
space is shown in the log and in the event (`reclaimed`).

Each `update` entity shows the (shortened) digests as the installed/latest
version and, if the image has the OCI label
`org.opencontainers.image.source` (usually set automatically by GitHub Actions
builds), a link to the source repository.

**The install button is only for containers managed by Docker Compose**: when
Docker Compose (v2, `docker compose ...`) creates a container, it automatically
adds the container labels `com.docker.compose.service` and
`com.docker.compose.project.config_files` (the path to `docker-compose.yml`).
They are read from `docker inspect <container>`; the entity's `compose_service`
attribute shows the recognized service. If the labels are present **and** the
Compose file still existed at the recorded path on the server at the last scan,
the `update` entity gets an install button. Clicking it runs:

```bash
docker compose -f <config_files> [--project-directory <working_dir>] pull <service>
docker compose -f <config_files> [--project-directory <working_dir>] up -d <service>
```

This recreates the container from the original Compose file, so volumes,
networks and environment variables are carried over correctly, unlike with a
reconstructed `docker run` line. A rescan follows automatically after the
update. For containers without these labels (plain `docker run`, or Compose v1
with the separate `docker-compose` binary) the entity is purely informational,
as described above. Recreating a container automatically without its complete
original configuration is deliberately not implemented: the risk of a wrongly
reconstructed configuration (missing volumes/networks/env) would be too high,
especially for central services such as a reverse proxy.

**Requirements**: access to the `docker` CLI through the same SSH user (or
`sudo`, if enabled) as for package updates, and an internet connection *from
Home Assistant* to the registry (not from the target server). The install button
also needs Docker Compose v2 on the server, and the Compose file must be
reachable at the path Docker recorded when the container was created.

## Windows Server

Searches for and installs Windows updates, plus reboot, "Reboot required",
"Reachable" and "Last boot". There are no Docker features for Windows.

**Windows Server 2019, 2022 and 2025** are supported, with and without a domain.
Server 2016 is likely to work too, but isn't tested: Microsoft's support ends on
January 12, 2027.

The integration uses WinRM (Windows Remote Management), which is enabled on
Windows Server by default. Nothing has to be installed on the server. If WinRM
was turned off, run this in PowerShell as an administrator:

```powershell
Enable-PSRemoting -Force
```

**Setup**

1. Choose an account with administrator rights on the server. In a domain, that
   is best a dedicated domain account in the "Administrators" group of the
   servers in question.
2. In Home Assistant choose *Add integration → Server Updater → Windows Server*.
   Username: `user` for a local account, `DOMAIN\user` or `user@domain` for a
   domain account.

**Local account other than "Administrator"**: Windows strips such accounts of
their administrator rights when they log in over the network. This can be turned
off in PowerShell as an administrator. It then applies to all local
administrator accounts and all remote access to this server, so only do it with
strong passwords:

```powershell
New-ItemProperty HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System -Name LocalAccountTokenFilterPolicy -Value 1 -PropertyType DWord -Force
```

**HTTP or HTTPS**: login and content are encrypted over HTTP (port 5985) as well
(NTLM). But only HTTPS (port 5986) with a certificate Home Assistant trusts can
verify the server's identity. HTTPS has to be set up on the server first. In
domains that forbid NTLM, logging in doesn't work, as Kerberos isn't supported.

**Behaviour**

- **Versions** are Windows build numbers, e.g. `20348.4171`. If an update names
  the new build, that is the latest version; otherwise it shows the number of
  updates, e.g. `20348.4171 (+1 update)`. The release notes link to the KB
  articles.
- **Update source** is the one configured on the server. A WSUS therefore still
  applies; only what is approved there is shown.
- **Neither shown nor installed**: drivers, optional updates (including
  previews), upgrades to a new Windows version, and Microsoft Defender's
  signatures, which Windows keeps up to date by itself.
- **Installation**: Windows doesn't allow it from a remote session. The
  integration therefore creates the scheduled task `HA Server Updater`, which
  runs as SYSTEM and removes itself afterwards. It keeps running if the
  connection drops or Home Assistant restarts. Its outcome is stored in the
  registry under `HKLM\SOFTWARE\HA Server Updater`.
- **Reboots** only happen on request: through the "Reboot" and "Update and
  reboot" buttons, the repair notice or the maintenance action. Windows completes
  updates while shutting down and booting, so
  [reboot monitoring](#reboot-monitoring-events--notifications) waits up to an
  hour here.
- **Maintenance action**: `run_maintenance` only includes Windows servers selected
  under `servers`. Rebooting a domain controller or Hyper-V host affects other
  systems too and shouldn't happen in passing.
- If the search fails, the entity becomes "unavailable" instead of wrongly
  reporting "up to date".

## OPNsense

For OPNsense firewalls there is deliberately only the minimum: **one** `update`
entity, "Firmware", which shows and installs updates. No other sensors, buttons
or container features.

The integration uses OPNsense's firmware API over HTTPS; SSH doesn't need to be
enabled on the firewall.

**Setup**

1. In OPNsense, under *System → Access → Users*, create a dedicated user and
   give it only the `System: Firmware` privilege.
2. Create an API key for that user. The downloaded file contains `key` and
   `secret`.
3. In Home Assistant choose *Add integration → Server Updater → OPNsense
   firewall* and enter the address, port, key and secret. With a self-signed
   certificate (OPNsense's default), turn off "Verify TLS certificate": the
   firewall's identity is then not checked. A certificate Home Assistant trusts
   is safer.

**Behaviour**

- **Latest version** is the new OPNsense version, e.g. `26.1.11_10`. If only
  other packages are updated, it shows the installed version with the number
  of packages, e.g. `26.1.11_10 (+3 packages)`.
- **Automatic reboot**: if an update contains a new kernel or base system,
  OPNsense **reboots by itself** after installing it. The API can't prevent
  that. The entity warns about it beforehand; afterwards
  [reboot monitoring](#reboot-monitoring-events--notifications) takes over
  (it checks that the API is reachable again).
- **Major upgrades** (e.g. 25.7 → 26.1) are never installed, only shown in the
  `major_upgrade` attribute. They belong in the OPNsense web interface, after a
  backup.
- **Maintenance action**: `run_maintenance` skips OPNsense. For automations,
  use `update.install` on the entity instead.
- If the firewall can't check its mirror, the entity becomes "unavailable"
  instead of wrongly reporting "up to date".

The `System: Firmware` privilege also allows installing packages and rebooting
the firewall. Protect the key and secret accordingly.

## Installation

### Through HACS (recommended)

This repository isn't in the HACS default store (yet), so it has to be added
once as a custom repository:

[![Add to HACS as a custom repository](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Internerd&repository=ha-server-updater&category=integration)

Or manually:

1. HACS → Integrations → menu (⋮) → "Custom repositories"
2. Add the URL `https://github.com/Internerd/ha-server-updater` with type
   "Integration"
3. Install "Server Updater" and restart Home Assistant

HACS automatically shows new
[GitHub releases](https://github.com/Internerd/ha-server-updater/releases) as an
update (see [CHANGELOG.md](CHANGELOG.md)).

### Manually

Copy `custom_components/server_updater` into the `custom_components` directory
of your Home Assistant configuration and restart Home Assistant. With a manual
installation, HACS doesn't notify you about updates.

## Setup

Settings → Devices & services → Add integration → "Server Updater" → "Linux
server" (see also [Windows Server](#windows-server) and [OPNsense](#opnsense)).
Everything is on a single page, so if the connection test fails you can correct individual
fields and submit again without starting over:

- **Name, host/IP, SSH port, username**
- **Password** and/or **private SSH key**, pasted or as the path to a key file
  (at least one of them is required; if a key is given, it is preferred)
- **Sudo**: whether to run commands with `sudo` (usually needed for updates and
  reboots, except when logging in as `root`), and optionally a sudo password

**Pasting a private SSH key**: on the machine that holds the key, print the
contents of the private key file, e.g.:

```bash
cat ~/.ssh/id_ed25519
```

and paste the **entire text** into the "Private SSH key" field, including the
first line `-----BEGIN ... PRIVATE KEY-----` and the last line `-----END ...
PRIVATE KEY-----`. Don't use the `.pub` file, which is the public key. If the key
is protected by a passphrase, enter it in the "Key passphrase" field, otherwise
leave that empty. The matching public key must already be in the target server's
`~/.ssh/authorized_keys` for the given user.

**A key file instead of pasting**: alternatively, enter the path to a key file on
the Home Assistant system; relative paths start at the configuration folder. The
file is read on every connection, so the key doesn't end up in Home Assistant's
storage and can be replaced without reconfiguring anything. If the file is in the
configuration folder, it is included in its backups.

After submitting, a separate step shows the server's fingerprint (see
[SSH host key](#ssh-host-key)).

If the connection test fails, the form shows the specific error (e.g. timeout,
wrong password, invalid key) and keeps all values already entered.

Set up each further server through "Add integration" again.

### Changing the IP address or credentials

If the host/IP, port, user, password, key or sudo settings change, you don't
have to delete the server: Settings → Devices & services → Server Updater → menu
(⋮) of the entry → **"Reconfigure"**. The fields for password, key, passphrase
and sudo password are empty there; **leaving them empty keeps the stored
value**. Only the path to the key file is shown; clearing it removes it. The connection is tested before saving; entities, history and
automations are kept.

If the login is rejected later (e.g. because the password was changed on the
server), Home Assistant automatically starts a **reauthentication** (shown under
Devices & services), where you can correct the credentials directly.

### SSH host key

When you add a server, the integration shows the **fingerprint** of its SSH host
key. Compare it with the output of the command shown along with it on the server,
e.g.:

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

and only confirm if it matches. No credentials are sent before that. Entries from
versions before 0.7.0 remember the key at their first check.

After that, every connection with a different host key is refused **before** any
passwords are sent. This protects against man-in-the-middle attacks, and against
sending credentials to the wrong machine when an IP address has been reassigned.
If the key changed for a legitimate reason (reinstallation, or the new IP points to
another server), reauthentication and "Reconfigure" ask in the same way.

In the options of each config entry you can change the polling interval
(default: 6 hours) and whether `apt-get update` runs before each check.
While Home Assistant starts, the first check skips `apt-get update` and the
Docker scan, so that the start isn't held up. The Docker scan then runs in the
background, and a full check follows once Home Assistant has started.

## Sudo configuration

The update and reboot buttons usually need root access on the target server.
There are two ways to provide it:

**Option A: store a sudo password in the config flow**
The password is passed with `sudo -S` for every privileged command.

**Option B: NOPASSWD in sudoers (recommended)**
Leave the sudo password field empty and instead allow exactly the commands the
integration runs. Enter this with `visudo -f /etc/sudoers.d/ha-server-updater`,
and replace `ha_updater` in the last line with the username configured in Home
Assistant:

```
# Updates and reboot
Cmnd_Alias HA_UPDATE = /usr/bin/apt-get --version, \
    /usr/bin/apt-get update -qq, \
    /usr/bin/apt-get update -qq -o Acquire\:\:http\:\:No-Cache\=true, \
    /usr/bin/systemd-run --quiet --unit\=server-updater-upgrade.service --property\=RemainAfterExit\=yes --property\=KillMode\=process --setenv\=DEBIAN_FRONTEND\=noninteractive --setenv\=LC_ALL\=C.UTF-8 /usr/bin/apt-get -y -o Dpkg\:\:Options\:\:\=--force-confold dist-upgrade, \
    /usr/bin/systemctl stop server-updater-upgrade.service, \
    /usr/bin/systemctl reset-failed server-updater-upgrade.service, \
    /usr/bin/journalctl --unit\=server-updater-upgrade.service --lines\=20 --output\=cat --no-pager, \
    /usr/bin/apt-get -y -o Dpkg\:\:Options\:\:\=--force-confold dist-upgrade, \
    /usr/sbin/reboot ""
# Services using outdated libraries (only with needrestart)
Cmnd_Alias HA_SERVICES = /usr/sbin/needrestart -b, /usr/bin/systemctl restart *
# Checking autostart guests (Proxmox VE only)
Cmnd_Alias HA_PROXMOX = /usr/bin/pvesh get *

ha_updater ALL=(root) NOPASSWD: HA_UPDATE, HA_SERVICES, HA_PROXMOX
```

Lines you don't need can stay, or be removed together with their name in the
last line. If a permission is missing, that feature stays empty or reports an
error; everything else keeps working.

`sudo-rs` (the default in newer Ubuntu releases) doesn't support the wildcard `*`
in arguments. Restarting services requires a sudo password there (option A);
everything else works with this rule.

> **Please replace the rule from versions before 0.11.0.** The former
> recommendation `NOPASSWD: /usr/bin/apt-get, /usr/sbin/reboot` still works, but
> options of `apt-get` let the user run any command as root with it. Also,
> updates then don't run independently of the SSH connection (see
> [Technical background](#technical-background)).

**Docker** (inventory, install, restart/start/stop, pruning images) additionally
needs `/usr/bin/docker` in the last line, or membership in the `docker` group.
Both amount to full root access.

## Requirements on the target server

- Debian, Ubuntu or Proxmox VE (apt-based); see also
  [Windows Server](#windows-server) and [OPNsense](#opnsense). Derivatives
  with `apt-get`, such as Raspberry Pi OS, work too. Adding a server without
  `apt-get` is refused; if a server loses it later (e.g. reinstalled with
  another distribution), its checks fail and a notice appears under
  Settings > Repairs.
- A reachable SSH server
- `sudo` installed, if `use_sudo` is enabled
- Optional, for Docker container updates: Docker installed and reachable over SSH
  (see [Docker container updates](#docker-container-updates))

## Security notes

- A private SSH key with a passphrase is preferable to a password alone.
- Keep the sudoers entry as narrow as possible (see above) instead of granting
  unrestricted `NOPASSWD: ALL`.
- As usual, Home Assistant stores the credentials in its configuration storage.
  When reconfiguring, stored passwords/keys are not sent back to the interface.
- The SSH host key is confirmed when adding a server and checked on every
  connection from then on (see [SSH host key](#ssh-host-key)). Only the credentials entered in
  the integration are used: no keys, SSH agent or `~/.ssh/config` of the Home
  Assistant host.
- Values from the target server (container, image, Compose and service names) are
  shell-escaped before being used in commands.

## Technical background

For each check or update, the integration briefly connects to the target server
over SSH ([asyncssh](https://asyncssh.readthedocs.io/)); it doesn't keep a
permanent connection. Since Debian, Ubuntu and Proxmox VE are all based on
`apt`, the same commands are used for all three (`apt list --upgradable`,
`apt-get dist-upgrade`, `/var/run/reboot-required`).

On the server, updates run as a systemd unit of their own,
`server-updater-upgrade.service`, and therefore independently of the SSH
connection. If that breaks or Home Assistant restarts, the update still runs to
completion; the integration reconnects and reports the result. For "Update and
reboot", the reboot is made up for as well, provided the update was started no
more than two hours ago. An interrupted maintenance action, however, is not
continued. Without systemd or the required sudo permission, the update runs in
the SSH session, as it did up to 0.10.

## Troubleshooting

**The "Services to restart" sensor / "Restart services" button is missing**
- They only appear once `/usr/sbin/needrestart` exists on the server: run
  `apt install needrestart`; they then appear at the next check

**"Autostart guests stopped" is `unknown`**
- `pvesh` couldn't be read, usually because the sudo permission for
  `/usr/bin/pvesh` is missing (see Sudo configuration)

**A reboot is reported as failed although the server is running**
- The reason is in the notification and the event: "not reachable" (the server
  takes longer than 15 minutes), "Boot time unchanged" (the `reboot` command
  wasn't carried out, e.g. a missing sudo permission or a systemd inhibitor), or
  a list of guests that didn't start

**"Failed to connect" in the config flow**
- Check host/port/firewall (try `ssh <user>@<host> -p <port>` manually)
- With key authentication: paste the contents of the *private* key file (not the
  `.pub` file); the format must be supported by
  [asyncssh](https://asyncssh.readthedocs.io/)'s OpenSSH or PEM parsers
- With sudo enabled and no sudo password stored, the server needs a matching
  `NOPASSWD` sudoers entry (see above), otherwise the sudo test in
  `async_test_connection` fails

**`apt-get update` fails / the package list seems outdated**
- This is only logged as a warning, and the check continues with the existing
  package list. The cause is usually missing root rights (see Sudo configuration)
  or no internet access on the target server
- You can turn it off in the options of the config entry ("Refresh package list
  before each check")

**"The upgrade was interrupted"**
- The server was restarted, or the update was ended there, before it was
  finished. Run `sudo dpkg --configure -a` on the server, then start the update
  again
- `journalctl --unit=server-updater-upgrade.service` shows the output of the last
  update

**The update/reboot button doesn't visibly react**
- The operation deliberately runs in the background (it can take several minutes
  with many updates). Progress and result are shown on the `System packages`
  entity (you can also use "Install" there directly). Details are in the Home
  Assistant log (Settings → System → Logs, filter `server_updater`)
- While an update is running, the button is `unavailable` to prevent pressing it
  twice

**Entities stay `unavailable` after a reboot**
- The integration checks the server about three minutes after the reboot command
  and then every minute for up to 15 minutes. If the server takes even longer,
  the sensors are refreshed at the next regular check or after manually reloading
  the integration

**The "reboot required" repair notice doesn't disappear on Proxmox VE**
- The notice compares the running kernel with the newest one under `/boot`. If an
  older kernel is deliberately pinned with `proxmox-boot-tool kernel pin`, the
  notice stays; remove the newer kernels you don't need, or unpin
- The attributes `running_kernel`/`newest_kernel` of
  `binary_sensor.<server>_reboot_required` show the comparison

**No `update` entities for Docker containers although some are running**
- This is expected if the registry can't be queried anonymously (private image),
  the image is pinned to a digest instead of a tag, or it was built locally
  without a registry origin; see
  [Docker container updates](#docker-container-updates)
- Try `docker ps`/`docker inspect` on the server manually with the configured SSH
  user (or `sudo docker ...`)
- After deploying new containers, press the `Rescan containers` button

**Duplicate container entities (`update.<name>_2`, `_3`, …)**
- These were created in versions ≤ 0.3.0 each time a container was recreated.
  From 0.3.1 they are removed at the first successful scan; afterwards, rename the
  newly created entity to `update.<name>` if it still has a suffix (check your
  automations/dashboards)

**An `update` entity has no install button**
- Check the `compose_service` attribute: if it is empty, the container wasn't
  recognized as a Compose service
- This is expected for containers without Docker Compose (v2) or with an outdated
  Compose file path (e.g. after moving the stack). After fixing it, press `Rescan
  containers` once so the path is checked again
- Try `docker compose -f <path> config` manually with the configured SSH user to
  narrow down permission/path problems

**Installing fails**
- The error in the Home Assistant log (`server_updater`) contains the output of
  `docker compose pull`/`up -d`; the cause is usually a permission or network
  problem on the server itself

Please report other problems as an
[issue](https://github.com/Internerd/ha-server-updater/issues/new/choose).

## Add-on vs. integration

This is implemented as a Home Assistant integration because that is the most
direct way to provide entities, supports several servers through normal config
entries, and needs no additional container. A separate Supervisor add-on would
only be additional, redundant infrastructure for the same features (its own
container, and connecting the entities through MQTT/REST), but could be added if
needed.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for
the development setup, tests and the release process. Changes are recorded in
[CHANGELOG.md](CHANGELOG.md). Please report security issues as described in
[SECURITY.md](SECURITY.md).

## Thanks

Many thanks to Graham Crockford
([badgerwithagun](https://github.com/badgerwithagun)) for most of the translation,
the English README and developing the integration further in a
[fork](https://github.com/badgerwithagun/ha-server-updater). The ideas for much of
what is new in 0.11.0 come from there, too: confirming the host key, updates
independent of the SSH connection, the narrow sudoers rule, key files and several
fixes.

## Legal & AI notice

This project is licensed under the [MIT license](LICENSE). It was developed with
the help of an AI assistant (Claude Code), is an independent community project
not affiliated with Home Assistant, Debian, Ubuntu, Proxmox, OPNsense or
Microsoft, and accepts no liability for actions on your servers. Details, the
licenses of the dependencies (including
[asyncssh](https://github.com/ronf/asyncssh) and
[pypsrp](https://github.com/jborean93/pypsrp)) and the full disclaimer are in [NOTICE.md](NOTICE.md).
