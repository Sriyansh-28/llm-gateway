"""How much delay does the gateway add?

Runs a fake provider that always waits 200 ms, calls it directly and then through the gateway, and
reports the difference. The provider is a separate process on a real socket, so the gateway's own
HTTP client is part of what is measured.

    BENCH_PROVIDER_KEY=x GATEWAY_CONFIG=bench/gateway.yaml uvicorn gateway.main:create_app --factory
    GATEWAY_ADMIN_KEY=... python scripts/bench.py run http://127.0.0.1:8000 \\
        --hardware "what this runs on" --out bench/results/name.json
    python scripts/bench.py readme        # write the results into README.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

from gateway.config import FakeReply
from gateway.providers.fake import FakeTransport

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "bench" / "results"
PORT = 9100
DELAY_S = 0.2
CALLERS = (1, 10, 50)
SECONDS = 5.0
START, END = "<!-- bench:start -->", "<!-- bench:end -->"


def serve_provider() -> None:
    fake = FakeTransport({"bench": FakeReply(text="word " * 20, first_token_s=DELAY_S)})

    async def chat(request: Request) -> StreamingResponse:
        asked = httpx.Request(
            "POST",
            "http://fake",
            content=await request.body(),
            extensions={"timeout": {"connect": 1}},
        )
        fake.requests.clear()
        reply = await fake.handle_async_request(asked)
        return StreamingResponse(reply.aiter_raw())

    app = Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"])])
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="error")


async def one_call(client: httpx.AsyncClient, url: str, stream: bool) -> float:
    """Milliseconds to the whole reply, or to the first token of a stream."""
    body = {
        "model": "bench",
        "messages": [{"role": "user", "content": "How long does this take?"}],
        "stream": stream,
    }
    started = time.perf_counter()
    async with client.stream("POST", f"{url}/chat/completions", json=body) as response:
        response.raise_for_status()
        taken = 0.0
        async for line in response.aiter_lines():
            if stream and not taken and '"content": "word' in line:
                taken = time.perf_counter() - started
        return (taken or time.perf_counter() - started) * 1000


async def load(url: str, key: str, callers: int, stream: bool) -> list[float]:
    times: list[float] = []
    limits = httpx.Limits(max_connections=callers, max_keepalive_connections=callers)
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(headers=headers, timeout=60, limits=limits) as client:
        # Open every connection first: the test is about calls, not about connecting.
        await asyncio.gather(*(one_call(client, url, stream) for _ in range(callers)))
        until = time.perf_counter() + SECONDS

        async def caller() -> None:
            while time.perf_counter() < until:
                times.append(await one_call(client, url, stream))

        await asyncio.gather(*(caller() for _ in range(callers)))
    return sorted(times)


def percentile(times: list[float], share: float) -> float:
    return times[min(len(times) - 1, int(len(times) * share))]


async def run(gateway: str, hardware: str) -> dict[str, Any]:
    admin = {"Authorization": f"Bearer {os.environ['GATEWAY_ADMIN_KEY']}"}
    made = httpx.post(f"{gateway}/admin/keys", json={"name": "bench"}, headers=admin)
    made.raise_for_status()
    key = made.json()["key"]
    rows = []
    for stream in (False, True):
        for callers in CALLERS:
            direct = await load(f"http://127.0.0.1:{PORT}/v1", key, callers, stream)
            through = await load(f"{gateway}/v1", key, callers, stream)
            row: dict[str, Any] = {
                "measured": "first token" if stream else "whole reply",
                "callers": callers,
                "calls": len(through),
                "calls_per_second": round(len(through) / SECONDS, 1),
            }
            for name, share in (("p50", 0.5), ("p95", 0.95)):
                row[f"direct_{name}_ms"] = round(percentile(direct, share), 1)
                row[f"gateway_{name}_ms"] = round(percentile(through, share), 1)
            rows.append(row)
            print(row, flush=True)
    httpx.delete(f"{gateway}/admin/keys/{made.json()['id']}", headers=admin).raise_for_status()
    return {
        "date": datetime.now(UTC).date().isoformat(),
        "hardware": hardware,
        "provider_delay_ms": DELAY_S * 1000,
        "seconds_per_row": SECONDS,
        "rows": rows,
    }


def table(result: dict[str, Any]) -> str:
    lines = [
        f"Measured on {result['date']}, on {result['hardware']}.",
        "",
        "| Measured | Callers at once | Calls a second | Added, median | Added, 95th percentile |",
        "|---|---|---|---|---|",
    ]
    for r in result["rows"]:
        p50 = r["gateway_p50_ms"] - r["direct_p50_ms"]
        p95 = r["gateway_p95_ms"] - r["direct_p95_ms"]
        lines.append(
            f"| {r['measured']} | {r['callers']} | {r['calls_per_second']} "
            f"| {p50:.1f} ms | {p95:.1f} ms |"
        )
    return "\n".join(lines)


def with_results(readme: str) -> str:
    """The README with its results section rewritten from the result files."""
    before, rest = readme.split(START)
    after = rest.split(END)[1]
    files = sorted(RESULTS.glob("*.json"))
    tables = "\n\n".join(table(json.loads(f.read_text(encoding="utf-8"))) for f in files)
    return f"{before}{START}\n{tables}\n{END}{after}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("provider")
    commands.add_parser("readme")
    test = commands.add_parser("run")
    test.add_argument("gateway")
    test.add_argument("--hardware", required=True)
    test.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "provider":
        serve_provider()
    elif args.command == "readme":
        path = ROOT / "README.md"
        path.write_text(
            with_results(path.read_text(encoding="utf-8")), encoding="utf-8", newline="\n"
        )
    else:
        provider = subprocess.Popen([sys.executable, __file__, "provider"])
        try:
            wait_for(f"http://127.0.0.1:{PORT}/")
            wait_for(f"{args.gateway}/healthz")
            result = asyncio.run(run(args.gateway, args.hardware))
        finally:
            provider.kill()
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")


def wait_for(url: str) -> None:
    for _ in range(300):
        try:
            httpx.get(url)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise SystemExit(f"nothing answers at {url}")


if __name__ == "__main__":
    main()
