"""Health shows the worker's memory: the current and the peak, as the worker beat them."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from letapis_extract.api.health import health_payload
from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout


def test_health_shows_the_current_and_peak_memory_of_the_worker(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    beat = {
        "pid": 8,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rss_mb": 1800.5,
        "rss_peak_mb": 4400.0,
    }
    spool.heartbeat_file.write_text(json.dumps(beat), encoding="utf-8")

    [worker] = health_payload(Settings(), spool)["workers"]

    assert (worker.get("rss_mb"), worker.get("rss_peak_mb")) == (1800.5, 4400.0)


def test_the_container_memory_is_read_from_the_cgroup_files(tmp_path: Path) -> None:
    from letapis_extract.api.health import container_memory

    (tmp_path / "memory.current").write_text("1073741824\n")
    (tmp_path / "memory.peak").write_text("3221225472\n")

    assert container_memory(tmp_path) == {"memory_current_mb": 1024.0, "memory_peak_mb": 3072.0}


def test_a_cgroup_file_that_is_not_there_gives_no_key_rather_than_zero(tmp_path: Path) -> None:
    from letapis_extract.api.health import container_memory

    # A kernel before 5.19 has no memory.peak; a Mac has neither file.
    (tmp_path / "memory.current").write_text("1073741824\n")

    assert container_memory(tmp_path) == {"memory_current_mb": 1024.0}
    assert container_memory(tmp_path / "no_cgroup_here") == {}
