"""Engie BE Dynamic Prices integration for Home Assistant."""
from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change, async_track_time_interval

from .api import EngieApiClient, EngieApiError, EngieAuthError
from .const import CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, TOKEN_REFRESH_INTERVAL_SECONDS
from .coordinator import EngieCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Engie BE Dynamic Prices from a config entry."""
    if not entry.data.get(CONF_REFRESH_TOKEN):
        # Entries created before ENGIE required a login: ask for credentials.
        raise ConfigEntryAuthFailed("ENGIE now requires a login, please re-authenticate")

    client = EngieApiClient(
        async_get_clientsession(hass),
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data[CONF_REFRESH_TOKEN],
    )
    coordinator = EngieCoordinator(hass, entry, client)

    try:
        await coordinator.async_refresh_tokens()
    except EngieAuthError as err:
        raise ConfigEntryAuthFailed("Stored ENGIE login is no longer valid") from err
    except EngieApiError as err:
        raise ConfigEntryNotReady(f"Unable to reach ENGIE: {err}") from err

    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # Keep the token chain alive (access token ~2 min, refresh token rotates).
    async def _refresh_tokens(_now) -> None:
        try:
            await coordinator.async_refresh_tokens()
        except EngieAuthError:
            _LOGGER.warning("ENGIE rejected the token refresh; starting re-authentication")
            cancel_token_timer()
            entry.async_start_reauth(hass)
        except EngieApiError as err:
            _LOGGER.debug("Token refresh failed, will retry: %s", err)

    cancel_token_timer = async_track_time_interval(
        hass, _refresh_tokens, timedelta(seconds=TOKEN_REFRESH_INTERVAL_SECONDS)
    )
    entry.async_on_unload(lambda: cancel_token_timer())

    # Refresh on every quarter-hour boundary so the "current" sensors flip on time.
    # HTTP fetches only happen when the coordinator actually needs new data.
    async def _refresh_on_quarter(_now) -> None:
        await coordinator.async_refresh()

    entry.async_on_unload(
        async_track_time_change(hass, _refresh_on_quarter, minute=[0, 15, 30, 45], second=0)
    )

    # Token writes also land in entry.data, so only act when the formula changed.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    coordinator: EngieCoordinator = entry.runtime_data
    if coordinator.load_formula():
        await coordinator.async_refresh()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
