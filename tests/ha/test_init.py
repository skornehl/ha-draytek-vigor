"""Setup, entities, reauth after repeated login rejections, diagnostics."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.draytek_vigor
from custom_components.draytek_vigor.api import CannotConnect, VigorClient
from custom_components.draytek_vigor.const import DOMAIN, LOGIN_REJECTIONS_BEFORE_REAUTH
from custom_components.draytek_vigor.diagnostics import async_get_config_entry_diagnostics
from custom_components.draytek_vigor.entity import VigorEntity
from custom_components.draytek_vigor.protocol import PORT_1G

from .conftest import ENTRY_DATA, HOST, MAC, cannot_connect, invalid_auth, system_status


async def test_setup_creates_entities(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED

    assert hass.states.get("binary_sensor.draytek_vigor_dsl_sync").state == "on"
    assert hass.states.get("sensor.draytek_vigor_line_status").state == "Showtime"
    rate = hass.states.get("sensor.draytek_vigor_sync_rate_downstream")
    assert rate.attributes["unit_of_measurement"] == "Mbit/s"
    assert float(rate.state) == 113.742
    assert hass.states.get("sensor.draytek_vigor_snr_margin_downstream").state == "2.9"
    assert hass.states.get("button.draytek_vigor_reboot_modem") is not None

    # Error counters and interleave depth exist but start disabled.
    registry = er.async_get(hass)
    for entity_id in ("sensor.draytek_vigor_loss_of_signal_near_end", "sensor.draytek_vigor_interleave_depth_downstream"):
        entry = registry.async_get(entity_id)
        assert entry is not None and entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("language", ["en", "de"])
async def test_entities_are_translated(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry, language: str
) -> None:
    """Every entity takes its name and its states from the translation file."""
    hass.config.language = language
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    path = Path(custom_components.draytek_vigor.__file__).parent / "translations" / f"{language}.json"
    texts = json.loads(path.read_text(encoding="utf-8"))["entity"]
    used: dict[str, set[str]] = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id):
        text = texts[entity.domain][entity.translation_key]
        port = entity.unique_id.removeprefix(f"{config_entry.entry_id}_").split("_")[0].upper()
        assert entity.original_name == text["name"].replace("{port}", port)
        assert set((entity.capabilities or {}).get("options", [])) == set(text.get("state", {}))
        used.setdefault(entity.domain, set()).add(entity.translation_key)
    assert used == {domain: set(entities) for domain, entities in texts.items()}


async def test_new_german_name_keeps_the_entity_id(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    hass.config.language = "de"
    config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{config_entry.entry_id}_attenuation_near",
        config_entry=config_entry,
        suggested_object_id="draytek_vigor_dampfung_near_end",
        original_name="Dämpfung Near End",
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    entity = registry.async_get("sensor.draytek_vigor_dampfung_near_end")
    assert (entity.id, entity.unique_id) == (old.id, old.unique_id)
    assert entity.original_name == "Dämpfung (Modem)"
    assert hass.states.get(entity.entity_id).state == "11.3"


async def test_dashboard_entities(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    now = dt_util.utcnow()

    booted = dt_util.parse_datetime(hass.states.get("sensor.draytek_vigor_last_restart").state)
    assert abs((now - booted).total_seconds() - 1005454) < 5
    synced = dt_util.parse_datetime(hass.states.get("sensor.draytek_vigor_dsl_connected_since").state)
    assert abs((now - synced).total_seconds() - 1005303) < 5
    assert hass.states.get("sensor.draytek_vigor_cpu_usage").state == "3"
    assert hass.states.get("sensor.draytek_vigor_memory_usage").state == "90"
    assert hass.states.get("binary_sensor.draytek_vigor_lan1_link").state == "on"
    assert hass.states.get("binary_sensor.draytek_vigor_lan2_link").state == "off"
    assert hass.states.get("sensor.draytek_vigor_lan1_speed").state == "1g"
    assert hass.states.get("sensor.draytek_vigor_lan2_speed").state == "down"

    # async_get_device is deprecated from 2026.10 on; this lookup works on all
    # supported versions.
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.identifiers == {(DOMAIN, config_entry.entry_id)}
    assert (device.manufacturer, device.name) == ("DrayTek", "DrayTek Vigor")
    assert (device.model, device.sw_version) == ("Vigor167", "5.2.9")
    assert device.connections == {(dr.CONNECTION_NETWORK_MAC, "00:1d:aa:00:00:01")}
    assert device.configuration_url == "https://192.168.1.2"

    # The next poll moves "now - uptime" by a few seconds; the timestamp stays.
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert dt_util.parse_datetime(hass.states.get("sensor.draytek_vigor_last_restart").state) == booted


async def test_without_dashboard(
    hass: HomeAssistant, mock_status: AsyncMock, dashboard, config_entry
) -> None:
    """Firmware without the dashboard: the line values still work."""
    dashboard["system"] = None
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("binary_sensor.draytek_vigor_dsl_sync").state == "on"
    assert hass.states.get("sensor.draytek_vigor_last_restart") is None
    assert hass.states.get("binary_sensor.draytek_vigor_lan1_link") is None
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.identifiers == {(DOMAIN, config_entry.entry_id)}
    assert (device.model, device.sw_version) == ("Vigor", None)
    assert device.connections == set()


async def test_missing_dashboard_keeps_the_registered_details(
    hass: HomeAssistant, mock_status: AsyncMock, dashboard, config_entry
) -> None:
    """A start without the dashboard clears neither the firmware nor the MAC."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    registry = dr.async_get(hass)
    [before] = dr.async_entries_for_config_entry(registry, config_entry.entry_id)

    dashboard["system"] = None
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    [after] = dr.async_entries_for_config_entry(registry, config_entry.entry_id)
    assert after.id == before.id
    assert after.sw_version == "5.2.9"
    assert after.connections == {(dr.CONNECTION_NETWORK_MAC, MAC)}


async def test_device_info_is_built_in_one_go(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    """DeviceInfo is a dataclass from 2026.11 on and loses item access in 2027.12."""

    @dataclass(kw_only=True)
    class DataclassDeviceInfo:
        identifiers: set[tuple[str, str]]
        connections: set[tuple[str, str]]
        manufacturer: str
        model: str
        name: str
        configuration_url: str
        sw_version: str | None = None

    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.draytek_vigor.entity.DeviceInfo", new=DataclassDeviceInfo):
        entity = VigorEntity(config_entry.runtime_data, "test")
    assert entity.device_info == DataclassDeviceInfo(
        identifiers={(DOMAIN, config_entry.entry_id)},
        connections={(dr.CONNECTION_NETWORK_MAC, MAC)},
        manufacturer="DrayTek",
        model="Vigor167",
        name="DrayTek Vigor",
        configuration_url=f"https://{HOST}",
        sw_version="5.2.9",
    )


async def test_partial_dashboard_is_unknown(
    hass: HomeAssistant, mock_status: AsyncMock, dashboard, config_entry
) -> None:
    """A LED in an unknown state or a missing uptime is unknown, not unavailable."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    status = system_status()
    status.uptime = None
    status.ports = {"LAN1": None, "LAN2": PORT_1G}
    dashboard["system"] = status
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.draytek_vigor_lan1_link").state == "unknown"
    assert hass.states.get("sensor.draytek_vigor_lan1_speed").state == "unknown"
    assert hass.states.get("binary_sensor.draytek_vigor_lan2_link").state == "on"
    assert hass.states.get("sensor.draytek_vigor_last_restart").state == "unknown"

    # The dashboard gone on a later poll: its entities are unknown, the line still reports.
    dashboard["system"] = None
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.draytek_vigor_lan2_link").state == "unknown"
    assert hass.states.get("sensor.draytek_vigor_lan2_speed").state == "unknown"
    assert hass.states.get("binary_sensor.draytek_vigor_dsl_sync").state == "on"


@pytest.mark.parametrize(
    ("error", "key"),
    [(cannot_connect(), "timeout"), (invalid_auth(), "login_rejected")],
)
async def test_poll_errors_are_translated(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry, error, key, caplog: pytest.LogCaptureFixture
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    mock_status.side_effect = error
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert isinstance(coordinator.last_exception, UpdateFailed)
    if key == "timeout":
        assert "Update failed: timeout" in caplog.text
    assert coordinator.last_exception.translation_domain == DOMAIN
    assert coordinator.last_exception.translation_key == key
    assert coordinator.last_exception.translation_placeholders == error.placeholders
    assert hass.states.get("sensor.draytek_vigor_line_status").state == "unavailable"


async def test_setup_retry_reason_is_translated(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    mock_status.side_effect = cannot_connect()
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == f"The modem at https://{HOST} did not answer in time"
    assert config_entry.error_reason_translation_key == "timeout"
    assert config_entry.error_reason_translation_placeholders == {"url": f"https://{HOST}"}


async def test_repeated_rejections_ask_for_a_password(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    mock_status.side_effect = invalid_auth()
    for _ in range(LOGIN_REJECTIONS_BEFORE_REAUTH):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
    assert coordinator.last_exception.translation_key == "login_rejected"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_rejected_logins_at_startup_lead_to_reauth(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    """Every setup retry builds a new coordinator; the rejections must still add up."""
    mock_status.side_effect = invalid_auth()
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY

    for _ in range(LOGIN_REJECTIONS_BEFORE_REAUTH - 1):
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(config_entry.domain)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_one_rejection_does_not_ask_for_a_password(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    mock_status.side_effect = invalid_auth()
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY

    mock_status.side_effect = None
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert not hass.config_entries.flow.async_progress_by_handler(config_entry.domain)


async def test_diagnostics_redact_login(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["entry"]["password"] == "**REDACTED**"
    assert diag["entry"]["username"] == "**REDACTED**"
    assert diag["status"]["dsl"]["status"] == "Showtime"
    assert diag["status"]["system"]["mac"] == "**REDACTED**"


async def test_reboot_failure_is_translated(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry, caplog: pytest.LogCaptureFixture
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    with (
        patch(
            "custom_components.draytek_vigor.api.VigorClient.async_reboot",
            new=AsyncMock(
                side_effect=CannotConnect(
                    "reboot not accepted (rid 2033)", translation_key="reboot_refused", placeholders={"code": "2033"}
                )
            ),
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.draytek_vigor_reboot_modem"}, blocking=True
        )
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "reboot_refused"
    assert str(err.value) == "The modem did not accept the reboot (code 2033)"
    assert "Reboot failed: reboot not accepted (rid 2033)" in caplog.text


async def _logout_after_connect(client: VigorClient, seen: list[bool]) -> None:
    # A real request suspends while connecting; HA detaches the session in the
    # meantime if nobody awaits the logout (aiohttp then fails with
    # AttributeError '_timeout_ceil_threshold' and "Unclosed connection").
    await asyncio.sleep(0)
    seen.append(client._session.closed)


async def test_unload_logs_out_before_the_session_is_detached(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    config_entry.add_to_hass(hass)
    seen: list[bool] = []
    with patch.object(VigorClient, "async_logout", lambda self: _logout_after_connect(self, seen)):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert seen == [False]


async def test_failed_setup_logs_out_before_the_session_is_detached(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry
) -> None:
    mock_status.side_effect = cannot_connect()
    config_entry.add_to_hass(hass)

    seen: list[bool] = []
    with patch.object(VigorClient, "async_logout", lambda self: _logout_after_connect(self, seen)):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert seen == [False]


async def test_logout_on_shutdown(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    """Entries are not unloaded on shutdown; the web session is still closed."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    with patch.object(VigorClient, "async_logout", new=AsyncMock()) as logout:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
    logout.assert_awaited_once()


# Entries from 1.0.x and older are keyed by host; the first successful poll
# switches them to the modem's MAC.


async def test_legacy_entry_moves_to_the_mac(hass: HomeAssistant, mock_status: AsyncMock, legacy_entry) -> None:
    legacy_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{legacy_entry.entry_id}_line_status", config_entry=legacy_entry,
        suggested_object_id="draytek_vigor_line_status",
    )

    await hass.config_entries.async_setup(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.LOADED
    assert legacy_entry.unique_id == MAC
    assert legacy_entry.data == ENTRY_DATA
    # Entities and the device hang on the entry ID: same entity, same history.
    assert registry.async_get(old.entity_id).unique_id == f"{legacy_entry.entry_id}_line_status"
    assert hass.states.get(old.entity_id).state == "Showtime"
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), legacy_entry.entry_id)
    assert device.identifiers == {(DOMAIN, legacy_entry.entry_id)}

    await hass.config_entries.async_reload(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.unique_id == MAC


async def test_legacy_entry_waits_for_the_modem(
    hass: HomeAssistant, mock_status: AsyncMock, legacy_entry
) -> None:
    """Offline at startup: the entry keeps its host and retries; no migration error."""
    mock_status.side_effect = cannot_connect()
    legacy_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.SETUP_RETRY
    assert legacy_entry.unique_id == HOST

    mock_status.side_effect = None
    await hass.config_entries.async_reload(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.LOADED
    assert legacy_entry.unique_id == MAC


async def test_legacy_entry_replaces_an_ignored_discovery(
    hass: HomeAssistant, mock_status: AsyncMock, legacy_entry
) -> None:
    """The user ignored a discovery of their own modem (say, at a new address)."""
    ignored = MockConfigEntry(domain=DOMAIN, unique_id=MAC, source=SOURCE_IGNORE, data={})
    ignored.add_to_hass(hass)
    legacy_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.unique_id == MAC
    assert hass.config_entries.async_entries(DOMAIN, include_ignore=True) == [legacy_entry]


async def test_legacy_entry_without_dashboard_keeps_its_host(
    hass: HomeAssistant, mock_status: AsyncMock, dashboard, legacy_entry
) -> None:
    dashboard["system"] = None
    legacy_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.LOADED
    assert legacy_entry.unique_id == HOST


async def test_same_modem_twice_keeps_both_entries(
    hass: HomeAssistant, mock_status: AsyncMock, config_entry, caplog: pytest.LogCaptureFixture
) -> None:
    """Set up by IP and by host name with 1.0.x: the second one cannot take the MAC."""
    config_entry.add_to_hass(hass)
    twin = MockConfigEntry(
        domain=DOMAIN, unique_id="vigor.lan", data={**ENTRY_DATA, "host": "vigor.lan"}, title="Vigor vigor.lan"
    )
    twin.add_to_hass(hass)
    await hass.config_entries.async_setup(twin.entry_id)
    await hass.async_block_till_done()
    assert twin.state is ConfigEntryState.LOADED
    assert config_entry.state is ConfigEntryState.LOADED
    assert (config_entry.unique_id, twin.unique_id) == (MAC, "vigor.lan")
    assert "Vigor vigor.lan and Vigor 192.168.1.2 are the same modem" in caplog.text


def _old_rate_entity(hass: HomeAssistant, config_entry, options: dict | None) -> str:
    """A rate sensor as an older version left it in the entity registry."""
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{config_entry.entry_id}_rate_down",
        config_entry=config_entry,
        suggested_object_id="draytek_vigor_sync_rate_downstream",
        unit_of_measurement="kbit/s",
    )
    for domain, values in (options or {}).items():
        registry.async_update_entity_options(entity.entity_id, domain, values)
    return entity.entity_id


@pytest.mark.parametrize(
    "options",
    [
        None,  # straight from 0.2.x
        {"sensor.private": {"suggested_unit_of_measurement": "kbit/s"}},  # after 0.3.0-0.3.2
    ],
)
async def test_old_rate_sensors_move_to_mbit(hass: HomeAssistant, mock_status: AsyncMock, config_entry, options) -> None:
    config_entry.add_to_hass(hass)
    entity_id = _old_rate_entity(hass, config_entry, options)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.attributes["unit_of_measurement"] == "Mbit/s"
    assert float(state.state) == 113.742

    # A second start changes nothing.
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["unit_of_measurement"] == "Mbit/s"


async def test_unit_chosen_by_the_user_stays(hass: HomeAssistant, mock_status: AsyncMock, config_entry) -> None:
    config_entry.add_to_hass(hass)
    entity_id = _old_rate_entity(
        hass,
        config_entry,
        {"sensor": {"unit_of_measurement": "kbit/s"}, "sensor.private": {"suggested_unit_of_measurement": "kbit/s"}},
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.attributes["unit_of_measurement"] == "kbit/s"
    assert state.state == "113742"
