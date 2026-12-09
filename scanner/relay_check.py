"""Health check for the Cloudflare relay: python -m scanner.relay_check

Calls the relay without a target. A working relay with the right key answers 400 "target not
allowed"; 403 means the key is wrong; a connection error or 5xx means the relay is down or blocked.
Exit code 0 = healthy, 1 = problem (the message says which). Does nothing when no relay is set."""
import os
import sys

import requests


def check(base, key, get=requests.get):
    try:
        r = get(base.rstrip("/") + "/", headers={"X-Proxy-Key": key}, timeout=20)
    except requests.RequestException as e:
        return False, f"relay unreachable: {type(e).__name__}: {str(e)[:120]}"
    if r.status_code == 400:
        return True, "relay healthy (400 target not allowed, as expected without a target)"
    if r.status_code == 403:
        return False, "relay answered 403: WORKDAY_PROXY_KEY does not match the Worker's PROXY_KEY"
    return False, f"relay answered unexpected status {r.status_code}"


def main():
    base = os.environ.get("WORKDAY_PROXY_URL", "").strip()
    if not base:
        print("no relay configured (WORKDAY_PROXY_URL empty)")
        return 0
    ok, msg = check(base, os.environ.get("WORKDAY_PROXY_KEY", ""))
    print(msg)
    if not ok:
        print(f"::warning title=Workday relay problem::{msg}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
