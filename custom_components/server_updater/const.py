"""Constants for the Server Updater integration."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "server_updater"

PLATFORMS = ["binary_sensor", "button", "sensor", "switch", "update"]
# OPNsense firewalls only get the firmware update entity.
OPNSENSE_PLATFORMS = ["update"]
# Everything but container switches.
WINDOWS_PLATFORMS = ["binary_sensor", "button", "sensor", "update"]

# Config / options keys not already provided by homeassistant.const
CONF_PRIVATE_KEY = "private_key"
CONF_PRIVATE_KEY_PASSPHRASE = "private_key_passphrase"
# Read from this file on every connection instead of storing the key.
CONF_PRIVATE_KEY_FILE = "private_key_file"
CONF_USE_SUDO = "use_sudo"
CONF_SUDO_PASSWORD = "sudo_password"
CONF_REFRESH_APT_CACHE = "refresh_apt_cache"
CONF_SCAN_INTERVAL_MINUTES = "scan_interval_minutes"
CONF_NOTIFY_ON_FAILURE = "notify_on_failure"
# The server's pinned SSH host key (OpenSSH public key format).
CONF_HOST_KEY = "host_key"
# Kind of system; entries without it are apt-based Linux servers.
CONF_SYSTEM = "system"
SYSTEM_OPNSENSE = "opnsense"
SYSTEM_WINDOWS = "windows"
CONF_API_SECRET = "api_secret"
# Set from starting an upgrade until its outcome is known, so that it can still
# be reported (and the server rebooted) if Home Assistant restarts meanwhile.
CONF_PENDING_UPGRADE = "pending_upgrade"
# Config flow only: confirm the host key shown to the user.
CONF_ACCEPT_HOST_KEY = "accept_new_host_key"

DEFAULT_PORT = 22
DEFAULT_OPNSENSE_PORT = 443
DEFAULT_WINRM_PORT = 5985
DEFAULT_WINRM_SSL_PORT = 5986
DEFAULT_USE_SUDO = True
DEFAULT_REFRESH_APT_CACHE = True
DEFAULT_NOTIFY_ON_FAILURE = True

DEFAULT_SCAN_INTERVAL = timedelta(hours=6)
MIN_SCAN_INTERVAL_MINUTES = 15

CONNECT_TIMEOUT = 15
COMMAND_TIMEOUT = 60
UPDATE_TIMEOUT = 1800
# Upgrades run as this transient systemd unit, independent of the SSH session.
UPGRADE_UNIT = "server-updater-upgrade.service"
UPGRADE_POLL_INTERVAL = 5
# Keep trying to reach the server again for this long during an upgrade.
UPGRADE_RECONNECT_TIMEOUT = 900
UPGRADE_UNIT_TIMEOUT = 7200
REBOOT_TIMEOUT = 20
# The boot time is calculated from the uptime, so it varies slightly.
BOOT_TIME_TOLERANCE = 60
# After a reboot, wait before re-checking the server so the check doesn't
# run against the still shutting-down (or not yet booted) system.
REBOOT_REFRESH_DELAY = 180
# If the server isn't back (reachable, booted anew, autostart guests running)
# at the first check, keep re-checking at this interval until the timeout.
REBOOT_RETRY_INTERVAL = 60
REBOOT_WATCH_TIMEOUT = 900
# Windows completes the installation of updates while shutting down and booting.
WINDOWS_REBOOT_WATCH_TIMEOUT = 3600
CONTAINER_RESTART_TIMEOUT = 180
NEEDRESTART_TIMEOUT = 120
SERVICE_RESTART_TIMEOUT = 300
# Wait before retrying a dist-upgrade whose package downloads failed, giving
# a mirror that is mid-sync a moment to catch up.
APT_FETCH_RETRY_DELAY = 30
REGISTRY_TIMEOUT = 15
REGISTRY_MAX_REDIRECTS = 5

MAX_PACKAGE_ATTRIBUTE = 50
MAX_REBOOT_PACKAGES_IN_ISSUE = 10

ATTR_REBOOT_PACKAGES = "reboot_required_packages"
ATTR_RUNNING_KERNEL = "running_kernel"
ATTR_NEWEST_KERNEL = "newest_kernel"
ATTR_SERVICES = "services"
ATTR_EXCLUDED_SERVICES = "excluded_services"
ATTR_SERVICES_REQUIRING_REBOOT = "services_requiring_reboot"
ATTR_GUESTS = "guests"
ATTR_REBOOTING = "rebooting"
ATTR_MAJOR_UPGRADE = "major_upgrade"

# Fired for every action (update, reboot, container/service operations) with
# its outcome, so automations can e.g. forward failures to a phone.
EVENT_SERVER_UPDATER = f"{DOMAIN}_event"

# Services needrestart may list but that must not be restarted automatically:
# restarting them would end sessions (dbus, logind, getty, user@), stop all
# containers (docker, containerd) or touch the guests' lifecycle on Proxmox VE.
SERVICE_RESTART_EXCLUDE_PATTERNS = (
    r"dbus.*",
    r"systemd-.*",
    r"user@.*",
    r"(serial-)?getty@.*",
    r"(gdm|lightdm|sddm|display-manager).*",
    r"(docker|containerd)\.service",
    r"pve-guests\.service",
    r"(lxc|lxcfs|qemu-server|pve-ha-.*)(@.*)?\.service",
)

SERVICE_RUN_MAINTENANCE = "run_maintenance"
REBOOT_NEVER = "never"
REBOOT_IF_REQUIRED = "if_required"
REBOOT_ALWAYS = "always"

# Labels Docker Compose (v2) sets automatically on containers it creates.
COMPOSE_LABEL_PREFIX = "com.docker.compose."
COMPOSE_SERVICE_LABEL = f"{COMPOSE_LABEL_PREFIX}service"
COMPOSE_CONFIG_FILES_LABEL = f"{COMPOSE_LABEL_PREFIX}project.config_files"
COMPOSE_WORKING_DIR_LABEL = f"{COMPOSE_LABEL_PREFIX}project.working_dir"
