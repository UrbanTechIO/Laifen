"""Config flow for Laifen BLE devices."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import bluetooth
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_DEVICE_TYPE,
    CONF_MODEL,
    DEVICE_TYPE_HAIR_DRYER,
    DOMAIN,
    HAIR_DRYER_MODEL_NAMES,
    HAIR_DRYER_MODELS,
)
from .laifen.laifen import SERVICE_UUID

_LOGGER = logging.getLogger(__name__)


def _device_name(info) -> str:
    """Prefer the advertised model to a cached adapter alias."""
    advertisement = getattr(info, "advertisement", None)
    return getattr(advertisement, "local_name", None) or info.name or ""


def _hair_dryer_model(name: str) -> str | None:
    """Match only supported dryer prefixes, even when FF01 is advertised."""
    for prefix, model in HAIR_DRYER_MODELS.items():
        if name.startswith(prefix):
            return model
    return None


def _device_title(info) -> str | None:
    """Identify the family before connecting. FF01 is shared across families."""
    name = _device_name(info)
    if model := _hair_dryer_model(name):
        return f"Laifen {HAIR_DRYER_MODEL_NAMES[model]} ({name})"
    if name.startswith("LFHD"):
        return None
    if name.startswith("LFTB") or SERVICE_UUID in (info.service_uuids or []):
        return f"Laifen Toothbrush ({name or info.address})"
    return None


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Laifen."""

    VERSION = 1

    def _configured(self) -> set[str]:
        # Older entries only stored a list of addresses, without a unique ID.
        return {
            address.upper()
            for entry in self._async_current_entries()
            for address in entry.data.get("devices", [])
        }

    async def _prepare(self, info) -> FlowResult:
        title = _device_title(info)
        if not title:
            return self.async_abort(reason="not_supported")
        if info.address.upper() in self._configured():
            return self.async_abort(reason="already_configured")
        # A pending discovery card must not block adding the device manually.
        await self.async_set_unique_id(
            info.address,
            raise_on_progress=self.source == config_entries.SOURCE_BLUETOOTH,
        )
        self._abort_if_unique_id_configured()
        self._title = title
        self._device_data: dict[str, Any] = {"devices": [info.address]}
        if model := _hair_dryer_model(_device_name(info)):
            self._device_data[CONF_DEVICE_TYPE] = DEVICE_TYPE_HAIR_DRYER
            self._device_data[CONF_MODEL] = model
        return await self.async_step_confirm()

    async def async_step_bluetooth(self, discovery_info) -> FlowResult:
        """Ask before connecting to an automatically discovered device."""
        # An anonymous FF01 advertisement alone is not specific to Laifen.
        name = _device_name(discovery_info)
        if not _hair_dryer_model(name) and not name.startswith(("LFTB", "Laifen Toothbrush")):
            return self.async_abort(reason="not_supported")
        return await self._prepare(discovery_info)

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title=self._title, data=self._device_data)
        self.context["title_placeholders"] = {"name": self._title}
        return self.async_show_form(
            step_id="confirm", description_placeholders={"name": self._title}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Find unconfigured devices in reach of a connectable scanner."""
        if not bluetooth.async_scanner_count(self.hass, connectable=True):
            return self.async_abort(reason="bluetooth_not_available")

        # The cache may be empty for devices that only advertise while awake.
        active_scan = getattr(bluetooth, "async_request_active_scan", None)
        if active_scan is not None:
            try:
                await active_scan(self.hass)
            except Exception as err:
                _LOGGER.debug("Active scan failed: %s", err)

        configured = self._configured()
        self._devices = {
            info.address: info
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if info.address.upper() not in configured and _device_title(info)
        }
        if not self._devices:
            return self.async_abort(reason="no_matching_device_found")
        if len(self._devices) == 1:
            return await self._prepare(next(iter(self._devices.values())))
        return await self.async_step_select_device()

    async def async_step_select_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Address keys distinguish two devices with the same local name."""
        if user_input is not None:
            return await self._prepare(self._devices[user_input["mac_address"]])
        labels = {
            address: f"{_device_title(info)} – {address}"
            for address, info in self._devices.items()
        }
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema({vol.Required("mac_address"): vol.In(labels)}),
        )
