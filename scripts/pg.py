"""A local Postgres without Docker, from the binaries in the pixeltable-pgserver package.

uv run python scripts/pg.py start    # 127.0.0.1:55432, data in .pg/
uv run python scripts/pg.py stop
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

PORT = 55432
DATA = Path(__file__).resolve().parent.parent / ".pg"
DATABASES = ("gateway_dev", "gateway_test")


def _run(tool: str, *args: str, check: bool = True) -> int:
    spec = importlib.util.find_spec("pixeltable_pgserver")
    if spec is None or spec.origin is None:
        raise SystemExit("No bundled Postgres on this system. Set TEST_DATABASE_URL instead.")
    exe = next((Path(spec.origin).parent / "pginstall18" / "bin").glob(f"{tool}*"))
    # DEVNULL matters: the server inherits these handles, and a pipe would never close.
    null = subprocess.DEVNULL
    return subprocess.run(
        [str(exe), *args], check=check, stdin=null, stdout=null, stderr=null
    ).returncode


def running() -> bool:
    return DATA.exists() and _run("pg_ctl", "-D", str(DATA), "status", check=False) == 0


def start() -> bool:
    """Start it if needed. True if this call started it, so the caller knows to stop it."""
    if running():
        return False
    first_time = not (DATA / "PG_VERSION").exists()
    if first_time:
        # trust is acceptable only because the server listens on 127.0.0.1 and holds test data.
        _run("initdb", "-D", str(DATA), "-U", "postgres", "-A", "trust", "-E", "UTF8", "--locale=C")
    options = f"-p {PORT} -c listen_addresses=127.0.0.1 -c shared_buffers=32MB"
    _run("pg_ctl", "-D", str(DATA), "-l", str(DATA / "server.log"), "-o", options, "-w", "start")
    if first_time:
        for name in DATABASES:
            _run("createdb", "-h", "127.0.0.1", "-p", str(PORT), "-U", "postgres", name)
    return True


def stop() -> None:
    _run("pg_ctl", "-D", str(DATA), "-m", "fast", "-w", "stop", check=False)


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "start":
        print("started" if start() else "already running")
    elif command == "stop":
        stop()
        print("stopped")
    else:
        raise SystemExit(__doc__)
