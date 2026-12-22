"""DrayTek Vigor: DSL line values of a Vigor 167 modem."""
from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

import aiohttp

from homeassistant.config_entries import SOURCE_IGNORE
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_SSL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api import VigorClient
from .const import DOMAIN
from .coordinator import VigorConfigEntry, VigorCoordinator
from .protocol import SystemStatus

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]
RATE_KEYS = ("rate_down", "rate_up", "attainable_down", "attainable_up")
KBIT = "kbit/s"
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


@callback
def _rates_to_suggested_unit(hass: HomeAssistant, entry: VigorConfigEntry) -> None:
    """Show rate sensors from before 0.3.0 in Mbit/s, like new ones.

    When 0.3.0 added Mbit/s as suggested unit, Home Assistant kept kbit/s for
    existing entities by storing it as their suggested unit. Ask it once to
    recompute that from the integration; a unit the user picked in the entity
    settings ("sensor" options) is left alone. History is converted by HA.
    """
    registry = er.async_get(hass)
    for key in RATE_KEYS:
        entity_id = registry.async_get_entity_id(Platform.SENSOR, DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is None or (reg := registry.async_get(entity_id)) is None:
            continue
        if "unit_of_measurement" in reg.options.get("sensor", {}):
            continue
        # Upgraded to 0.3.x: kbit/s stored as suggested unit. Coming straight
        # from 0.2.x: no sensor.private yet, kbit/s only as registry unit.
        if "sensor.private" in reg.options:
            current = reg.options["sensor.private"].get("suggested_unit_of_measurement")
        else:
            current = reg.unit_of_measurement
        if current != KBIT:
            continue
        registry.async_update_entity_options(
            entity_id, "sensor.private", {"refresh_initial_entity_options": True}
        )


def create_client(hass: HomeAssistant, data: Mapping[str, Any], auto_cleanup: bool = True) -> VigorClient:
    # Own session: the router's cookie must not leak into HA's shared jar, and
    # unsafe=True is needed to keep cookies set by an IP address. HA owns the
    # session: during entry setup it is detached on unload (auto_cleanup); the
    # config flow passes auto_cleanup=False and detaches it via async_close.
    # Never close() it - HA warns, the connector is shared.
    # Entries from before 0.3.0 have no CONF_SSL and keep plain HTTP. The
    # modem's own certificate is self-signed (and expired), so verification
    # is only on when the user asks for it.
    session = async_create_clientsession(
        hass,
        verify_ssl=data.get(CONF_VERIFY_SSL, False),
        auto_cleanup=auto_cleanup,
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    )
    return VigorClient(
        session,
        normalize_host(data[CONF_HOST]),
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        use_https=data.get(CONF_SSL, False),
    )


def normalize_host(host: str) -> str:
    """'  HTTP://Vigor.local/ ' -> 'vigor.local'."""
    host = host.strip().lower()
    for prefix in ("http://", "https://"):
        host = host.removeprefix(prefix)
    return host.rstrip("/")


def entry_title(host: str) -> str:
    return f"Vigor {host}"


def is_mac(value: str | None) -> bool:
    """True for a unique ID set from the MAC; entries from 1.0.x and older use the host."""
    return value is not None and MAC.fullmatch(value) is not None


def modem_mac(system: SystemStatus | None) -> str | None:
    """The modem's LAN MAC as Home Assistant writes it, None without the dashboard."""
    if system is None or not system.mac:
        return None
    mac = format_mac(system.mac)
    return mac if is_mac(mac) else None


async def async_remove_ignored(hass: HomeAssistant, unique_id: str) -> None:
    """Drop an ignored discovery with this unique ID: an entry is about to take it.

    An entry keyed by host does not stop discovery of its own modem, for
    example when it moved to another address; the user may have ignored that.
    """
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if other is not None and other.source == SOURCE_IGNORE:
        await hass.config_entries.async_remove(other.entry_id)


async def _async_unique_id_to_mac(hass: HomeAssistant, entry: VigorConfigEntry, mac: str | None) -> None:
    """Key an entry from 1.0.x or older by the modem's MAC instead of its host.

    Only the modem knows its MAC, so this runs after the first poll and not in
    async_migrate_entry, which would fail the entry while the modem is
    offline. Until then the entry keeps its host as unique ID. Entity unique
    IDs and the device use the entry ID and do not change.
    """
    if mac is None or is_mac(entry.unique_id):
        return
    await async_remove_ignored(hass, mac)
    if (other := hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, mac)) is not None:
        _LOGGER.warning(
            "%s and %s are the same modem; delete one of them", entry.title, other.title
        )
        return
    hass.config_entries.async_update_entry(entry, unique_id=mac)


async def async_setup_entry(hass: HomeAssistant, entry: VigorConfigEntry) -> bool:
    # The logout is awaited here and in async_unload_entry, never registered
    # with async_on_unload: HA only starts on_unload coroutines as tasks and
    # detaches the session right after, so the logout request died half-way
    # (AttributeError '_timeout_ceil_threshold', "Unclosed connection") and
    # the web session stayed open on the modem.
    client = create_client(hass, entry.data)

    async def _logout_on_stop(_event: Event) -> None:
        # Entries are not unloaded on shutdown; log out so restarts do not
        # leave web sessions behind on the modem.
        await client.async_logout()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _logout_on_stop))
    coordinator = VigorCoordinator(hass, entry, client)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        # Not ready or reauth: the setup is retried with a new client.
        await client.async_logout()
        cause = coordinator.last_exception
        if isinstance(err, ConfigEntryNotReady) and isinstance(cause, UpdateFailed):
            # Older Home Assistant versions raise it without the translation
            # key, and the reason on the integration page stays English.
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key=cause.translation_key,
                translation_placeholders=cause.translation_placeholders,
            ) from cause
        raise
    entry.runtime_data = coordinator
    await _async_unique_id_to_mac(hass, entry, modem_mac(coordinator.data.system))
    _rates_to_suggested_unit(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: VigorConfigEntry) -> bool:
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.client.async_logout()
    return unloaded
