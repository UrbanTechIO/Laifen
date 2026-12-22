from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import logging

from bleak import BleakClient, BleakError, BleakScanner
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CONF_DEVICE_TYPE,
    CONF_MODEL,
    DEVICE_TIMEOUT,
    DEVICE_TYPE_HAIR_DRYER,
    DOMAIN,
    HAIR_DRYER_MODEL_NAMES,
    MODEL_SWIFT4,
    UPDATE_SECONDS,
)
from .laifen import Laifen
from .laifen.laifen import (
    CHARACTERISTIC_UUID,
    SERVICE_UUID,
    HairDryerSession,
    HairDryerState,
)
from .models import LaifenData, DEVICE_REGISTRY, DEVICE_SIGNAL

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SWITCH, Platform.NUMBER, Platform.SELECT, Platform.BINARY_SENSOR]
HAIR_DRYER_PLATFORMS = [
    Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT, Platform.SWITCH, Platform.NUMBER,
]
_LOGGER = logging.getLogger(__name__)

class MockBLEDevice:
    def __init__(self, address):
        self.address = address
        self.name = "Laifen"

LAST_KNOWN_STORE_VERSION = 1
LAST_KNOWN_FILENAME = f"{DOMAIN}_last_known.json"

class LaifenCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, laifen: Laifen, device_address: str):
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_SECONDS),
        )
        self.laifen = laifen
        self.device_address = device_address
        self.lock = asyncio.Lock()
        self._first_message = True
        self.device_asleep = False
        self._reconnecting = asyncio.Lock()
        self._store = Store(hass, LAST_KNOWN_STORE_VERSION, LAST_KNOWN_FILENAME)


    async def _async_update_data(self):
        if self.device_asleep:
            _LOGGER.debug(f"{self.device_address} is asleep. Skipping update.")
            restored = await self._async_restore_data()
            self.async_set_updated_data(restored or {})
            return restored or {}
        
        if not self.laifen:
            _LOGGER.debug(f"{self.device_address}: coordinator has no device yet; restoring cached data.")
            restored = await self._async_restore_data()
            self.async_set_updated_data(restored or {})
            return restored or {}


        try:
            # Add timeout for the entire operation
            async with asyncio.timeout(30):
                # V2 Pro (Wave Pro) is local_push and streams its full status
                # via notifications (periodic 0xC1-03 broadcasts plus
                # change-triggered 0x81-03 updates). While brushing, it also
                # streams high-frequency 0x82-0x0C/0x82-0x0D telemetry.
                # Issuing an additional GATT *read* every UPDATE_SECONDS on
                # top of that flood was found to overwhelm the connection
                # during brushing, causing repeated disconnects/reconnects
                # and dropped writes (e.g. power-off not taking effect).
                # For V2 Pro, skip the read entirely and rely purely on
                # push notifications — just check connection health below.
                if self.laifen._proto_version != "v2pro":
                    await self.laifen.gatherdata()

                if self.laifen.result:
                    # Always check connection, even if not Running
                    if not self.laifen.client or not self.laifen.client.is_connected:
                        _LOGGER.debug(f"{self.device_address} appears disconnected — attempting immediate reconnect.")
                        if not await self.laifen._aggressive_reconnect(max_attempts=5):
                            _LOGGER.warning("Reconnection failed for %s, marking asleep", self.device_address)
                            self.device_asleep = True
                            return await self._async_restore_data() or {}

                    await self._async_store_data(self.laifen.result)
                    return self.laifen.result

                else:
                    # No new data - use cached but don't mark as asleep yet
                    cached = await self._async_restore_data()
                    if cached:
                        self.async_set_updated_data(cached)
                        return cached
                    
                    # Only mark as asleep if we have no data at all
                    self.device_asleep = True
                    cached = await self._async_restore_data()
                    self.async_set_updated_data(cached or {})
                    return cached or {}

                    
        except (BleakError, asyncio.TimeoutError) as e:
            _LOGGER.debug(f"BLE error during update: {e}. Will retry before marking asleep.")
            # Don't immediately mark as asleep - will happen automatically if retries fail
            cached = await self._async_restore_data()
            self.async_set_updated_data(cached or {})
            return cached or {}

    async def _async_store_data(self, data: dict):
        all_data = await self._store.async_load() or {}
        all_data[self.device_address] = data
        await self._store.async_save(all_data)

    async def _async_restore_data(self) -> dict | None:
        all_data = await self._store.async_load() or {}
        return all_data.get(self.device_address)

    @callback
    def async_handle_notification(self, data):
        # Keep entities live and also persist for future sleeps/restarts
        self.async_set_updated_data(data)
        # Persist in background
        self.hass.async_create_task(self._async_store_data(data))


    async def async_config_entry_first_refresh(self):
        max_attempts = 10
        attempts = 0
        while attempts < max_attempts:
            try:
                await self.async_refresh()
                break
            except UpdateFailed:
                attempts += 1
                # _LOGGER.debug("Device not reachable, retrying in 30 seconds...")
                await asyncio.sleep(30)


