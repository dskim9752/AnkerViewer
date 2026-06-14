"""Device-discovery diagnostic.

Login now succeeds but get_bind_devices() returns 0 devices. The known cause
(ha-anker-solix README) is server assignment: the library maps KR -> the global
(COM) server, but an account's devices may actually live on the EU server, in
which case login works yet no devices are listed. This probe logs in on BOTH
servers and prints how many sites/devices each one sees, so we know which
ANKER_COUNTRY to use.

    docker compose up -d --build
    docker compose exec ankerviewer python -m app.diag
"""
import asyncio
import logging
import os

from aiohttp import ClientSession

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("diag")
logging.getLogger("anker_solix_api").setLevel(logging.WARNING)  # keep output readable

EMAIL = os.environ.get("ANKER_EMAIL")
PW = os.environ.get("ANKER_PASSWORD")

from anker_solix_api.api import AnkerSolixApi  # noqa: E402


async def probe(label, country):
    print(f"\n--- {label}  (country={country}) ---")
    try:
        async with ClientSession() as s:
            api = AnkerSolixApi(EMAIL, PW, country, s, log)
            for meth in ("update_sites", "get_bind_devices", "update_device_details"):
                fn = getattr(api, meth, None)
                if fn is None:
                    print(f"  {meth}: (not available)")
                    continue
                try:
                    await fn()
                    print(f"  {meth}: ok")
                except Exception as e:  # noqa: BLE001
                    print(f"  {meth}: ERROR {type(e).__name__}: {e}")
            sites = getattr(api, "sites", {}) or {}
            devices = getattr(api, "devices", {}) or {}
            print(f"  => sites={len(sites)}  devices={len(devices)}")
            for sn, d in devices.items():
                if isinstance(d, dict):
                    pn = d.get("device_pn")
                    nm = d.get("name") or d.get("device_name") or d.get("alias")
                    print(f"     - device {sn}  pn={pn}  name={nm}")
                else:
                    print(f"     - device {sn}  {d}")
            for sid, st in sites.items():
                keys = list(st.keys())[:8] if isinstance(st, dict) else st
                print(f"     [site] {sid}  {keys}")
    except Exception as e:  # noqa: BLE001
        print(f"  login/probe failed: {type(e).__name__}: {e}")


async def main():
    if not EMAIL or not PW:
        print("ANKER_EMAIL / ANKER_PASSWORD not set in the container environment.")
        return
    print(f"\n=== Device discovery for {EMAIL} ===")
    await probe("COM (global) server", "KR")
    await probe("EU server", "DE")
    print("\n--> Whichever server lists your C300 (A1726) is the right one.\n"
          "    If only the EU line shows devices, set ANKER_COUNTRY to an EU\n"
          "    country (e.g. DE) in .env and restart. If NEITHER shows it, the\n"
          "    device isn't bound to this account -- check it's the account that\n"
          "    owns the C300 in the Anker app, and that the C300 is online.")


if __name__ == "__main__":
    asyncio.run(main())
