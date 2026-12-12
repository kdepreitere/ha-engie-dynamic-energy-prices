"""Config flow for Engie Dynamic Prices."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .api import (
    AuthFlowState,
    EngieApiClient,
    EngieApiError,
    EngieAuthError,
    EngieCommunicationError,
    EngieMfaError,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_MFA_METHOD,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    FORMULA_DEFAULTS,
    FORMULA_KEYS,
    MFA_METHOD_EMAIL,
    MFA_METHOD_SMS,
)

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"


def _formula_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(key, default=defaults.get(key, FORMULA_DEFAULTS[key])): vol.Coerce(float)
            for key in FORMULA_KEYS
        }
    )


def _login_schema(username: str | None = None, mfa_method: str = MFA_METHOD_SMS) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=username or vol.UNDEFINED): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
            ),
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_MFA_METHOD, default=mfa_method): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[MFA_METHOD_SMS, MFA_METHOD_EMAIL],
                    translation_key=CONF_MFA_METHOD,
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        }
    )


_CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})


class EngieConfigFlow(ConfigFlow, domain=DOMAIN):
    """Login (password + SMS/e-mail code), then the contract formula."""

    VERSION = 1

    def __init__(self) -> None:
        self._username: str | None = None
        self._mfa_method: str = MFA_METHOD_SMS
        self._flow: AuthFlowState | None = None
        self._tokens: dict[str, str] = {}

    async def _async_close_flow(self) -> None:
        if self._flow is not None:
            await self._flow.session.close()
            self._flow = None

    def async_remove(self) -> None:
        """Close the login session if the user abandons the flow."""
        if self._flow is not None:
            self.hass.async_create_task(self._flow.session.close())
            self._flow = None

    # ------------------------------------------------------------ login steps
    async def _async_login(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Start the login and send the code. Returns form errors (empty = ok)."""
        self._username = user_input[CONF_USERNAME].strip()
        self._mfa_method = user_input[CONF_MFA_METHOD]
        await self._async_close_flow()
        try:
            self._flow = await EngieApiClient.async_start_login(
                self._username, user_input[CONF_PASSWORD], self._mfa_method
            )
        except EngieAuthError as err:
            _LOGGER.warning("ENGIE login failed: %s", err)
            return {"base": "invalid_auth"}
        except EngieCommunicationError as err:
            _LOGGER.error("ENGIE login failed: %s", err)
            return {"base": "cannot_connect"}
        except EngieApiError:
            _LOGGER.exception("Unexpected ENGIE login error")
            return {"base": "unknown"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_USERNAME].strip().lower())
            self._abort_if_unique_id_configured()
            errors = await self._async_login(user_input)
            if not errors:
                return await self.async_step_mfa()
        return self.async_show_form(
            step_id="user",
            data_schema=_login_schema(self._username, self._mfa_method),
            errors=errors,
        )

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and self._flow is not None:
            try:
                access, refresh = await EngieApiClient.async_finish_login(
                    self._flow, user_input[CONF_CODE]
                )
            except EngieMfaError:
                errors["base"] = "invalid_code"
            except EngieAuthError as err:
                _LOGGER.warning("ENGIE login failed after MFA: %s", err)
                self._flow = None
                return self.async_abort(reason="login_failed")
            except EngieApiError as err:
                _LOGGER.error("ENGIE login failed after MFA: %s", err)
                self._flow = None
                return self.async_abort(reason="cannot_connect")
            else:
                self._flow = None
                self._tokens = {
                    CONF_USERNAME: self._username,
                    CONF_ACCESS_TOKEN: access,
                    CONF_REFRESH_TOKEN: refresh,
                }
                if self.source == SOURCE_REAUTH:
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(),
                        unique_id=self._username.lower(),
                        data_updates=self._tokens,
                    )
                return await self.async_step_formula()

        return self.async_show_form(
            step_id="mfa",
            data_schema=_CODE_SCHEMA,
            errors=errors,
            description_placeholders={"method": self._mfa_method},
        )

    async def async_step_formula(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="Engie Dynamic Prices", data={**self._tokens, **user_input}
            )
        return self.async_show_form(step_id="formula", data_schema=_formula_schema({}))

    # ------------------------------------------------------------ reauth
    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        self._username = entry_data.get(CONF_USERNAME)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._async_login(user_input)
            if not errors:
                return await self.async_step_mfa()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_login_schema(self._username, self._mfa_method),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EngieOptionsFlow:
        return EngieOptionsFlow()


class EngieOptionsFlow(OptionsFlow):
    """Update the formula parameters without removing the integration."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**self.config_entry.data, **user_input}
            )
            return self.async_create_entry(title="", data={})
        return self.async_show_form(
            step_id="init", data_schema=_formula_schema(self.config_entry.data)
        )