def is_hair_dryer_entry(entry: ConfigEntry) -> bool:
    """For entries stored the model in device_type."""
    return entry.data.get(CONF_DEVICE_TYPE) in (DEVICE_TYPE_HAIR_DRYER, MODEL_SWIFT4)


class HairDryerCoordinator(DataUpdateCoordinator[HairDryerState]):
    """One session per configured dryer, independent of the brush client."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=entry.title)
        model = entry.data.get(CONF_MODEL, entry.data[CONF_DEVICE_TYPE])
        if model not in HAIR_DRYER_MODEL_NAMES:
            raise ConfigEntryError(f"Unsupported Laifen hair dryer model: {model}")
        self.data = HairDryerState()
        self.address = entry.data["devices"][0]
        self._entry_id = entry.entry_id
        # Retain the last known firmware when HA restarts with the dryer off.
        device = self._registry_device(dr.async_get(hass))
        self.device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, self.address)},
            manufacturer="Laifen",
            model=HAIR_DRYER_MODEL_NAMES[model],
            name=entry.title,
        )
        if device and device.sw_version:
            self.firmware_version = device.sw_version
        self._client: BleakClient | None = None
        self._session: HairDryerSession | None = None
        self._connecting: asyncio.Task | None = None
        self._stopped = False

    def _registry_device(self, registry: dr.DeviceRegistry) -> dr.DeviceEntry | None:
        """Match the hair dryer only within its own config entry."""
        for device in dr.async_entries_for_config_entry(registry, self._entry_id):
            if (DOMAIN, self.address) in device.identifiers:
                return device
        return None

    @property
    def firmware_version(self) -> str | None:
        """Read shared metadata on both legacy and dataclass versions of HA."""
        info = self.device_info
        if isinstance(info, dict):
            return info.get("sw_version")
        return info.sw_version

    @firmware_version.setter
    def firmware_version(self, version: str) -> None:
        info = self.device_info
        if isinstance(info, dict):
            info["sw_version"] = version
        else:
            info.sw_version = version

    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    def can_set(self, key: str) -> bool:
        return bool(self.connected and self._session and self._session.can_set(key))

    async def async_adjust(self, key: str, value: str | float | bool) -> None:
        session = self._session
        if session is None or not self.can_set(key):
            raise HomeAssistantError("Hair dryer setting unavailable in the current mode")
        try:
            await session.adjust(**{key: value})
        except TimeoutError as err:
            raise HomeAssistantError("Timed out waiting for the hair dryer to respond") from err
        except (ValueError, BleakError, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    @callback
    def async_start(self, entry: ConfigEntry) -> None:
        # HA replays matching cached advertisements and supplies a new BLEDevice
        # when the hair dryer is switched back on, including via Bluetooth proxies.
        entry.async_on_unload(
            bluetooth.async_register_callback(
                self.hass,
                self._discovered,
                {"address": self.address, "connectable": True},
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )
        entry.async_on_unload(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.async_stop)
        )

    @callback
    def _discovered(self, info, change) -> None:
        if self._stopped or self._client is not None:
            return
        if self._connecting and not self._connecting.done():
            return
        self._connecting = self.hass.async_create_task(self._connect(info.device))

    async def _connect(self, device) -> None:
        try:
            client = await establish_connection(
                BleakClient, device, self.name,
                disconnected_callback=self._disconnected, max_attempts=2,
            )
            self._client = client
            service = client.services.get_service(SERVICE_UUID)
            char = service.get_characteristic(CHARACTERISTIC_UUID) if service else None
            if not char or "notify" not in char.properties:
                raise BleakError("Swift 4 FF01/FF02 notifications unavailable")

            async def write(packet: bytes) -> None:
                if self._stopped or self._client is not client or not client.is_connected:
                    raise BleakError("Swift 4 disconnected")
                await client.write_gatt_char(char, packet, response=True)

            def publish(state: HairDryerState) -> None:
                self.async_set_updated_data(state)
                # The double-press event identifies Child mode but omits
                # the lock bit. Get it from a fresh status on physical entry.
                if (
                    state.last_event and state.last_event.code == "8109"
                    and state.mode == "child" and "write" in char.properties
                ):
                    self.hass.async_create_task(self._refresh_status(session))

            # A notification can arrive before start_notify returns.
            session = HairDryerSession(self.data, write, publish)
            self._session = session
            self.data = session.state
            await client.start_notify(char, lambda sender, data: session.receive(data))
            if self._session is not session or self._stopped:
                return
            self.async_set_updated_data(self.data)
            # A plain GATT read echoes the last command. The actual status
            # arrives as a notification after a 4103 write with response.
            if "write" in char.properties:
                await self._refresh_status(session)
                await self._refresh_firmware(session)
        except (BleakError, TimeoutError, OSError) as err:
            _LOGGER.debug("Swift 4 connection failed for %s: %s", self.address, err)
            await self._disconnect()
            self._wait_for_advertisement()

    async def _refresh_status(self, session: HairDryerSession) -> None:
        try:
            await session.refresh()
        except (BleakError, OSError) as err:
            # A missing snapshot must not disable physical button events.
            _LOGGER.debug("Swift 4 status unavailable: %s", err)

    async def _refresh_firmware(self, session: HairDryerSession) -> None:
        """Update HA's device page and the diagnostic sensor after a valid reply."""
        try:
            version = await session.read_firmware()
        except (BleakError, OSError) as err:
            _LOGGER.debug("Swift 4 firmware unavailable: %s", err)
            return
        if not version or self._session is not session or self._stopped:
            return
        registry = dr.async_get(self.hass)
        device = self._registry_device(registry)
        if device and device.sw_version != version:
            registry.async_update_device(device.id, sw_version=version)
        if self.firmware_version != version:
            self.firmware_version = version
            self.async_set_updated_data(self.data)

    @callback
    def _disconnected(self, client: BleakClient) -> None:
        if self._client is client:
            self._client = None
            self._close_session()
            self._wait_for_advertisement()

    @callback
    def _close_session(self) -> None:
        if self._session:
            self._session.close()
            self._session = None

    @callback
    def _wait_for_advertisement(self) -> None:
        if self._stopped:
            return
        # Keep the last event for diagnostics, even if the final notification
        # is followed immediately by a disconnect.
        self.async_set_updated_data(self.data.disconnected())
        clear = getattr(bluetooth, "async_clear_advertisement_history", None)
        if clear:
            clear(self.hass, self.address)

    async def _async_update_data(self) -> HairDryerState:
        """Manual refreshes must never send a toothbrush poll."""
        return self.data

    async def _disconnect(self) -> None:
        self._close_session()
        client, self._client = self._client, None
        if client and client.is_connected:
            # Bleak stops the notification subscription on disconnect.
            with suppress(BleakError, TimeoutError, OSError):
                await client.disconnect()

    async def async_stop(self, event: Event | None = None) -> None:
        self._stopped = True
        self._close_session()
        if self._connecting and not self._connecting.done():
            self._connecting.cancel()
            with suppress(asyncio.CancelledError):
                await self._connecting
        await self._disconnect()


