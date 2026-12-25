"""An exclusive lock on an open file: flock, or on Windows a locked byte far past the data."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

#: Windows forbids others to read a locked byte, so it is one no reader ever comes to.
_FAR_BYTE = 2**62
_TRY_AGAIN_S = 0.01


class Held(Exception):
    """The lock is somebody else's; `process` is the number they wrote into the file."""

    def __init__(self, path: Path, process: str):
        super().__init__(f"{path} is held by process {process or 'unknown'}")
        self.process = process


def _try_lock(handle: BinaryIO) -> bool:
    if sys.platform != "win32":
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    os.lseek(handle.fileno(), _FAR_BYTE, os.SEEK_SET)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except PermissionError:
        return False
    return True


@contextmanager
def locked(handle: BinaryIO) -> Iterator[None]:
    if sys.platform != "win32":
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.flush()
            fcntl.flock(handle, fcntl.LOCK_UN)
        return
    while not _try_lock(handle):  # the system's own waiting sleeps for a second at a time
        time.sleep(_TRY_AGAIN_S)
    try:
        yield
    finally:
        handle.flush()
        os.lseek(handle.fileno(), _FAR_BYTE, os.SEEK_SET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def hold(path: Path, wait_s: float) -> BinaryIO:
    """Hold the lock while the returned file is open, which is as long as this process lives."""
    until = time.monotonic() + wait_s
    handle = open(path, "a+b")
    waits = False
    while not _try_lock(handle):
        handle.seek(0)
        held = Held(path, handle.read(20).decode("ascii", "replace").strip())
        if time.monotonic() >= until:
            handle.close()
            raise held
        if not waits:
            log.warning("%s: it is waited for, up to %g s", held, wait_s)
        waits = True
        time.sleep(_TRY_AGAIN_S)
    handle.truncate(0)
    handle.write(str(os.getpid()).encode())
    handle.flush()
    return handle
