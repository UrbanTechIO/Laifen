from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import HairDryerEntity, is_hair_dryer_entry
from .const import DOMAIN, SENSOR_TYPES
from .laifen.laifen import CYCLING_FIELDS, MODE_OPTIONS
from .models import LaifenData, DEVICE_REGISTRY, DEVICE_SIGNAL

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=1)

class LaifenSensor(CoordinatorEntity, RestoreEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll     = False

    def __init__(self, device, coordinator, description: SensorEntityDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self.device = device
        self._attr_unique_id = f"{device.address}_{description.key}"
        self._last_valid_value = None
        self._timer_task = None
        self._timer_state = 0
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.device.address)},
            manufacturer="Laifen",
            name="Laifen Toothbrush",
            model="Laifen BLE",
            sw_version="1.0.0",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self.async_write_ha_state))

        # Start periodic updates for timer logic
        from datetime import timedelta
        self.async_on_remove(
            async_track_time_interval(self.hass, self.async_update, timedelta(seconds=1))
        )

        # Restore state if device result is missing (e.g. HA just restarted)
        if not self.device.result:
            last_state = await self.async_get_last_state()
            if last_state and last_state.state and last_state.state != "unknown":
                try:
                    self._last_valid_value = float(last_state.state)
                    # _LOGGER.debug(f"Restored state for {self.entity_id}: {self._last_valid_value}")
                except ValueError:
                    _LOGGER.debug(f"Could not restore state for {self.entity_id}: {last_state.state}")

    async def _run_timer(self):
        """Increment the timer every second."""
        # _LOGGER.debug(f"Started _run_timer for {self.entity_id}")

        try:
            while True:
                self._timer_state += 1
                self.async_write_ha_state()
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    async def _hold_timer(self):
        """Hold timer for 60 seconds, then reset if status stays Idle."""
        # _LOGGER.debug(f"Started _hold_timer for {self.entity_id}")

        try:
            for _ in range(60):
                await asyncio.sleep(1)
                if self.device.result and self.device.result.get("status") == "Running":
                    return  # Resume running
            self._timer_state = 0
            self.async_write_ha_state()
        except asyncio.CancelledError:
            pass

    async def async_update(self, *args):
        """Update the sensor state from the coordinator."""
        await self.coordinator.async_request_refresh()

        if self.device.result is not None:
            status = self.device.result.get("status")

            if self.entity_description.key == "timer":
                # _LOGGER.debug(f"Updating sensor: {self.entity_description.key}, device status: {status}")
                if status == "Running":
                    # _LOGGER.debug(f"Timer detected RUNNING status for {self.entity_id}")
                    if self._timer_task is None:
                        # _LOGGER.debug(f"Starting Timer for {self.entity_id}")
                        self._timer_task = asyncio.create_task(self._run_timer())
                elif status == "Idle":
                    # _LOGGER.debug(f"Timer detected IDLE status for {self.entity_id}")
                    if self._timer_task is not None:
                        # _LOGGER.debug(f"Stopping Timer for {self.entity_id}, holding value")
                        self._timer_task.cancel()
                        self._timer_task = None
                        asyncio.create_task(self._hold_timer())

    @property
    def available(self) -> bool:
        # Only expose this sensor if the device has ever reported this key.
        # This hides V2 Pro-only sensors (over_pressure_level,
        # active_strength/range/speed) from V1 devices, and vice versa, without
        # needing any per-sensor proto_version checks.
        if not self.device.result:
            return False
        # timer and status are always available once connected
        if self.entity_description.key in ("timer", "status"):
            return True
        return self.entity_description.key in self.device.result

    @property
    def native_value(self) -> str | int | float | None:
        key = self.entity_description.key

        # Timer is synthetic and not from coordinator/device result
        if key == "timer":
            return self._timer_state

        # Prefer coordinator data if available
        if self.coordinator.data:
            value = self.coordinator.data.get(key)
            if value is not None:
                self._last_valid_value = value
                
            # _LOGGER.warning(f"🔍 Sensor {self.entity_id} sees value: {value} from key '{key}'")
            
            return self._last_valid_value or 0

        # Fallback to last known value
        return self._last_valid_value or 0