class HairDryerEntity(CoordinatorEntity[HairDryerCoordinator]):
    """Shared metadata for hair dryer entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: HairDryerCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        # Keep the existing swift4_* registry and translation keys on upgrades.
        self._attr_unique_id = f"{coordinator.address}_{key}"
        self._attr_translation_key = key


class HairDryerControl(HairDryerEntity):
    """Controls share the same availability rules as BLE writes."""

    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator: HairDryerCoordinator, setting: str) -> None:
        super().__init__(coordinator, f"swift4_set_{setting}")
        self.setting = setting

    @property
    def available(self) -> bool:
        return self.coordinator.can_set(self.setting)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Laifen for multiple devices, restoring stored devices and ensuring passive Bluetooth detection."""

    if is_hair_dryer_entry(entry):
        entry.runtime_data = HairDryerCoordinator(hass, entry)
        await hass.config_entries.async_forward_entry_setups(entry, HAIR_DRYER_PLATFORMS)
        entry.runtime_data.async_start(entry)
        return True

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(entry.entry_id, {})  # don't overwrite on reload
    entry_data = hass.data[DOMAIN][entry.entry_id]
    laifens = hass.data[DOMAIN].setdefault("laifens", [])

    stored_devices = entry_data
    addresses = entry.data.get("devices", []) or list(stored_devices.keys())

    if not addresses:
        _LOGGER.warning("No Laifen devices found. Setup aborted until a device is added.")
        raise ConfigEntryNotReady

    ble_devices = []
    for addr in addresses:
        device = bluetooth.async_ble_device_from_address(hass, addr.upper(), True)
        if not device:
            _LOGGER.debug(f"[Startup] BLE device {addr} not found (likely sleeping). Will restore passively.")
        ble_devices.append(device)

    for addr, ble_device in zip(addresses, ble_devices):
        restored = None  # ✅ Always define restored

        if addr in entry_data and isinstance(entry_data[addr], LaifenData):
            # Device already initialized
            laifen = entry_data[addr].device
            coordinator = entry_data[addr].coordinator
            has_cached_data = True  # Because we have previous data for this device
            restored = await coordinator._async_restore_data()
            _LOGGER.debug(f"Restored Laifen {addr} from previous data.")
        else:
            # First time initialization
            coordinator = LaifenCoordinator(hass, None, addr)
            laifen = Laifen(ble_device or MockBLEDevice(addr), coordinator)
            coordinator.laifen = laifen
            entry_data[addr] = LaifenData(entry.title, laifen, coordinator)
            DEVICE_REGISTRY.setdefault(entry.entry_id, {})[addr] = entry_data[addr]
            async_dispatcher_send(hass, f"{DEVICE_SIGNAL}_{entry.entry_id}_{addr}")

            restored = await coordinator._async_restore_data()
            has_cached_data = restored is not None

            if has_cached_data:
                coordinator.data = restored
                coordinator.async_set_updated_data(restored)
                laifen.result = restored
                _LOGGER.warning(f"Restored Laifen {addr} from saved state.")
            else:
                laifen.result = {}
                _LOGGER.warning(f"Initialized new Laifen {addr}.")


        laifens.append(laifen)
        laifen.device_asleep = False


        if ble_device and await laifen.connect():
            await laifen.start_notifications()
            await coordinator.async_request_refresh()
        elif restored:
            # _LOGGER.warning(f"Device {addr} is sleeping. Restoring last known values.")
            coordinator.data = restored
            coordinator.async_set_updated_data(restored)
        else:
            _LOGGER.debug(f"Device {addr} is unavailable and no cached data found. Entities may state unavailable.")

    # ✅ Register Passive Bluetooth Callbacks for Wake-Ups and Data Updates
    for addr in addresses:
        entry.async_on_unload(
            bluetooth.async_register_callback(
                hass,
                lambda service_info, change: asyncio.create_task(_async_device_recovery(hass, entry, service_info)),
                {"address": addr},
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )

    return True


async def _async_stop(hass: HomeAssistant, event: Event) -> None:
    """Close all connections on shutdown."""
    laifens = hass.data.get(DOMAIN, {}).get("laifens", [])
    for laifen in laifens:
        await laifen.stop_notifications()
        await laifen.disconnect()

    # _LOGGER.warning("Laifen devices successfully disconnected.")


async def _async_device_recovery(hass: HomeAssistant, entry: ConfigEntry, service_info):
    """Recover Laifen devices when they wake up via passive Bluetooth events."""

    device_address = service_info.device.address
    _LOGGER.debug(f"Bluetooth recovery callback fired for {device_address}")

    entry_devices: dict[str, LaifenData] = hass.data[DOMAIN][entry.entry_id]

    if device_address in entry_devices:
        _LOGGER.debug(f"Laifen {device_address} detected via Bluetooth callback! Restoring connection...")

        laifen_data = entry_devices.get(device_address)
        if not isinstance(laifen_data, LaifenData):
            # _LOGGER.debug(f"Device {device_address} is stored incorrectly. Expected LaifenData but got {type(laifen_data)}.")
            return

        laifen = laifen_data.device
        # laifen.coordinator = laifen_data.coordinator  # ✅ ensure linked
        coordinator = laifen_data.coordinator  # ✅ ensure linked

        if laifen.client and laifen.client.is_connected:
            _LOGGER.debug(f"{device_address} is already connected. Skipping recovery.")
            return

        _LOGGER.debug(f"Old device for {device_address}: {laifen.ble_device}")
        await laifen.set_ble_device(service_info.device)
        _LOGGER.debug(f"Updated device for {device_address}: {laifen.ble_device}")

        # If the passive scan gave an incomplete device, refresh it from a full scan
        if not getattr(service_info.device, "details", None):
            devices = await BleakScanner.discover()
            for dev in devices:
                if dev.address.lower() == device_address.lower():
                    await laifen.set_ble_device(dev)
                    break

        # Force new BleakClient to avoid stale connection object
        laifen.client = BleakClient(laifen.ble_device)

        
        if await laifen.connect():
            await laifen.start_notifications()
            await laifen.coordinator.async_request_refresh()
            _LOGGER.debug(f"Successfully reconnected to {device_address}.")
        else:
            _LOGGER.debug(f"Failed to reconnect {device_address}. Retrying on next callback event.")
    else:
        # ✅ Do not register new devices here
        _LOGGER.debug(f"Laifen {device_address} detected but not found in registered devices. Skipping recovery.")


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    data_dict = hass.data[DOMAIN].get(entry.entry_id, {})
    for dev_addr, data in data_dict.items():
        if isinstance(data, LaifenData):
            await data.coordinator.async_request_refresh()
        else:
            _LOGGER.debug(f"Skipping refresh for unexpected object {dev_addr}: {type(data)}")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and disconnect all devices."""
    if is_hair_dryer_entry(entry):
        if not await hass.config_entries.async_unload_platforms(entry, HAIR_DRYER_PLATFORMS):
            return False
        await entry.runtime_data.async_stop()
        return True

    entry_devices = hass.data[DOMAIN].get(entry.entry_id, {})
    for addr, data in entry_devices.items():
        if isinstance(data, LaifenData):
            try:
                await data.device.stop_notifications()
                await data.device.disconnect()
                # _LOGGER.debug(f"Disconnected Laifen device {addr}")
            except Exception as e:
                _LOGGER.debug(f"Error disconnecting {addr}: {e}")

    hass.data[DOMAIN].pop(entry.entry_id, None)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
