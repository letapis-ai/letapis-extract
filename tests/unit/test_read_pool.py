"""The read pool must survive the read it abandoned on timeout.

A heavy read runs in the pool; `_read_within_deadline` bounds it with wait_for, and on
overrun the future is cancelled. The future is a bare concurrent Future — it
has no running transition, so it is still PENDING while its function runs —
and the cancel succeeds even mid-read. The worker then finishes the abandoned
read and `set_result` raises InvalidStateError (the future is cancelled); the
fallback `set_exception` raises the same on a cancelled future, and without a
guard the exception escapes `_work` and kills the only worker thread: every
later read of the process queues into a dead pool and hangs until its own
deadline.

Without the guard the next task never runs, and a read cancelled while queued
is run although it was abandoned.
"""

from __future__ import annotations

import threading

from letapis_extract.tasks.executor import _DaemonReadPool


def test_worker_survives_a_read_cancelled_mid_flight() -> None:
    pool = _DaemonReadPool(workers=1)
    started = threading.Event()
    release = threading.Event()

    def blocking_read():
        started.set()
        release.wait(5)
        return "late result"

    first = pool.submit(blocking_read)
    assert started.wait(2), "the read never started"
    # The overrun path of _read_within_deadline: the future is cancelled while its
    # function is still running (a bare Future stays PENDING mid-read).
    assert first.cancel() is True, "a pending future must be cancellable"

    # The abandoned read finishes and its result is discarded — the worker
    # must live on for the reads that come after it.
    release.set()

    second = pool.submit(lambda: "next read")
    assert second.result(timeout=3) == "next read", (
        "the pool worker died on the abandoned read — the next task never ran"
    )


def test_queued_read_cancelled_before_start_is_never_run() -> None:
    pool = _DaemonReadPool(workers=1)
    gate = threading.Event()
    ran = threading.Event()

    def blocking_read():
        gate.wait(5)
        return "first"

    first = pool.submit(blocking_read)  # occupies the only worker
    second = pool.submit(lambda: ran.set() or "second")  # queued behind it
    assert second.cancel() is True
    gate.set()  # the worker finishes the first read

    third = pool.submit(lambda: "third")
    assert third.result(timeout=3) == "third", (
        "the pool worker died — the task after the abandoned one never ran"
    )
    assert not ran.is_set(), (
        "a read cancelled while queued was run although it was abandoned"
    )