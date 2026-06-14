"""Collector for Anker SOLIX portable power stations (e.g. C300 DC / A1726).

Portable power stations are NOT "sites" in the cloud power_service, so
``update_sites()`` (get_site_list) returns the generic "(10000) Failed to
request" error for such accounts. The correct flow is:

    update_sites()        # best-effort, may fail -> non-fatal
    get_bind_devices()    # discovers devices for site-less accounts
    startMqttSession()    # opens the realtime MQTT stream
    SolixMqttDeviceFactory(api, sn).create_device()  # -> SolixMqttDevicePps
    session.message_poller(topics={dt-prefix+'#'}, trigger_devices={sn})  # bg task: subscribe + auto re-trigger
    mqttdevice.get_status()  # cached realtime dict (battery_soc, *_power, ...)

The KEY step is message_poller(): it is the only component that SUBSCRIBES the
inbound 'dt/.../#' data topic AND keeps re-sending the realtime trigger every
~5s. startMqttSession()/create_device()/realtime_trigger() never subscribe, so
without the poller get_status() stays empty. Once it runs, realtime values
arrive every ~3-5s; get_status() is a local read, so each poll is cheap.
"""
import asyncio
import json
import logging
import time

from aiohttp import ClientSession

logger = logging.getLogger("ankerviewer.client")

# --- library imports (defensive across versions) ---------------------------
AnkerSolixApi = None
SolixMqttDeviceFactory = None
_import_error = None
try:
    from anker_solix_api.api import AnkerSolixApi  # current packaged layout
except Exception as e:  # noqa: BLE001
    try:
        from api.api import AnkerSolixApi  # old repo-local layout
    except Exception as e2:  # noqa: BLE001
        _import_error = f"{e!r} / {e2!r}"
_mqtt_import_error = None
try:
    from anker_solix_api.mqtt_factory import SolixMqttDeviceFactory
except Exception as e:  # noqa: BLE001
    SolixMqttDeviceFactory = None  # MQTT optional; static device info still works
    _mqtt_import_error = repr(e)

# --- field mapping ----------------------------------------------------------
# Realtime keys come from anker_solix_api's mqttmap.py per model. For the C300 DC
# (A1726, this project's device) the 0405 message reports TOTALS as
# ``dc_input_power_total`` / ``dc_output_power_total`` -- NOT ``dc_input_power`` /
# ``ac_output_power`` (those are AC-model fields the C300 DC never emits). Getting
# these wrong leaves input_w/output_w NULL, so the power & daily-energy charts
# stay blank while SOC (which does match) still renders. Order the totals first;
# the rest are fallbacks for AC models / other firmware.
# NOTE: do NOT include battery_capacity / battery_size here -- those are the Wh
# rating (288 for the C300), not the charge %. SOC only arrives via MQTT realtime.
SOC_KEYS = ["battery_soc", "soc", "bat_soc"]
IN_KEYS = ["dc_input_power_total", "ac_input_power_total", "dc_input_power",
           "ac_input_power", "input_power", "photovoltaic_power", "solar_power",
           "pv_power", "charging_power"]
OUT_KEYS = ["output_power_total", "dc_output_power_total", "ac_output_power_total",
            "total_output_power", "output_power", "ac_output_power", "discharge_power"]
TEMP_KEYS = ["temperature", "battery_temperature", "temp"]
REMAIN_KEYS = ["remaining_time", "battery_remaining_time", "time_remaining", "remain_min"]

# Per-port chart: scan every "<port>_power" key, excluding aggregates/totals.
# (The "*_total" keys don't end in "_power" so they're skipped automatically;
# photovoltaic_power is a total input, not a port, so list it explicitly.)
TOTAL_POWER_KEYS = {"output_power", "input_power", "total_output_power", "total_power",
                    "battery_power", "photovoltaic_power"}
PORT_LABELS = {
    "usbc_1_power": "USB-C1", "usbc_2_power": "USB-C2", "usbc_3_power": "USB-C3", "usbc_4_power": "USB-C4",
    "usba_1_power": "USB-A1", "usba_2_power": "USB-A2",
    "ac_output_power": "AC 출력", "dc_input_power": "DC 입력",
    "car_output_power": "시거잭", "dc_output_power": "DC 출력",
}

_NUM_CHARS = set("0123456789.-")