class HairDryerPositionSensor(HairDryerEntity, SensorEntity):
    """Hair dryer physical switch position independent of the configured speed."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["off", "1", "2"]
    _attr_icon = "mdi:toggle-switch"

    @property
    def native_value(self) -> str | None:
        position = self.coordinator.data.switch_position
        if position is None:
            return None
        return "off" if position == 0 else str(position)


class HairDryerAirspeedSensor(HairDryerEntity, SensorEntity):
    """Hair dryer airspeed selected for the active switch position."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["off", "low", "high"]
    _attr_icon = "mdi:fan"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.airspeed


class HairDryerTemperatureSensor(HairDryerEntity, SensorEntity):
    """Hair dryer last manual temperature selection."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["cold", "warm", "hot"]
    _attr_icon = "mdi:thermometer"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.temperature

    @property
    def extra_state_attributes(self) -> dict:
        state = self.coordinator.data
        if state.temperature is None:
            return {}
        return {
            "code": state.temperature_code,
            "led_color": {"cold": "blue", "warm": "yellow", "hot": "red"}[state.temperature],
        }


class HairDryerTemperatureIntensitySensor(HairDryerEntity, SensorEntity):
    """Hair dryer warm and hot have independent intensity settings."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["none", "low", "medium", "high"]
    _attr_icon = "mdi:thermometer-lines"

    @property
    def native_value(self) -> str | None:
        state = self.coordinator.data
        return "none" if state.temperature == "cold" else state.temperature_intensity


class HairDryerModeSensor(HairDryerEntity, SensorEntity):
    """Operating mode reported by the hair dryer."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(MODE_OPTIONS)
    _attr_icon = "mdi:hair-dryer"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.mode

    @property
    def extra_state_attributes(self) -> dict:
        state = self.coordinator.data
        if state.mode == "child":
            return {
                "led_color": "yellow", "led_effect": "blinking",
                "child_lock": state.child_lock,
            }
        if state.mode == "nourishing":
            return {"led_color": "purple"}
        if state.mode == "temperature_cycling" and state.cycling:
            return {key: getattr(state.cycling, key) for key in CYCLING_FIELDS}
        return {}


class HairDryerDiagnosticSensor(HairDryerEntity, SensorEntity):
    """Optional hair dryer diagnostics."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False


class HairDryerFirmwareSensor(HairDryerDiagnosticSensor):
    """Last firmware version reported by hair dryer."""

    _attr_icon = "mdi:chip"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.firmware_version


class HairDryerModeMessageSensor(HairDryerDiagnosticSensor):
    """Retain the latest special-mode message for debugging"""

    _attr_icon = "mdi:gesture-tap-button"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.last_mode_payload


class HairDryerLastEventSensor(HairDryerDiagnosticSensor):
    """Report the latest verified event for debugging"""

    _attr_icon = "mdi:bluetooth"

    @property
    def native_value(self) -> str | None:
        event = self.coordinator.data.last_event
        return event.code if event else None

    @property
    def extra_state_attributes(self) -> dict:
        event = self.coordinator.data.last_event
        if event is None:
            return {}
        attributes = {"sequence": event.sequence, "payload_hex": event.payload}
        if event.code == "C103":
            attributes["status_flags"] = list(event.status_flags)
        return attributes


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    if is_hair_dryer_entry(entry):
        async_add_entities([
            HairDryerPositionSensor(entry.runtime_data, "swift4_switch_position"),
            HairDryerAirspeedSensor(entry.runtime_data, "swift4_airspeed"),
            HairDryerTemperatureSensor(entry.runtime_data, "swift4_temperature"),
            HairDryerTemperatureIntensitySensor(entry.runtime_data, "swift4_temperature_intensity"),
            HairDryerModeSensor(entry.runtime_data, "swift4_mode"),
            HairDryerFirmwareSensor(entry.runtime_data, "swift4_firmware"),
            HairDryerModeMessageSensor(entry.runtime_data, "swift4_mode_message"),
            HairDryerLastEventSensor(entry.runtime_data, "swift4_last_event"),
        ])
        return

    device_ids = entry.data.get("devices", [])
    entities = []

    for address in device_ids:
        # Try global registry first
        data = DEVICE_REGISTRY.get(entry.entry_id, {}).get(address)

        # Fallback to hass.data if dispatcher not yet triggered
        if not data:
            data = hass.data[DOMAIN][entry.entry_id].get(address)

        if isinstance(data, LaifenData):
            for description in SENSOR_TYPES:
                entities.append(
                    LaifenSensor(data.device, data.coordinator, description)
                )

    if entities:
        async_add_entities(entities)
    else:
        _LOGGER.debug("No valid Laifen sensor entities to add.")
