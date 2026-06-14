"""One-time backfill of input_w / output_w / ports from stored raw_json.

Older rows were written with the wrong realtime power keys (e.g. ``dc_input_power``
instead of the C300 DC's ``dc_input_power_total``), so their ``input_w`` /
``output_w`` / ``ports`` columns are NULL and the power & daily-energy charts are
blank for that history. The full device payload was always kept in ``raw_json``,
so we can re-derive the columns with the corrected mapping -- no data was lost.

Run once after fixing the key mapping:

    docker compose exec ankerviewer python -m app.backfill          # all rows
    docker compose exec ankerviewer python -m app.backfill --null   # only NULL rows

Idempotent: re-running just recomputes the same values.
"""
import json
import sys

from . import db
from .anker_client import _extract_ports, _num, _pick, IN_KEYS, OUT_KEYS


def backfill(only_null=False):
    where = "raw_json IS NOT NULL"
    if only_null:
        where += " AND input_w IS NULL AND output_w IS NULL"
    updated = scanned = 0
    with db._conn() as c:
        rows = c.execute(
            f"SELECT ts, device_sn, raw_json FROM battery_log WHERE {where}"
        ).fetchall()
        for r in rows:
            scanned += 1
            try:
                dev = json.loads(r["raw_json"])
            except (ValueError, TypeError):
                continue
            if not isinstance(dev, dict):
                continue
            input_w = _num(_pick(dev, IN_KEYS))
            output_w = _num(_pick(dev, OUT_KEYS))
            ports = _extract_ports(dev)
            ports_json = json.dumps(ports, ensure_ascii=False) if ports else None
            c.execute(
                "UPDATE battery_log SET input_w = ?, output_w = ?, ports = ? "
                "WHERE ts = ? AND device_sn = ?",
                (input_w, output_w, ports_json, r["ts"], r["device_sn"]),
            )
            updated += 1
    return scanned, updated


if __name__ == "__main__":
    only_null = "--null" in sys.argv
    scanned, updated = backfill(only_null=only_null)
    print(f"backfill complete: scanned {scanned} row(s), updated {updated} "
          f"({'NULL rows only' if only_null else 'all rows with raw_json'})")