def _num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    s = "".join(ch for ch in str(v) if ch in _NUM_CHARS)
    if s in ("", "-", ".", "-."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _pick(d, keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _extract_ports(dev):
    """Per-port breakdown from flat '<port>_power' keys -> [{name, power, key}]."""
    out = []
    for k, v in dev.items():
        if not isinstance(k, str) or not k.endswith("_power") or k in TOTAL_POWER_KEYS:
            continue
        power = _num(v)
        if power is None:
            continue
        out.append({"name": PORT_LABELS.get(k, k[:-6]), "power": power, "key": k})
    return out


def _build_row(ts, sn, dev):
    remain = _num(_pick(dev, REMAIN_KEYS))
    ports = _extract_ports(dev)
    return {
        "ts": ts,
        "site_id": dev.get("site_id"),
        "device_sn": sn,
        "soc": _num(_pick(dev, SOC_KEYS)),
        "input_w": _num(_pick(dev, IN_KEYS)),
        "output_w": _num(_pick(dev, OUT_KEYS)),
        "remaining_min": int(remain) if remain is not None else None,
        "temp": _num(_pick(dev, TEMP_KEYS)),
        "ports": json.dumps(ports, ensure_ascii=False) if ports else None,
        "raw_json": json.dumps(dev, default=str, ensure_ascii=False),
    }


class AnkerClient:
    # Realtime trigger window (s). message_poller re-sends the 0057 trigger
    # before this expires, so the device keeps publishing.
    TRIGGER_TIMEOUT = 120

    def __init__(self, email, password, country, timezone=None):
        self.email = email
        self.password = password
        self.country = country
        self.timezone = timezone
        self._session = None
        self._api = None
        self._discovered = False
        self._mqtt_started = False
        self._mqtt_session = None    # AnkerSolixMqttSession
        self._poller_task = None     # background message_poller() task
        self._mqtt_devices = {}      # sn -> SolixMqttDevicePps
        self._static = {}            # sn -> static device dict from get_bind_devices

    async def _ensure(self):
        if AnkerSolixApi is None:
            raise RuntimeError(f"anker-solix-api import failed: {_import_error}")
        if self._session is None or self._session.closed:
            self._session = ClientSession()
            self._api = None
            self._discovered = False
            self._mqtt_started = False
            self._mqtt_session = None
            self._poller_task = None
            self._mqtt_devices = {}
        if self._api is None:
            self._api = AnkerSolixApi(
                self.email, self.password, self.country, self._session, logger
            )

        if not self._discovered:
            # update_sites is for solar "sites"; PPS-only accounts error here.
            try:
                await self._api.update_sites()
            except Exception as e:  # noqa: BLE001
                logger.info("update_sites skipped (expected for PPS-only account): %s", e)
            await self._api.get_bind_devices()  # discovers PPS devices
            self._static = {sn: dict(d) for sn, d in (self._api.devices or {}).items()
                            if isinstance(d, dict)}
            logger.info("discovered %d device(s): %s",
                        len(self._static), ", ".join(self._static) or "(none)")
            if not self._static:
                logger.warning(
                    "0 devices on the '%s' server. Your devices may be on the OTHER "
                    "Anker server -- try a different ANKER_COUNTRY (KR->global, DE->EU). "
                    "Run `python -m app.diag` to see which server lists your device.",
                    self.country)
            self._discovered = True

        if not self._mqtt_started and self._static:
            if SolixMqttDeviceFactory is None:
                logger.warning("MQTT unavailable -- factory import failed: %s. "
                               "No realtime SOC/power/ports will be collected.",
                               _mqtt_import_error)
            else:
                await self._start_mqtt()
        return self._api

    async def _start_mqtt(self):
        """Connect MQTT, create device wrappers, and launch the message poller.

        The poller is the ONLY component that actually subscribes the inbound
        'dt/.../#' data topic AND keeps re-sending the realtime trigger; without
        it get_status() stays empty (startMqttSession/create_device/trigger do
        not subscribe).
        """
        try:
            session = await self._api.startMqttSession()
        except Exception as e:  # noqa: BLE001
            logger.warning("startMqttSession raised (no realtime data): %r", e)
            return
        if not session:
            logger.warning("startMqttSession returned no session (MQTT connect failed).")
            return
        self._mqtt_session = session

        topics, trigger_sns = set(), set()
        for sn, dev_dict in (self._api.devices or {}).items():
            try:
                mdev = SolixMqttDeviceFactory(
                    api_instance=self._api, device_sn=sn).create_device()
                self._mqtt_devices[sn] = mdev
                prefix = session.get_topic_prefix(deviceDict=dev_dict)
                topics.add(f"{prefix}#")
                trigger_sns.add(sn)
            except Exception as e:  # noqa: BLE001
                logger.warning("MQTT device setup failed for %s: %r", sn, e)

        if not topics:
            logger.warning("no MQTT topics to subscribe; realtime disabled.")
            return

        # message_poller() loops forever (subscribe + re-trigger every ~5s) until
        # cancelled. Keep a reference so it isn't garbage-collected (a dropped
        # task triggers its cleanup() and tears the session down).
        # msg_callback=None keeps the default api.mqtt_received bridge registered,
        # which is what copies received data into device['mqtt_data'] / get_status().
        self._poller_task = asyncio.create_task(
            session.message_poller(topics=topics, trigger_devices=trigger_sns,
                                   msg_callback=None, timeout=self.TRIGGER_TIMEOUT))
        self._mqtt_started = True
        logger.info("MQTT poller started: %d topic(s), trigger=%s", len(topics), trigger_sns)
        await asyncio.sleep(8)  # allow SUBACK + first realtime messages to arrive

    async def fetch(self):
        await self._ensure()
        ts = int(time.time())
        rows = []
        devices = self._api.devices or self._static or {}
        for sn, base in devices.items():
            merged = dict(base) if isinstance(base, dict) else {}
            mdev = self._mqtt_devices.get(sn)
            if mdev is not None:
                # The background poller keeps the realtime stream alive; here we
                # just read the latest cached values.
                try:
                    status = mdev.get_status() or {}
                    if isinstance(status, dict):
                        logger.info("get_status(%s): %d realtime key(s)%s", sn, len(status),
                                    "" if status else " -- no MQTT message received yet")
                        merged.update(status)
                except Exception as e:  # noqa: BLE001
                    logger.warning("get_status failed for %s: %r", sn, e)
            rows.append(_build_row(ts, sn, merged))
        return rows

    def reset(self):
        """Force full rediscovery + re-auth on next fetch (after an error)."""
        if self._poller_task and not self._poller_task.done():
            self._poller_task.cancel()  # its CancelledError handler runs cleanup()
        self._poller_task = None
        self._mqtt_session = None
        self._api = None
        self._discovered = False
        self._mqtt_started = False
        self._mqtt_devices = {}

    async def close(self):
        if self._poller_task and not self._poller_task.done():
            self._poller_task.cancel()
            try:
                await self._poller_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        stop = getattr(self._api, "stopMqttSession", None)
        if callable(stop):
            try:
                res = stop()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001
                pass
        if self._session and not self._session.closed:
            await self._session.close()
