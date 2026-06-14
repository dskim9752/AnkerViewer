"""FastAPI app: serves the dashboard, the JSON API, and runs the collector.

A single process: APScheduler polls the Anker cloud on an interval and writes
to SQLite; FastAPI serves the data and the static dashboard.
"""
import json
import logging
import os
import time
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from . import db
from .anker_client import AnkerClient

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ankerviewer")
# The library logs HTTP requests/responses through the logger we pass it.
# Set LOG_LEVEL=DEBUG in .env to see the exact failing call / server response.
logging.getLogger("ankerviewer.client").setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

EMAIL = os.environ.get("ANKER_EMAIL")
PASSWORD = os.environ.get("ANKER_PASSWORD")
COUNTRY = os.environ.get("ANKER_COUNTRY", "DE")  # selects API server (DE=EU, KR=global)
TIMEZONE = os.environ.get("ANKER_TIMEZONE", "Asia/Seoul")
INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "30"))
# /api/raw returns the full device payload incl. account identifiers
# (owner_user_id, MAC, wifi name). Disabled by default; enable only for field
# discovery / debugging, never on a public deployment.
EXPOSE_RAW = os.environ.get("EXPOSE_RAW", "false").strip().lower() in ("1", "true", "yes", "on")

client = AnkerClient(EMAIL, PASSWORD, COUNTRY, TIMEZONE)
status = {"ok": None, "ts": None, "error": None, "count": 0}


async def poll():
    try:
        rows = await client.fetch()
        db.insert_readings(rows)
        status.update(ok=True, ts=int(time.time()), error=None, count=len(rows))
        log.info("polled %d device(s)", len(rows))
    except Exception as e:  # noqa: BLE001
        status.update(ok=False, ts=int(time.time()), error=str(e))
        client.reset()  # force re-auth next cycle
        log.exception("poll failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if not EMAIL or not PASSWORD:
        log.warning("ANKER_EMAIL / ANKER_PASSWORD not set -- collector disabled, dashboard only")
    else:
        await poll()  # one immediate poll so there's data right away
        sched = AsyncIOScheduler()
        sched.add_job(poll, "interval", seconds=INTERVAL, max_instances=1, coalesce=True)
        sched.start()
        app.state.sched = sched
        log.info("collector started: every %ds, country=%s", INTERVAL, COUNTRY)
    yield
    await client.close()


app = FastAPI(title="AnkerViewer", lifespan=lifespan)


@app.get("/api/status")
def api_status():
    return status


@app.get("/api/devices")
def api_devices():
    return db.list_devices()


@app.get("/api/series")
def api_series(hours: float = 24, device: str | None = None):
    since = int(time.time() - hours * 3600)
    return db.query_series(since, device)


@app.get("/api/stats")
def api_stats(hours: float = 24, device: str | None = None):
    since = int(time.time() - hours * 3600)
    return db.query_stats(since, device)


@app.get("/api/daily")
def api_daily(days: float = 14, device: str | None = None):
    """Per-day charge/discharge energy (Wh) for the daily bar chart.

    Integrates input_w/output_w power samples into Wh per local calendar day
    (timezone = ANKER_TIMEZONE).
    """
    since = int(time.time() - days * 86400)
    return db.query_daily_energy(since, device, TIMEZONE)


@app.get("/api/port-series")
def api_port_series(hours: float = 24, device: str | None = None):
    """Per-port power over time: [{ts, ports: [{name, power, dir}]}]."""
    since = int(time.time() - hours * 3600)
    out = []
    for r in db.query_port_series(since, device):
        try:
            ports = json.loads(r["ports"]) if r.get("ports") else []
        except (ValueError, TypeError):
            ports = []
        out.append({"ts": r["ts"], "ports": ports})
    return out


@app.get("/api/raw")
def api_raw():
    """Latest full device payload -- use this to discover real field names.

    Disabled by default because it exposes account identifiers. Set
    EXPOSE_RAW=true to enable temporarily for debugging.
    """
    if not EXPOSE_RAW:
        raise HTTPException(
            status_code=404,
            detail="raw endpoint disabled (exposes account identifiers). "
                   "Set EXPOSE_RAW=true in .env and restart to enable.",
        )
    return db.latest_raw()


@app.get("/api/device-status")
def api_device_status():
    """Per-device online state parsed from the latest payload.

    Realtime values (SOC, power, ports) only stream when the device is online
    (wifi_online=true); this lets the dashboard explain blank values.
    """
    out = []
    for r in db.latest_per_device():
        try:
            raw = json.loads(r["raw_json"]) if r.get("raw_json") else {}
        except (ValueError, TypeError):
            raw = {}
        out.append({
            "device_sn": r["device_sn"],
            "ts": r["ts"],
            "name": raw.get("alias") or raw.get("name"),
            "wifi_online": raw.get("wifi_online"),
            "charge": raw.get("charge"),
        })
    return out


# Static dashboard mounted last so /api/* routes take precedence.
_static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/", StaticFiles(directory=_static_dir, html=True), name="static")
