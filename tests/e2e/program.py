"""The program as a person starts it: its own processes on a free port, a spool of its own."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Program:
    def __init__(self, folder: Path, command: str, **sections):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.spool = folder / "spool"
        config = self.config = folder / "extract.yaml"
        config.write_text(json.dumps(
            {"spool": {"path": str(self.spool)}, **sections, "server": {"port": self.port, **sections.get("server", {})}}
        ), encoding="utf-8")
        self.log = folder / f"{command}.log"
        with open(self.log, "w") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-P", "-m", "letapis_extract", "--config", str(config), command],
                stdout=log, stderr=log, stdin=subprocess.DEVNULL, cwd=folder,
            )

    def __enter__(self) -> "Program":
        return self

    def __exit__(self, *_) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def health(self, until, timeout: float = 90.0) -> dict:
        """/health once `until(payload)` holds."""
        payload = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                payload = httpx.get(f"{self.url}/health", timeout=5).json()
                if until(payload):
                    return payload
            except httpx.HTTPError:
                if self.process.poll() is not None:
                    break
            time.sleep(0.05)
        raise AssertionError(f"never came true; last /health: {payload}\n{self.log.read_text()[-3000:]}")

    def post(self, path: Path) -> httpx.Response:
        content = path.read_bytes()
        return httpx.post(f"{self.url}/v1/tasks", timeout=60, files={"file": (path.name, content)}, data={
            "schema": "1", "source_ref": str(path), "ext": path.suffix, "size_bytes": str(len(content)),
            "sha256": hashlib.sha256(content).hexdigest(), "target_path": str(path.parent / ".letapis" / path.name),
        })

    def outcome_now(self, task_id: str) -> dict:
        return httpx.get(f"{self.url}/v1/tasks/{task_id}", timeout=5).json()

    def outcome(self, task_id: str, timeout: float = 90.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.outcome_now(task_id)
            if task["state"] not in ("accepted", "running"):
                return task
            time.sleep(0.05)
        raise AssertionError(f"no outcome: {task}\n{self.log.read_text()[-3000:]}")

    def stop(self) -> float:
        """Seconds the program took to leave after SIGTERM."""
        asked = time.monotonic()
        self.process.terminate()
        self.process.wait(20)
        return time.monotonic() - asked
