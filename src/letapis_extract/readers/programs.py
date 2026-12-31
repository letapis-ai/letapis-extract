"""The programs of the machine some readers call: where they are looked for."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

#: A service started by a desktop program gets a PATH without the folders of Homebrew.
_HOMEBREW = ("/opt/homebrew/bin", "/usr/local/bin")


def find_program(name: str, path: str | None = None) -> str | None:
    """The full name of a program; `path` is where to look, the PATH of the service and Homebrew by default."""
    if path is None:
        extra = _HOMEBREW if sys.platform == "darwin" else ()
        path = os.pathsep.join([os.environ.get("PATH", os.defpath), *extra])
    return shutil.which(name, path=path)


def need_program(name: str, path: str | None = None) -> None:
    """Fail a reader's warm-up when the machine lacks its program, so that /health says why."""
    if find_program(name, path) is None:
        raise RuntimeError(f"no program {name} on this machine")


def run_program(command: list[str], out: Path, timeout: float) -> tuple[int, Path]:
    """Run with stdout in `out` and stderr beside it: how much a program says is its input's to decide."""
    err = out.with_name(out.name + ".err")
    with out.open("wb") as said, err.open("wb") as complained:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=said, stderr=complained, timeout=timeout)
    return done.returncode, err


def tail(path: Path, size: int = 65536) -> str:
    """The end of what a program said."""
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - size))
        return handle.read().decode("utf-8", "replace")
