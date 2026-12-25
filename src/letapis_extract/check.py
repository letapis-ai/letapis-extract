"""`letapis-extract check`: is the service fit to read. /health answers 200 whatever its worker does."""

from __future__ import annotations

import httpx

from letapis_extract.readers.registry import NOT_INSTALLED


def not_loaded(unavailable: list[dict]) -> str:
    """The readers that are here and do not work, by what each says of itself."""
    return "; ".join(f"{reader['name']}: {' '.join(reader['reason'].split())}" for reader in unavailable)


def faults(unavailable: list[dict]) -> list[dict]:
    """Without the readers whose packages nobody installed: that is a choice."""
    return [reader for reader in unavailable if not reader["reason"].startswith(NOT_INSTALLED)]


def verdict(payload: dict) -> tuple[bool, str]:
    """Whether the /health payload is of a service that reads, and why not."""
    state = payload.get("state")
    if state not in ("ok", "busy"):
        worker = payload.get("worker_process") or {}
        ended = None if worker.get("running") else worker.get("last_exit")
        return False, (
            payload.get("disk_full")
            or (f"the worker is down: {ended}" if ended else f"the worker gives no beat, state {state!r}")
        )
    extensions = sorted({ext for reader in payload.get("readers", []) for ext in reader["extensions"]})
    unavailable = payload.get("unavailable_readers", [])
    broken = "; ".join(
        f"{' '.join(reader['extensions'])} ({not_loaded([reader])})" for reader in unavailable if reader["extensions"]
    )
    unknown = [reader for reader in unavailable if not reader["extensions"]]
    silent = not_loaded(faults(unknown) if extensions else unknown)
    said = [broken and f"cannot read {broken}", silent and f"not loaded: {silent}"]
    if not extensions:
        return False, "; ".join(filter(None, ["no reader is available", *said]))
    return True, "; ".join(filter(None, [f"{state}, reads {' '.join(extensions)}", *said]))


def address(host: str, port: int) -> str:
    """Where to ask a service that listens on `host`; one that listens on all is asked on this machine."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(host, host)
    return f"http://[{host}]:{port}/health" if ":" in host else f"http://{host}:{port}/health"


def check(url: str) -> tuple[bool, str]:
    try:
        return verdict(httpx.get(url, timeout=5, trust_env=False).json())
    except (httpx.HTTPError, ValueError) as exc:
        return False, f"no answer from {url}: {exc}"
