"""Edge-case tests for the Home Assistant facing code.

These cover the branches the end-to-end suite does not reach: the discovery
helpers of the config flow, a successful reconfigure, an options flow without a
stored interval, coordinator error/retry paths and the entity edge cases
(fixed volume, unknown state, record source, firmware and sample-rate sensors).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fake_rotel import FakeRotel
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_init import _async_setup, _entry_data

from custom_components.rotel_control import async_unload_entry
from custom_components.rotel_control.config_flow import (
    RotelConfigFlow,
    _discovery_host,
    _discovery_name,
    _discovery_port,
    _merge_reported_model,
    _service_info_value,
)
from custom_components.rotel_control.const import (
    CONF_POLL_INTERVAL,
    DOMAIN,
)
from custom_components.rotel_control.media_player import RotelMediaPlayer
from custom_components.rotel_control.protocol import get_model
from custom_components.rotel_control.select import RotelRecordInputSelect
from custom_components.rotel_control.sensor import (
    RotelFirmwareSensor,
    RotelSampleRateSensor,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


class _LogCapture(logging.Handler):
    """Collect log records so a test can assert on a warning."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())

    def __enter__(self) -> _LogCapture:
        self._logger = logging.getLogger("custom_components.rotel_control")
        self._logger.addHandler(self)
        self._level = self._logger.level
        self._logger.setLevel(logging.WARNING)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._logger.removeHandler(self)
        self._logger.setLevel(self._level)

    @property
    def text(self) -> str:
        return "\n".join(self.messages)


# --- config flow discovery helpers --------------------------------------


def test_service_info_value_reads_dicts_and_objects() -> None:
    """Discovery info may be a mapping or an object with attributes."""
    assert _service_info_value({"host": "1.2.3.4"}, "host") == "1.2.3.4"
    assert _service_info_value(SimpleNamespace(host="5.6.7.8"), "host") == "5.6.7.8"
    assert _service_info_value({}, "missing", "fallback") == "fallback"


def test_discovery_host_from_every_source() -> None:
    """The host is read from an address, a name, a URL or the upnp block."""
    assert _discovery_host({"ip_address": "10.0.0.5"}) == "10.0.0.5"
    assert _discovery_host({"host": "rotel.local"}) == "rotel.local"
    assert _discovery_host({"ssdp_location": "http://192.168.1.2:8080/d.xml"}) == "192.168.1.2"
    assert _discovery_host({"location": "http://192.168.1.9:8080/d.xml"}) == "192.168.1.9"
    assert _discovery_host({"upnp": {"location": "http://192.168.1.3:8080/d.xml"}}) == (
        "192.168.1.3"
    )
    assert _discovery_host({}) is None


def test_discovery_port_is_only_used_when_it_looks_like_one() -> None:
    """A port is taken only when it is inside the valid range."""
    assert _discovery_port({"port": 9590}) == 9590
    assert _discovery_port({"port": 70000}) is None
    assert _discovery_port({}) is None


def test_discovery_name_from_every_source() -> None:
    """A friendly name is read from the announcement or the upnp block."""
    assert _discovery_name({"name": "Rotel"}) == "Rotel"
    assert _discovery_name({"hostname": "rotel.local"}) == "rotel.local"
    assert _discovery_name({"upnp": {"friendlyName": "Rotel RA-1572"}}) == "Rotel RA-1572"
    assert _discovery_name({"properties": {"modelName": "RA-1572"}}) == "RA-1572"
    assert _discovery_name({}) is None


def test_merge_reported_model_warns_on_an_unknown_report() -> None:
    """A profile that does not match the reported model is flagged."""
    model = get_model("ra1572")
    with _LogCapture() as logs:
        merged, info = _merge_reported_model(model, {"model": "Mystery 9000"})

    assert merged is model
    assert info["model_key"] == "ra1572"
    assert "profile ra1572 is in use" in logs.text


async def test_ssdp_without_a_host_is_not_supported(hass: HomeAssistant) -> None:
    """A Rotel announcement that carries no address cannot be set up."""
    flow = RotelConfigFlow()
    flow.hass = hass

    result = await flow.async_step_ssdp({"upnp": {"manufacturer": "Rotel"}})

    assert result["reason"] == "not_supported"


async def test_zeroconf_steps_reject_unrelated_and_hostless_devices(hass: HomeAssistant) -> None:
    """A non-Rotel or address-less zeroconf record aborts the flow."""
    flow = RotelConfigFlow()
    flow.hass = hass

    unrelated = await flow.async_step_zeroconf({"name": "printer._http._tcp.local."})
    assert unrelated["reason"] == "not_rotel"

    hostless = await flow.async_step_zeroconf(
        {"name": "rotel._rotel._tcp.local.", "properties": {"manufacturer": "Rotel"}}
    )
    assert hostless["reason"] == "not_supported"


