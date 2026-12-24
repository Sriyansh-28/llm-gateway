"""Check a running gateway from the outside, using only the fake provider.

GATEWAY_ADMIN_KEY=... uv run python scripts/smoke.py http://127.0.0.1:8000

Creates a key for the test and revokes it at the end.
"""

from __future__ import annotations

import os
import sys
import time

import httpx
from openai import AuthenticationError, OpenAI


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


def main(base_url: str, admin_key: str) -> None:
    admin = {"Authorization": f"Bearer {admin_key}"}
    with httpx.Client(base_url=base_url, timeout=30) as client:
        wait_until_awake(client)
        check("health", True)
        check("database reachable", client.get("/readyz").status_code == 200)
        check("errors use OpenAI's format", "error" in client.get("/no-such-path").json())
        made = client.post("/admin/keys", json={"name": "smoke test"}, headers=admin)
        check("an admin can create a key", made.status_code == 201)
        key, key_id = made.json()["key"], made.json()["id"]
        try:
            check_calls(f"{base_url}/v1", key)
        finally:
            gone = client.delete(f"/admin/keys/{key_id}", headers=admin)
            check("the key is revoked", gone.status_code == 204)
        try:
            OpenAI(base_url=f"{base_url}/v1", api_key=key).models.list()
            check("a revoked key is refused", False)
        except AuthenticationError:
            check("a revoked key is refused", True)


def check_calls(base_url: str, key: str) -> None:
    sdk = OpenAI(base_url=base_url, api_key=key)
    reply = sdk.chat.completions.create(model="demo", messages=[{"role": "user", "content": "hi"}])
    whole = reply.choices[0].message.content
    check("the OpenAI SDK gets a reply", bool(whole))
    chunks = sdk.chat.completions.create(
        model="demo", messages=[{"role": "user", "content": "hi"}], stream=True
    )
    text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks)
    check("the OpenAI SDK gets the same reply as a stream", text == whole)


if __name__ == "__main__":
    if len(sys.argv) != 2 or not os.environ.get("GATEWAY_ADMIN_KEY"):
        raise SystemExit(__doc__)
    main(sys.argv[1].rstrip("/"), os.environ["GATEWAY_ADMIN_KEY"])
