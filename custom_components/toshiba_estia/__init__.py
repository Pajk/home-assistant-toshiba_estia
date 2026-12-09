"""The Toshiba AC integration."""

from __future__ import annotations

import asyncio
import datetime
import logging

import aiohttp
from toshiba_estia.device_manager import ToshibaAcDeviceManager
from toshiba_estia.device.properties import ToshibaAcDeviceEnergyConsumption
from toshiba_estia.utils.http_api import ToshibaAcHttpApi

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN

# Since ~2026-07-16 Toshiba's WAF returns 429 on /api/Consumer/Login unless a
# Device-ID header (any 16-hex value) is present. The pinned toshiba-estia
# library (v0.1.2) doesn't send one, so inject it as an aiohttp session
# default until upstream ships a fix.
# See https://github.com/h4de5/home-assistant-toshiba_ac/issues/297
_WAF_DEVICE_ID = "a1b2c3d4e5f60718"

_original_http_connect = ToshibaAcHttpApi.connect


async def _http_connect_with_device_id(self):
    if not self.session:
        self.session = aiohttp.ClientSession(headers={"Device-ID": _WAF_DEVICE_ID})
    await _original_http_connect(self)


ToshibaAcHttpApi.connect = _http_connect_with_device_id


# The library asks GetGroupACEnergyConsumption for FromUtcTime="2026",
# Timezone="UTC" and sums the values as integer Wh. The app sends ISO-8601
# UTC bounds, a Windows timezone name and IsSunday, and the values are kWh.
_MS_TIMEZONE_BY_OFFSET = {
    0: "GMT Standard Time",
    60: "Central Europe Standard Time",
    120: "E. Europe Standard Time",
}


def _ms_time(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


async def _get_devices_energy_consumption(self, ac_unique_ids):
    now = datetime.datetime.now().astimezone()
    start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    end = now.replace(month=12, day=31, hour=23, minute=59, second=59, microsecond=0)
    # Standard (winter) offset, as in the app's timezone table.
    offset_min = int(start.utcoffset().total_seconds() // 60)
    post = {
        "ACDeviceUniqueIdList": ac_unique_ids,
        "Timezone": _MS_TIMEZONE_BY_OFFSET.get(offset_min, "UTC"),
        "Type": "EnergyYear",
        "FromUtcTime": _ms_time(start),
        "ToUtcTime": _ms_time(end),
        "IsEstia": True,
        "IsSunday": False,
    }
    res = await self.request_api(self.AC_ENERGY_CONSUMPTION_PATH, post=post)
    _LOGGER.debug("Energy consumption response: %s", res)

    ret = {}
    for ac in res or []:
        try:
            kwh = sum(float(item["Energy"]) for item in ac["EnergyConsumption"] or [])
        except (KeyError, TypeError, ValueError):
            continue
        ret[ac["ACDeviceUniqueId"]] = ToshibaAcDeviceEnergyConsumption(
            round(kwh * 1000), start.astimezone(datetime.timezone.utc)
        )
    return ret


ToshibaAcHttpApi.get_devices_energy_consumption = _get_devices_energy_consumption

PLATFORMS = ["climate", "sensor", "water_heater", "binary_sensor", "switch"]

TEMPERATURE_REFRESH = datetime.timedelta(minutes=5)

SETUP_TIMEOUT = 60  # seconds — Azure IoT MQTT negotiation needs time at startup

_LOGGER = logging.getLogger(__name__)


async def sas_token_updated_for_entry(
    hass: HomeAssistant, entry: ConfigEntry, new_sas_token: str
):
    """Update SAS token."""
    _LOGGER.info("SAS token updated")

    new_data = {**entry.data, "sas_token": new_sas_token}
    hass.config_entries.async_update_entry(entry, data=new_data)


def add_sas_token_updated_callback_for_entry(
    hass: HomeAssistant, entry: ConfigEntry, device_manager: ToshibaAcDeviceManager
):
    """Set up SAS token update callback."""

    async def wrapper_callback(new_sas_token: str):
        await sas_token_updated_for_entry(hass, entry, new_sas_token)

    device_manager.on_sas_token_updated_callback.add(wrapper_callback)


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the Toshiba Estia component."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Toshiba AC from a config entry."""
    device_manager = ToshibaAcDeviceManager(
        entry.data["username"],
        entry.data["password"],
        entry.data["device_id"],
        entry.data["sas_token"],
    )

    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            await device_manager.connect()
    except Exception as ex:
        _LOGGER.warning("Initial connection failed: %s. Trying new sas_token...", ex)
        try:
            await device_manager.shutdown()
        except Exception:
            pass
        device_manager = ToshibaAcDeviceManager(
            entry.data["username"], entry.data["password"], entry.data["device_id"]
        )
        try:
            async with asyncio.timeout(SETUP_TIMEOUT):
                new_sas_token = await device_manager.connect()
            new_data = {**entry.data, "sas_token": new_sas_token}
            hass.config_entries.async_update_entry(entry, data=new_data)
        except Exception as ex2:
            try:
                await device_manager.shutdown()
            except Exception:
                pass
            raise ConfigEntryNotReady(
                "Toshiba cloud not reachable, will retry"
            ) from ex2

    # Pre-fetch devices so platform setup doesn't make additional cloud calls.
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            await device_manager.get_devices()
    except Exception as ex:
        try:
            await device_manager.shutdown()
        except Exception:
            pass
        raise ConfigEntryNotReady(
            "Failed to fetch devices, will retry"
        ) from ex

    add_sas_token_updated_callback_for_entry(hass, entry, device_manager)

    hass.data[DOMAIN][entry.entry_id] = device_manager

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _refresh_sensor_temperatures(_now) -> None:
        # Water temperatures only arrive with CMD_HEARTBEAT_ESTIA, which the
        # cloud rarely sends. The app reloads them over HTTP, so do the same.
        for device in await device_manager.get_devices():
            try:
                await device.load_additional_device_info()
                await device.state_changed()
            except Exception as ex:  # cloud hiccups must not break the timer
                _LOGGER.debug("Refreshing Estia temperatures failed: %s", ex)

    entry.async_on_unload(
        async_track_time_interval(hass, _refresh_sensor_temperatures, TEMPERATURE_REFRESH)
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.error("Unload Toshiba integration")
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        device_manager: ToshibaAcDeviceManager = hass.data[DOMAIN][entry.entry_id]
        try:
            await device_manager.shutdown()
        except Exception as ex:
            _LOGGER.error("Error while unloading Toshiba integration %s", ex)
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok
