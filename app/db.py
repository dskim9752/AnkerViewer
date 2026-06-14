"""SQLite storage for battery readings.

One row per (timestamp, device). We always keep the full raw payload in
``raw_json`` so no data is lost even if the extracted column mapping is wrong
for a given firmware/model -- you can refine the mapping later from raw data.
Per-port breakdown is stored as JSON in ``ports``.
"""
import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = os.environ.get("DB_PATH", "/data/anker.db")


def _conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")  # allow read while writing
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS battery_log (
                ts            INTEGER NOT NULL,   -- unix epoch seconds
                site_id       TEXT,
                device_sn     TEXT NOT NULL,
                soc           REAL,               -- battery state of charge %
                input_w       REAL,               -- total input/charging power (W)
                output_w      REAL,               -- total output/discharge power (W)
                remaining_min INTEGER,            -- estimated remaining minutes
                temp          REAL,               -- temperature
                ports         TEXT,               -- per-port breakdown (JSON list)
                raw_json      TEXT,               -- full original device payload
                PRIMARY KEY (ts, device_sn)
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_battery_log_ts ON battery_log(ts)")
        # Migration: add columns introduced after the first release.
        existing = {r[1] for r in c.execute("PRAGMA table_info(battery_log)").fetchall()}
        if "ports" not in existing:
            c.execute("ALTER TABLE battery_log ADD COLUMN ports TEXT")


_COLUMNS = ("ts", "site_id", "device_sn", "soc", "input_w", "output_w",
            "remaining_min", "temp", "ports", "raw_json")


def insert_readings(rows):
    if not rows:
        return
    # Ensure every row has all keys (None default) so named binding never fails.
    norm = [{k: r.get(k) for k in _COLUMNS} for r in rows]
    with _conn() as c:
        c.executemany(
            """
            INSERT OR REPLACE INTO battery_log
                (ts, site_id, device_sn, soc, input_w, output_w, remaining_min, temp, ports, raw_json)
            VALUES
                (:ts, :site_id, :device_sn, :soc, :input_w, :output_w, :remaining_min, :temp, :ports, :raw_json)
            """,
            norm,
        )


def _where(since_ts, device_sn, extra=""):
    where = "ts >= ?"
    args = [since_ts]
    if device_sn:
        where += " AND device_sn = ?"
        args.append(device_sn)
    if extra:
        where += " " + extra
    return where, args


def _stride(c, where, args, max_points):
    """Compute a sampling stride so we return at most ~max_points rows."""
    n = c.execute(f"SELECT COUNT(*) FROM battery_log WHERE {where}", args).fetchone()[0]
    return max(1, math.ceil(n / max_points)) if n else 1


def query_series(since_ts, device_sn=None, max_points=1500):
    where, args = _where(since_ts, device_sn)
    with _conn() as c:
        stride = _stride(c, where, args, max_points)
        q = f"""
            SELECT ts, device_sn, soc, input_w, output_w, temp FROM (
                SELECT ts, device_sn, soc, input_w, output_w, temp,
                       (ROW_NUMBER() OVER (ORDER BY ts) - 1) AS rn
                FROM battery_log WHERE {where}
            ) WHERE rn % ? = 0
            ORDER BY ts
        """
        return [dict(r) for r in c.execute(q, args + [stride]).fetchall()]


def query_port_series(since_ts, device_sn=None, max_points=1500):
    """Sampled rows that carry a per-port breakdown."""
    where, args = _where(since_ts, device_sn, "AND ports IS NOT NULL")
    with _conn() as c:
        stride = _stride(c, where, args, max_points)
        q = f"""
            SELECT ts, device_sn, ports FROM (
                SELECT ts, device_sn, ports,
                       (ROW_NUMBER() OVER (ORDER BY ts) - 1) AS rn
                FROM battery_log WHERE {where}
            ) WHERE rn % ? = 0
            ORDER BY ts
        """
        return [dict(r) for r in c.execute(q, args + [stride]).fetchall()]


def query_stats(since_ts, device_sn=None):
    where, args = _where(since_ts, device_sn)
    q = (
        "SELECT COUNT(*) AS n, MIN(soc) AS min_soc, MAX(soc) AS max_soc, "
        "AVG(soc) AS avg_soc, MAX(output_w) AS max_out_w, MAX(input_w) AS max_in_w, "
        f"MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM battery_log WHERE {where}"
    )
    with _conn() as c:
        r = c.execute(q, args).fetchone()
        return dict(r) if r else {}


def query_daily_energy(since_ts, device_sn=None, tz_name="Asia/Seoul", max_gap=180):
    """Per-day charge/discharge energy (Wh), integrated from power samples.

    Energy is the time-integral of power. We approximate it with a left Riemann
    sum: each sample's power is held until the next sample, and gaps longer than
    ``max_gap`` seconds (e.g. the device went offline) are skipped so we don't
    integrate across a hole. Charge uses ``input_w`` (into the battery),
    discharge uses ``output_w`` (out of it). Each increment is attributed to the
    *local* calendar day of the earlier sample.

    Returns ``[{date: 'YYYY-MM-DD', charge_wh, discharge_wh}]`` sorted by date.
    """
    where, args = _where(since_ts, device_sn)
    with _conn() as c:
        rows = c.execute(
            f"SELECT ts, device_sn, input_w, output_w FROM battery_log "
            f"WHERE {where} ORDER BY device_sn, ts",
            args,
        ).fetchall()
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001  -- unknown tz name -> fall back to UTC
        tz = timezone.utc
    buckets = {}  # 'YYYY-MM-DD' -> [charge_wh, discharge_wh]
    prev = None
    for r in rows:
        if prev is not None and prev["device_sn"] == r["device_sn"]:
            dt = r["ts"] - prev["ts"]
            if 0 < dt <= max_gap:
                day = datetime.fromtimestamp(prev["ts"], tz).strftime("%Y-%m-%d")
                b = buckets.setdefault(day, [0.0, 0.0])
                b[0] += max(0.0, prev["input_w"] or 0.0) * dt / 3600.0
                b[1] += max(0.0, prev["output_w"] or 0.0) * dt / 3600.0
        prev = r
    return [
        {"date": d, "charge_wh": round(v[0], 1), "discharge_wh": round(v[1], 1)}
        for d, v in sorted(buckets.items())
    ]


def list_devices():
    with _conn() as c:
        return [row[0] for row in c.execute(
            "SELECT DISTINCT device_sn FROM battery_log ORDER BY device_sn"
        ).fetchall()]


def latest_raw():
    with _conn() as c:
        r = c.execute(
            "SELECT ts, device_sn, raw_json FROM battery_log ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        return dict(r) if r else {}


def latest_per_device():
    """Most recent row (with raw_json) for each device."""
    with _conn() as c:
        rows = c.execute(
            """
            SELECT b.device_sn, b.ts, b.raw_json
            FROM battery_log b
            JOIN (SELECT device_sn, MAX(ts) AS mt FROM battery_log GROUP BY device_sn) m
              ON b.device_sn = m.device_sn AND b.ts = m.mt
            """
        ).fetchall()
        return [dict(r) for r in rows]
