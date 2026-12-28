"""Config flow for the Server Updater integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from collections.abc import Callable, Mapping

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)

try:  # Home Assistant 2025.8+
    from homeassistant.config_entries import OptionsFlowWithReload as _OptionsFlowBase

    OPTIONS_FLOW_RELOADS = True
except ImportError:  # pragma: no cover - older Home Assistant
    _OptionsFlowBase = OptionsFlow
    OPTIONS_FLOW_RELOADS = False
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_load_integrations

from .const import (
    CONF_ACCEPT_HOST_KEY,
    CONF_API_SECRET,
    CONF_HOST_KEY,
    CONF_NOTIFY_ON_FAILURE,
    CONF_PENDING_UPGRADE,
    CONF_PRIVATE_KEY,
    CONF_PRIVATE_KEY_FILE,
    CONF_PRIVATE_KEY_PASSPHRASE,
    CONF_REFRESH_APT_CACHE,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_SUDO_PASSWORD,
    CONF_SYSTEM,
    CONF_USE_SUDO,
    DEFAULT_NOTIFY_ON_FAILURE,
    DEFAULT_OPNSENSE_PORT,
    DEFAULT_PORT,
    DEFAULT_REFRESH_APT_CACHE,
    DEFAULT_USE_SUDO,
    DEFAULT_WINRM_PORT,
    DEFAULT_WINRM_SSL_PORT,
    DOMAIN,
    MIN_SCAN_INTERVAL_MINUTES,
    SYSTEM_OPNSENSE,
    SYSTEM_WINDOWS,
)
from .coordinator import key_file_path
from .opnsense import OPNsenseConnection
from .ssh_client import (
    ServerAuthError,
    ServerConnection,
    ServerHostKeyError,
    ServerUnsupportedError,
    ServerUpdaterError,
    async_fetch_host_key,
    host_key_file,
    host_key_fingerprint,
)
from .texts import async_error_text
from .windows import WindowsConnection

# Secrets are never sent back to the form; leaving them empty when
# reconfiguring keeps the stored value.
SECRET_KEYS = (
    CONF_PASSWORD,
    CONF_PRIVATE_KEY,
    CONF_PRIVATE_KEY_PASSPHRASE,
    CONF_SUDO_PASSWORD,
    CONF_API_KEY,
    CONF_API_SECRET,
)


_LOGGER = logging.getLogger(__name__)


class ServerUpdaterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for one server.

    Everything lives on a single form so a failed connection test can be
    corrected and resubmitted in place, instead of forcing the user through
    a multi-step wizard with no way back.

    A server's SSH host key is never accepted silently, neither on first
    contact nor if it differs from the pinned one: a separate step shows its
    fingerprint (fetched without sending any credentials), and only the key
    confirmed there is used to log in.
    """

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        # Host key shown to the user, and the one they confirmed, each with the
        # address it belongs to.
        self._offered_host_key: tuple[str, int, str] | None = None
        self._confirmed_host_key: tuple[str, int, str] | None = None

    # --- new server ------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["linux", "windows", "opnsense"])

    async def async_step_linux(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self._show_linux_form()
        self._data = dict(user_input)
        self._data[CONF_PORT] = int(self._data[CONF_PORT])
        if error := self._auth_error(self._data):
            return self._show_linux_form({"base": error})
        await self.async_set_unique_id(self._unique_id(self._data))
        self._abort_if_unique_id_configured()
        return await self._async_connect_and_finish()

    def _show_linux_form(
        self,
        errors: dict[str, str] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="linux",
            data_schema=vol.Schema(
                {
                    **self._connection_fields(self._data),
                    **self._credential_fields(self._data),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    # --- reconfigure (address, credentials, sudo) ------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_SYSTEM) == SYSTEM_OPNSENSE:
            return await self.async_step_reconfigure_opnsense()
        if entry.data.get(CONF_SYSTEM) == SYSTEM_WINDOWS:
            return await self.async_step_reconfigure_windows()
        if user_input is None:
            self._data = {**entry.data, CONF_NAME: entry.title}
            return self._show_reconfigure_form()
        self._data = self._merge(entry.data, user_input)
        self._data[CONF_PORT] = int(self._data[CONF_PORT])
        if error := self._change_error(entry, user_input):
            return self._show_reconfigure_form({"base": error})
        return await self._async_connect_and_finish()

    def _show_reconfigure_form(
        self,
        errors: dict[str, str] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    **self._connection_fields(self._data),
                    **self._credential_fields(self._data, keep_secrets=True),
                }
            ),
            errors=errors,
            description_placeholders={
                "name": self._get_reconfigure_entry().title,
                **(placeholders or {}),
            },
        )

    # --- reauth (login rejected or host key changed) ---------------------

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        if entry_data.get(CONF_SYSTEM) == SYSTEM_OPNSENSE:
            return await self.async_step_reauth_opnsense()
        if entry_data.get(CONF_SYSTEM) == SYSTEM_WINDOWS:
            return await self.async_step_reauth_windows()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        if user_input is None:
            self._data = dict(entry.data)
            return self._show_reauth_form()
        self._data = self._merge(entry.data, user_input)
        if error := self._change_error(entry, user_input):
            return self._show_reauth_form({"base": error})
        return await self._async_connect_and_finish()

    def _show_reauth_form(
        self,
        errors: dict[str, str] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME, default=self._data.get(CONF_USERNAME, "")
                    ): TextSelector(),
                    **self._credential_fields(self._data, keep_secrets=True),
                }
            ),
            errors=errors,
            description_placeholders={
                "name": entry.title,
                "host": f"{entry.data[CONF_HOST]}:{entry.data.get(CONF_PORT, DEFAULT_PORT)}",
                **(placeholders or {}),
            },
        )

    # --- host key ----------------------------------------------------------

    async def async_step_new_host_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_confirm_host_key("new_host_key", user_input)

    async def async_step_changed_host_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_confirm_host_key("changed_host_key", user_input)

    async def _async_offer_host_key(self, step_id: str) -> ConfigFlowResult:
        """Show the fingerprint of the server's current host key."""
        host, port = self._data[CONF_HOST], int(self._data[CONF_PORT])
        try:
            host_key = await async_fetch_host_key(host, port)
        except ServerUpdaterError as err:
            _LOGGER.warning("Couldn't fetch the host key: %s", err)
            return self._show_form(
                {"base": "cannot_connect"}, {"error": async_error_text(self.hass, err)}
            )
        self._offered_host_key = (host, port, host_key)
        return await self._async_confirm_host_key(step_id, None)

    async def _async_confirm_host_key(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        assert self._offered_host_key is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_ACCEPT_HOST_KEY]:
                self._confirmed_host_key = self._offered_host_key
                return await self._async_connect_and_finish()
            errors["base"] = "host_key_not_accepted"
        host, port, host_key = self._offered_host_key
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {vol.Required(CONF_ACCEPT_HOST_KEY, default=False): BooleanSelector()}
            ),
            errors=errors,
            description_placeholders={
                "host": f"{host}:{port}",
                "fingerprint": host_key_fingerprint(host_key),
                "command": f"ssh-keygen -lf {host_key_file(host_key)}",
            },
        )

    # --- OPNsense ----------------------------------------------------------

    async def async_step_opnsense(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_add_system(
            SYSTEM_OPNSENSE,
            user_input,
            lambda data: {
                **self._opnsense_address_fields(data),
                **self._opnsense_credential_fields(data),
            },
        )

    async def async_step_reconfigure_opnsense(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_change_system(
            self._get_reconfigure_entry(),
            "reconfigure_opnsense",
            "reconfigure_successful",
            user_input,
            lambda data: {
                **self._opnsense_address_fields(data),
                **self._opnsense_credential_fields(data, keep_secrets=True),
            },
        )

    async def async_step_reauth_opnsense(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_change_system(
            self._get_reauth_entry(),
            "reauth_opnsense",
            "reauth_successful",
            user_input,
            lambda data: self._opnsense_credential_fields(data, keep_secrets=True),
        )

    # --- Windows Server ----------------------------------------------------

    async def async_step_windows(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_add_system(
            SYSTEM_WINDOWS,
            user_input,
            lambda data: {
                **self._windows_address_fields(data),
                **self._windows_credential_fields(data),
                **self._windows_tls_fields(data),
            },
        )

    async def async_step_reconfigure_windows(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_change_system(
            self._get_reconfigure_entry(),
            "reconfigure_windows",
            "reconfigure_successful",
            user_input,
            lambda data: {
                **self._windows_address_fields(data),
                **self._windows_credential_fields(data, keep_secrets=True),
                **self._windows_tls_fields(data),
            },
        )

    async def async_step_reauth_windows(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_change_system(
            self._get_reauth_entry(),
            "reauth_windows",
            "reauth_successful",
            user_input,
            lambda data: self._windows_credential_fields(data, keep_secrets=True),
        )

    @staticmethod
    def _windows_address_fields(data: Mapping[str, Any]) -> dict:
        return {
            vol.Required(CONF_NAME, default=data.get(CONF_NAME, "")): TextSelector(),
            vol.Required(CONF_HOST, default=data.get(CONF_HOST, "")): TextSelector(),
            vol.Required(CONF_PORT, default=data.get(CONF_PORT, DEFAULT_WINRM_PORT)): vol.All(
                NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
                ),
                vol.Coerce(int),
            ),
        }

    @staticmethod
    def _windows_credential_fields(data: Mapping[str, Any], keep_secrets: bool = False) -> dict:
        """User and password; with keep_secrets, the latter starts empty (= unchanged)."""
        marker = vol.Optional if keep_secrets else vol.Required
        return {
            vol.Required(
                CONF_USERNAME, default=data.get(CONF_USERNAME, "Administrator")
            ): TextSelector(),
            marker(
                CONF_PASSWORD, default="" if keep_secrets else data.get(CONF_PASSWORD, "")
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }

    @staticmethod
    def _windows_tls_fields(data: Mapping[str, Any]) -> dict:
        return {
            vol.Required(CONF_SSL, default=data.get(CONF_SSL, False)): BooleanSelector(),
            vol.Required(
                CONF_VERIFY_SSL, default=data.get(CONF_VERIFY_SSL, True)
            ): BooleanSelector(),
        }

    # --- OPNsense and Windows Server ---------------------------------------

    async def _async_add_system(
        self,
        system: str,
        user_input: dict[str, Any] | None,
        fields: Callable[[Mapping[str, Any]], dict],
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            data = {**user_input, CONF_SYSTEM: system}
            self._data = data
            await self.async_set_unique_id(self._unique_id(data))
            self._abort_if_unique_id_configured()
            errors, placeholders = await self._async_validate_system(data)
            if not errors:
                return self.async_create_entry(title=data[CONF_NAME], data=data)
        return self.async_show_form(
            step_id=system,
            data_schema=vol.Schema(fields(self._data)),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_change_system(
        self,
        entry: ConfigEntry,
        step_id: str,
        reason: str,
        user_input: dict[str, Any] | None,
        fields: Callable[[Mapping[str, Any]], dict],
    ) -> ConfigFlowResult:
        """Change an existing system; empty secrets keep the stored value."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"name": entry.title}
        if user_input is not None:
            data = self._merge(entry.data, user_input)
            self._data = data
            unique_id = self._unique_id(data)
            if self._unique_id_taken(unique_id, entry):
                errors["base"] = "already_configured"
            else:
                errors, extra = await self._async_validate_system(data)
                placeholders.update(extra)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=unique_id,
                    title=user_input.get(CONF_NAME, entry.title),
                    data=data,
                    reason=reason,
                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                fields({**entry.data, CONF_NAME: entry.title, **self._data})
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    def _opnsense_address_fields(data: Mapping[str, Any]) -> dict:
        return {
            vol.Required(CONF_NAME, default=data.get(CONF_NAME, "OPNsense")): TextSelector(),
            vol.Required(CONF_HOST, default=data.get(CONF_HOST, "")): TextSelector(),
            vol.Required(CONF_PORT, default=data.get(CONF_PORT, DEFAULT_OPNSENSE_PORT)): vol.All(
                NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
                ),
                vol.Coerce(int),
            ),
        }

    @staticmethod
    def _opnsense_credential_fields(
        data: Mapping[str, Any], keep_secrets: bool = False
    ) -> dict:
        """Key and secret; with keep_secrets, they start empty (= unchanged)."""
        secret = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
        marker = vol.Optional if keep_secrets else vol.Required
        return {
            marker(key, default="" if keep_secrets else data.get(key, "")): secret
            for key in (CONF_API_KEY, CONF_API_SECRET)
        } | {
            vol.Required(
                CONF_VERIFY_SSL, default=data.get(CONF_VERIFY_SSL, True)
            ): BooleanSelector()
        }

    async def _async_validate_system(
        self, data: Mapping[str, Any]
    ) -> tuple[dict[str, str], dict[str, str]]:
        connection: OPNsenseConnection | WindowsConnection
        if data[CONF_SYSTEM] == SYSTEM_WINDOWS:
            wrong_port = DEFAULT_WINRM_PORT if data[CONF_SSL] else DEFAULT_WINRM_SSL_PORT
            if data[CONF_PORT] == wrong_port:
                return {CONF_PORT: "winrm_port_mismatch"}, {}
            connection = WindowsConnection(self.hass, data)
        else:
            connection = OPNsenseConnection.from_data(self.hass, data)
        # Not loaded yet when the first server is added.
        await async_load_integrations(self.hass, {DOMAIN})
        try:
            await connection.async_test_connection()
        except ServerAuthError as err:
            return {"base": "invalid_auth"}, {"error": async_error_text(self.hass, err)}
        except ServerUpdaterError as err:
            return {"base": "cannot_connect"}, {"error": async_error_text(self.hass, err)}
        return {}, {}

    # --- helpers -----------------------------------------------------------

    @staticmethod
    def _unique_id(data: Mapping[str, Any]) -> str:
        if system := data.get(CONF_SYSTEM):
            return f"{data[CONF_HOST]}:{data[CONF_PORT]}:{system}"
        return f"{data[CONF_HOST]}:{data[CONF_PORT]}:{data[CONF_USERNAME]}"

    def _unique_id_taken(self, unique_id: str, entry: ConfigEntry) -> bool:
        return any(
            other.unique_id == unique_id and other.entry_id != entry.entry_id
            for other in self._async_current_entries(include_ignore=False)
        )

    @staticmethod
    def _auth_error(data: Mapping[str, Any]) -> str | None:
        if data.get(CONF_PRIVATE_KEY) and data.get(CONF_PRIVATE_KEY_FILE):
            return "key_and_key_file"
        if not any(
            data.get(key) for key in (CONF_PASSWORD, CONF_PRIVATE_KEY, CONF_PRIVATE_KEY_FILE)
        ):
            return "auth_required"
        return None

    def _change_error(self, entry: ConfigEntry, user_input: Mapping[str, Any]) -> str | None:
        """Check the input for an existing server, once merged into self._data."""
        if self._data.get(CONF_PRIVATE_KEY_FILE) and not user_input.get(CONF_PRIVATE_KEY):
            # The file replaces a key pasted earlier.
            self._data[CONF_PRIVATE_KEY] = ""
        if error := self._auth_error(self._data):
            return error
        if self._unique_id_taken(self._unique_id(self._data), entry):
            return "already_configured"
        return None

    @staticmethod
    def _merge(stored: Mapping[str, Any], user_input: Mapping[str, Any]) -> dict[str, Any]:
        """Apply form input to stored data; empty secret fields keep the stored value."""
        data = dict(stored)
        if CONF_PRIVATE_KEY_FILE in data:
            # Not a secret, and the frontend leaves out emptied fields.
            data[CONF_PRIVATE_KEY_FILE] = ""
        for key, value in user_input.items():
            if key in SECRET_KEYS and not value:
                continue
            data[key] = value
        return data

    @staticmethod
    def _connection_fields(data: Mapping[str, Any]) -> dict:
        return {
            vol.Required(CONF_NAME, default=data.get(CONF_NAME, "")): TextSelector(),
            vol.Required(CONF_HOST, default=data.get(CONF_HOST, "")): TextSelector(),
            vol.Required(
                CONF_PORT, default=data.get(CONF_PORT, DEFAULT_PORT)
            ): vol.All(
                NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
                ),
                vol.Coerce(int),
            ),
            vol.Required(
                CONF_USERNAME, default=data.get(CONF_USERNAME, "")
            ): TextSelector(),
        }

    @staticmethod
    def _credential_fields(data: Mapping[str, Any], keep_secrets: bool = False) -> dict:
        """Credential fields; with keep_secrets, they start empty (= unchanged)."""

        def secret_default(key: str) -> str:
            return "" if keep_secrets else data.get(key, "")

        password = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
        return {
            vol.Optional(CONF_PASSWORD, default=secret_default(CONF_PASSWORD)): password,
            vol.Optional(
                CONF_PRIVATE_KEY, default=secret_default(CONF_PRIVATE_KEY)
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT, multiline=True)),
            vol.Optional(
                CONF_PRIVATE_KEY_FILE,
                description={"suggested_value": data.get(CONF_PRIVATE_KEY_FILE, "")},
            ): TextSelector(),
            vol.Optional(
                CONF_PRIVATE_KEY_PASSPHRASE,
                default=secret_default(CONF_PRIVATE_KEY_PASSPHRASE),
            ): password,
            vol.Required(
                CONF_USE_SUDO, default=data.get(CONF_USE_SUDO, DEFAULT_USE_SUDO)
            ): BooleanSelector(),
            vol.Optional(
                CONF_SUDO_PASSWORD, default=secret_default(CONF_SUDO_PASSWORD)
            ): password,
        }

    def _show_form(
        self, errors: dict[str, str], placeholders: dict[str, str]
    ) -> ConfigFlowResult:
        """Return to the form this flow started with."""
        if self.source == SOURCE_RECONFIGURE:
            return self._show_reconfigure_form(errors, placeholders)
        if self.source == SOURCE_REAUTH:
            return self._show_reauth_form(errors, placeholders)
        return self._show_linux_form(errors, placeholders)

    def _finish(self) -> ConfigFlowResult:
        data = self._data
        if self.source not in (SOURCE_RECONFIGURE, SOURCE_REAUTH):
            return self.async_create_entry(title=data[CONF_NAME], data=data)
        reconfigure = self.source == SOURCE_RECONFIGURE
        entry = self._get_reconfigure_entry() if reconfigure else self._get_reauth_entry()
        # May have changed while the form was open.
        data.pop(CONF_PENDING_UPGRADE, None)
        if pending := entry.data.get(CONF_PENDING_UPGRADE):
            data[CONF_PENDING_UPGRADE] = pending
        return self.async_update_reload_and_abort(
            entry,
            unique_id=self._unique_id(data),
            title=data[CONF_NAME] if reconfigure else entry.title,
            data=data,
            reason="reconfigure_successful" if reconfigure else "reauth_successful",
        )

    def _trusted_host_key(self) -> str | None:
        """The key confirmed for this address, else the pinned one."""
        if self._confirmed_host_key is not None:
            host, port, host_key = self._confirmed_host_key
            if (host, port) == (self._data[CONF_HOST], self._data[CONF_PORT]):
                return host_key
        return self._data.get(CONF_HOST_KEY)

    async def _async_connect_and_finish(self) -> ConfigFlowResult:
        """Test the connection and save the server with its host key."""
        # Not loaded yet when the first server is added.
        await async_load_integrations(self.hass, {DOMAIN})
        host_key = self._trusted_host_key()
        if not host_key:
            return await self._async_offer_host_key("new_host_key")

        try:
            async with self._build_connection(host_key) as conn:
                await conn.async_test_connection()
        except ServerHostKeyError:
            return await self._async_offer_host_key("changed_host_key")
        except ServerUnsupportedError as err:
            return self._show_form(
                {"base": "unsupported_system"}, {"error": async_error_text(self.hass, err)}
            )
        except ServerUpdaterError as err:
            _LOGGER.warning("Connection test failed: %s", err)
            error = "invalid_auth" if isinstance(err, ServerAuthError) else "cannot_connect"
            return self._show_form({"base": error}, {"error": async_error_text(self.hass, err)})

        self._data[CONF_HOST_KEY] = conn.server_host_key or host_key
        return self._finish()

    def _build_connection(self, host_key: str) -> ServerConnection:
        data = self._data
        return ServerConnection(
            host=data[CONF_HOST],
            port=data[CONF_PORT],
            username=data[CONF_USERNAME],
            password=data.get(CONF_PASSWORD) or None,
            private_key=data.get(CONF_PRIVATE_KEY) or None,
            private_key_passphrase=data.get(CONF_PRIVATE_KEY_PASSPHRASE) or None,
            use_sudo=data.get(CONF_USE_SUDO, DEFAULT_USE_SUDO),
            sudo_password=data.get(CONF_SUDO_PASSWORD) or None,
            host_key=host_key,
            private_key_file=key_file_path(self.hass, data),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ServerUpdaterOptionsFlow()


class ServerUpdaterOptionsFlow(_OptionsFlowBase):
    """Handle options for an existing server entry."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL_MINUTES,
                    default=current.get(CONF_SCAN_INTERVAL_MINUTES, 360),
                ): vol.All(
                    NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL_MINUTES,
                            max=1440,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Coerce(int),
                ),
                vol.Required(
                    CONF_REFRESH_APT_CACHE,
                    default=current.get(
                        CONF_REFRESH_APT_CACHE, DEFAULT_REFRESH_APT_CACHE
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_NOTIFY_ON_FAILURE,
                    default=current.get(
                        CONF_NOTIFY_ON_FAILURE, DEFAULT_NOTIFY_ON_FAILURE
                    ),
                ): BooleanSelector(),
            }
        )
        if self.config_entry.data.get(CONF_SYSTEM):
            # Only apt has a package list to refresh.
            schema = vol.Schema(
                {k: v for k, v in schema.schema.items() if k != CONF_REFRESH_APT_CACHE}
            )
        return self.async_show_form(step_id="init", data_schema=schema)
