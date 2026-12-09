"""Switches for Estia functions (merit byte), as in the Toshiba Home AC Control app."""
from __future__ import annotations

import logging
from typing import Any

from toshiba_estia.device import ToshibaAcDevice

from homeassistant.components.switch import SwitchEntity

from .const import DOMAIN
from .entity import ToshibaAcStateEntity
from .estia_compat import _raw_byte, set_merit_flag

_LOGGER = logging.getLogger(__name__)

# key, name, merit bit (state byte 19 / command byte 10), icon
_FUNCTIONS = [
    ("night_setback", "Night setback", 0x08, "mdi:weather-night"),
    ("hot_water_boost", "Hot water boost", 0x10, "mdi:water-boiler"),
    ("anti_bacteria", "Anti bacteria", 0x20, "mdi:bacteria-outline"),
    ("frost_protection", "Frost protection", 0x02, "mdi:snowflake-alert"),
    ("silent_mode", "Silent mode", 0x04, "mdi:volume-off"),
]


async def async_setup_entry(hass, config_entry, async_add_devices):
    """Add Estia function switches."""
    device_manager = hass.data[DOMAIN][config_entry.entry_id]
    entities = [
        ToshibaEstiaFunctionSwitch(device, *function)
        for device in await device_manager.get_devices()
        for function in _FUNCTIONS
    ]
    async_add_devices(entities)


class ToshibaEstiaFunctionSwitch(ToshibaAcStateEntity, SwitchEntity):
    """One Estia function flag."""

    _attr_has_entity_name = True

    def __init__(self, device: ToshibaAcDevice, key: str, name: str, bit: int, icon: str):
        super().__init__(device)
        self._bit = bit
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{device.ac_unique_id}_{key}_switch"

    @property
    def is_on(self) -> bool | None:
        raw = _raw_byte(self._device, 19)
        if raw in (None, 0xFF):
            return None
        return bool(raw & self._bit)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await set_merit_flag(self._device, self._bit, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await set_merit_flag(self._device, self._bit, False)
