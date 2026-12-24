"""Check a running gateway from the outside.

uv run python scripts/smoke.py http://127.0.0.1:8000
"""

from __future__ import annotations

import sys
import time

import httpx


def wait_until_awake(client: httpx.Client, seconds: float = 120) -> None:
    """Render's free plan takes about a minute to wake a sleeping service."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit("FAIL: the gateway did not answer /healthz in time")
        time.sleep(1)


def check(name: str, ok: bool) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}")
    if not ok:
        raise SystemExit(1)


def main(base_url: str) -> None:
    with httpx.Client(base_url=base_url, timeout=30) as client:
        wait_until_awake(client)
        check("health", True)
        check("database reachable", client.get("/readyz").status_code == 200)
        missing = client.get("/no-such-path")
        check("errors use OpenAI's format", "error" in missing.json())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