async def test_zeroconf_with_a_host_probes_the_announced_port(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A complete zeroconf record is verified, including an announced port."""
    from custom_components.rotel_control import config_flow

    model = get_model("ra1572")
    seen_ports: list[tuple[int, ...]] = []

    async def _found(host: str, ports: tuple[int, ...]) -> tuple[int, Any, dict[str, Any]]:
        seen_ports.append(ports)
        return 12345, model, {"model": "RA1572"}

    monkeypatch.setattr(config_flow, "async_find_rotel_port", _found)
    monkeypatch.setattr(config_flow, "CANDIDATE_PORTS", (9590,))

    flow = RotelConfigFlow()
    flow.hass = hass
    flow.context = {}
    result = await flow.async_step_zeroconf(
        {"name": "rotel._rotel._tcp.local.", "host": "127.0.0.1", "port": 12345}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    # The announced port is added to the candidates that get probed.
    assert seen_ports == [(9590, 12345)]


async def test_reconfigure_success_reloads_the_entry(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A valid reconfigure is accepted and reloads the entry."""
    entry = await _async_setup(hass, device)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "host": "127.0.0.1",
            "port": device.port,
            "model_profile": "ra1572",
        },
    )

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_without_a_known_entry_raises(hass: HomeAssistant) -> None:
    """A reconfigure flow started for a missing entry is a programming error."""
    flow = RotelConfigFlow()
    flow.hass = hass
    flow.context = {"entry_id": "does-not-exist"}

    with pytest.raises(ValueError, match="not found"):
        await flow.async_step_reconfigure(None)


async def test_options_flow_without_a_stored_interval_uses_the_default(
    hass: HomeAssistant,
) -> None:
    """An entry with a null stored interval still renders the options form."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**_entry_data(FakeRotel()), CONF_POLL_INTERVAL: None},
        unique_id="127.0.0.1",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["step_id"] == "init"


# --- coordinator ---------------------------------------------------------


async def test_setup_restores_the_remembered_source_volumes(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """Volumes stored by a previous run are loaded into the coordinator."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await coordinator._store.async_save({"Tuner": -35.0})
    await coordinator._async_setup()

    assert coordinator._source_volumes == {"Tuner": -35.0}


