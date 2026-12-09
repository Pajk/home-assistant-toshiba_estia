"""The Toshiba AC integration."""

from __future__ import annotations

import asyncio
import datetime
import random
import logging

import aiohttp
from toshiba_estia.device_manager import ToshibaAcDeviceManager
from toshiba_estia.device.properties import ToshibaAcDeviceEnergyConsumption
from toshiba_estia.utils import retry_on_exception, retry_with_timeout
from toshiba_estia.utils.http_api import ToshibaAcHttpApi, ToshibaAcHttpApiError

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


# The library wraps every cloud request in a 5 s timeout and backs off up to
# 60 s (times the attempt) between retries. Toshiba's API often needs a few
# seconds, so a single slow answer pushed setup past SETUP_TIMEOUT ("Failed to
# fetch devices") and HA retried much later. Re-wrap the undecorated request
# with a longer timeout and short backoffs.
_raw_request_api = ToshibaAcHttpApi.request_api.__wrapped__.__wrapped__
ToshibaAcHttpApi.request_api = retry_with_timeout(timeout=20, retries=2, backoff=5)(
    retry_on_exception(exceptions=ToshibaAcHttpApiError, retries=2, backoff=5)(
        _raw_request_api
    )
)


# GetGroupACEnergyConsumption for a whole year can take longer than the
# library's 5 s request timeout, which surfaced as an empty "Fetching energy
# consumption failed". Send the same request with a longer timeout. Keep the
# library's body: the app-style body (ISO times, Windows timezone, IsSunday)
# is rejected with 403 by Toshiba's Azure Application Gateway WAF. Values are Wh.
_ENERGY_TIMEOUT = aiohttp.ClientTimeout(total=30)


async def _get_devices_energy_consumption(self, ac_unique_ids):
    year = datetime.datetime.now().year
    since = datetime.datetime(year, 1, 1).astimezone(datetime.timezone.utc)
    post = {
        "ACDeviceUniqueIdList": ac_unique_ids,
        "FromUtcTime": str(year),
        "Timezone": "UTC",
        "ToUtcTime": str(year + 1),
        "Type": "EnergyYear",
        "IsEstia": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"{self.access_token_type} {self.access_token}",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    if not self.session:
        self.session = aiohttp.ClientSession(headers={"Device-ID": _WAF_DEVICE_ID})
    # Toshiba's gateway answers this endpoint with 403 at random (a live probe
    # got 200 and 403 for identical requests). Retry like the official app:
    # up to 5 retries on any non-success status except 401/429, waiting
    # 2, 4, 8, 16 and 32 s (plus jitter).
    url = self.BASE_URL + self.AC_ENERGY_CONSUMPTION_PATH
    statuses = []
    body = None
    for attempt in range(6):
        if attempt:
            await asyncio.sleep(2**attempt + random.uniform(0, 0.1))
        # Fresh, cookie-less session per attempt: the shared library session
        # carries gateway cookies and got 403 every time, while the same
        # request from a new client (live probe) passed about half the time.
        async with aiohttp.ClientSession(
            headers={"Device-ID": _WAF_DEVICE_ID}
        ) as session, session.post(
            url, json=post, headers=headers, timeout=_ENERGY_TIMEOUT
        ) as response:
            statuses.append(response.status)
            if response.status == 200:
                body = await response.json()
                break
            if response.status in (401, 429):
                break
    _LOGGER.debug("Energy consumption HTTP statuses: %s", statuses)
    if body is None:
        raise RuntimeError(f"HTTP {statuses}")
    if not body.get("IsSuccess"):
        raise RuntimeError(body.get("Message") or "IsSuccess false")
    _LOGGER.debug("Energy consumption response: %s", body["ResObj"])

    ret = {}
    for ac in body["ResObj"] or []:
        try:
            wh = sum(float(item["Energy"]) for item in ac["EnergyConsumption"] or [])
        except (KeyError, TypeError, ValueError):
            continue
        ret[ac["ACDeviceUniqueId"]] = ToshibaAcDeviceEnergyConsumption(round(wh), since)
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