async def test_a_protocol_error_marks_the_update_as_failed(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A device that stops answering a core field fails the refresh."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    device.ignore = frozenset({"power"})
    await coordinator.async_refresh()

    assert not coordinator.last_update_success


async def test_starting_the_listener_twice_is_a_noop(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """The report listener is only ever started once."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.listening

    coordinator.async_start_listener()

    assert coordinator.listening


async def test_applying_an_empty_debounce_is_a_noop(hass: HomeAssistant, device: FakeRotel) -> None:
    """A debounce timer with nothing pending does nothing."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    coordinator._async_apply_debounced()

    assert coordinator.push_reports == 0


async def test_a_report_of_an_unknown_field_is_ignored(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A field the integration does not know never becomes state."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await device.report(unknown="value")
    await asyncio.sleep(0.3)

    assert coordinator.push_reports == 0


async def test_shutdown_cancels_a_pending_debounce(hass: HomeAssistant, device: FakeRotel) -> None:
    """Unloading cancels a debounce timer that has not fired yet."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    handle = coordinator.hass.loop.call_later(100, lambda: None)
    coordinator._debounce_handle = handle

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert handle.cancelled()


async def test_setting_the_volume_on_a_fixed_input_is_ignored(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A fixed-volume input drops a volume request instead of sending it."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    device.volume = "fix"
    await coordinator.async_refresh()
    device.received.clear()

    await coordinator.async_set_volume(-30.0)

    assert not any(line.startswith("vol_") for line in device.received)


async def test_setting_the_record_source(hass: HomeAssistant, socket_enabled: None) -> None:
    """A processor can select its record input."""
    device = FakeRotel(model="RCX1500")
    await device.start()
    try:
        entry = await _async_setup(hass, device, model="rcx1500")
        coordinator = hass.data[DOMAIN][entry.entry_id]

        await coordinator.async_set_record_source("Tuner")

        assert coordinator.data.record_source is not None
        assert coordinator.data.record_source.name == "Tuner"
        assert "rec_tuner!" in device.received
    finally:
        await device.stop()


async def test_an_unconfirmed_balance_is_logged(hass: HomeAssistant, device: FakeRotel) -> None:
    """A balance the device ignored is called out in the log."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    device.silent = frozenset({"balance"})

    with _LogCapture() as logs:
        await coordinator.async_set_balance(5)

    assert "ignored the balance" in logs.text


async def test_setup_logs_a_failed_initial_connection(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A device that is unreachable during setup is logged, not fatal."""
    await device.stop()
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(device), unique_id="127.0.0.1")
    entry.add_to_hass(hass)

    with _LogCapture() as logs:
        loaded = await hass.config_entries.async_setup(entry.entry_id)

    assert loaded is False
    assert "Initial connection" in logs.text


async def test_the_listener_survives_a_report_it_cannot_apply(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A report that cannot be applied is logged and does not kill the listener."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    def _boom(fields: Any) -> None:
        raise RuntimeError("boom")

    coordinator.async_apply_reported = _boom  # type: ignore[method-assign]

    with _LogCapture() as logs:
        await device.report(volume="20")
        await asyncio.sleep(0.3)

    assert "cannot apply the report" in logs.text
    assert coordinator.listening


# --- media player --------------------------------------------------------


async def test_volume_step_buttons_are_blocked_on_a_fixed_input(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """The step buttons do nothing while the volume is fixed."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    device.volume = "fix"
    await coordinator.async_refresh()

    player = RotelMediaPlayer(coordinator, entry)
    device.received.clear()
    await player.async_volume_up()
    await player.async_volume_down()

    assert not any(line.startswith("vol_") for line in device.received)


async def test_stepping_volume_without_a_known_level_refreshes_once(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """A step with no known volume asks for a snapshot and gives up quietly."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    device.ignore = frozenset({"volume"})
    await coordinator.async_refresh()

    player = RotelMediaPlayer(coordinator, entry)
    assert player.data.volume_db is None

    # Must not raise even though the level stays unknown.
    await player.async_volume_up()


async def test_select_source_through_the_media_player(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """Selecting a source through the media player reaches the device."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    player = RotelMediaPlayer(coordinator, entry)

    await player.async_select_source("CD")

    assert "cd!" in device.received


# --- record source select ------------------------------------------------


async def test_record_input_select_reads_and_sets_the_source(
    hass: HomeAssistant, socket_enabled: None
) -> None:
    """The record-source select mirrors and changes the record input."""
    device = FakeRotel(model="RCX1500")
    await device.start()
    try:
        entry = await _async_setup(hass, device, model="rcx1500")
        coordinator = hass.data[DOMAIN][entry.entry_id]
        select = RotelRecordInputSelect(coordinator, entry)

        assert select.current_option == "CD"
        await select.async_select_option("Tuner")
        assert "rec_tuner!" in device.received
    finally:
        await device.stop()


# --- sensors -------------------------------------------------------------


async def test_firmware_sensor_reports_and_gates_on_the_version(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """The firmware sensor shows the version and is unavailable without one."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    sensor = RotelFirmwareSensor(coordinator, entry)

    assert sensor.native_value == "1.24"
    assert sensor.available is True

    coordinator.data = replace(coordinator.data, firmware=None)
    assert sensor.native_value is None
    assert sensor.available is False


async def test_sample_rate_sensor_is_none_without_a_rate(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """The sample-rate sensor reports ``None`` when no rate is known."""
    entry = await _async_setup(hass, device)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.data = replace(coordinator.data, sample_rate=None)
    sensor = RotelSampleRateSensor(coordinator, entry)

    assert sensor.native_value is None


# --- unload --------------------------------------------------------------


async def test_unload_closes_a_writer_that_survived_disconnect(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer still set after disconnect is closed on unload."""

    closed: list[str] = []

    class _Writer:
        def close(self) -> None:
            closed.append("close")

        async def wait_closed(self) -> None:
            closed.append("wait")

    class _Api:
        _writer = _Writer()
        _read_task = None

        async def async_disconnect(self) -> None:
            # Simulate a disconnect that could not clear the writer.
            pass

    class _Coordinator:
        api = _Api()

        async def async_shutdown(self) -> None:
            pass

    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(FakeRotel()), unique_id="127.0.0.1")
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = _Coordinator()

    async def _unload_ok(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", _unload_ok)

    assert await async_unload_entry(hass, entry) is True
    assert closed == ["close", "wait"]


async def test_entity_registry_still_resolves_the_firmware_sensor(
    hass: HomeAssistant, device: FakeRotel
) -> None:
    """The firmware sensor is registered (disabled by default) for the entry."""
    entry = await _async_setup(hass, device)
    registry = er.async_get(hass)

    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}-firmware")

    assert entity_id is not None
    assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
