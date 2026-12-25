"""Spool: paths, atomic publication, event log."""

from __future__ import annotations

from pathlib import Path

import pytest

from letapis_extract.spool import SpoolLayout, atomic_publish, dedup_lookup


def make_spool(tmp_path: Path) -> SpoolLayout:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    return spool


def test_layout_has_all_directories(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    for directory in (
        spool.inbox,
        spool.processing,
        spool.outbox,
        spool.cancelled,
        spool.rejected,
    ):
        assert directory.is_dir(), directory
    assert spool.heartbeat_file.parent.name == "worker"


def test_atomic_publish_makes_result_visible_at_once(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    staging = spool.outbox / ".tmp-task1"
    staging.mkdir()
    (staging / "index.md").write_text("# hi", encoding="utf-8")
    final = spool.outbox / "task1"
    atomic_publish(staging, final)
    assert (final / "index.md").read_text(encoding="utf-8") == "# hi"
    assert not staging.exists()


def test_atomic_publish_failure_leaves_no_partial_result(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    final = spool.outbox / "task2"
    with pytest.raises(FileNotFoundError):
        atomic_publish(spool.outbox / ".tmp-gone", final)
    assert not final.exists()


def test_event_log_appends_with_growing_ids(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    first = spool.append_event({"task_id": "t1", "state": "done", "reason": ""})
    second = spool.append_event({"task_id": "t2", "state": "failed", "reason": "crash"})
    assert second.event_id > first.event_id


def test_read_events_respects_mark(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    first = spool.append_event({"task_id": "t1", "state": "accepted", "reason": ""})
    spool.append_event({"task_id": "t2", "state": "done", "reason": ""})
    spool.append_event({"task_id": "t3", "state": "failed", "reason": "timeout"})
    after = spool.read_events(after_id=first.event_id)
    assert [event.task_id for event in after] == ["t2", "t3"]


def test_read_events_skips_a_torn_line(tmp_path: Path) -> None:
    # One torn line between valid events: the reader skips it and delivers the rest.
    spool = make_spool(tmp_path)
    spool.append_event({"task_id": "t1", "state": "failed", "reason": "crash"})
    with open(spool.events_file, "a", encoding="utf-8") as handle:
        handle.write("{not json at all\n")
    spool.append_event({"task_id": "t2", "state": "done", "reason": ""})
    events = spool.read_events(after_id=0, terminal_only=True)
    assert [event.task_id for event in events] == ["t1", "t2"]


def test_an_event_written_after_a_line_cut_short_is_lost(tmp_path: Path) -> None:
    # A full disk cuts the last line short, with no newline after it.
    spool = make_spool(tmp_path)
    first = spool.append_event({"task_id": "t1", "state": "done", "reason": ""})
    with open(spool.events_file, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 2, "task_')
    second = spool.append_event({"task_id": "t2", "state": "done", "reason": ""})
    assert second.event_id > first.event_id
    assert [event.task_id for event in spool.read_events(after_id=0)] == ["t1", "t2"]


def test_a_log_begun_anew_silences_the_channel(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    for name in ("t1", "t2"):
        spool.append_event({"task_id": name, "state": "done", "reason": ""})
    offset = spool.log_size()
    spool.events_file.unlink()
    spool.append_event({"task_id": "t3", "state": "done", "reason": ""})
    events, _ = spool.events_since(offset)
    assert [event.task_id for event in events] == ["t3"]


def put_task(spool: SpoolLayout, folder: str, task_id: str, source_ref: str,
             sha256: str, state: str) -> None:
    import json

    directory = getattr(spool, folder) / task_id
    directory.mkdir(parents=True)
    (directory / "spec.json").write_text(
        json.dumps({"task_id": task_id, "source_ref": source_ref, "sha256": sha256}),
        encoding="utf-8",
    )
    (directory / "status.json").write_text(
        json.dumps({"state": state, "reason": ""}), encoding="utf-8"
    )


def test_dedup_finds_inflight_and_done_tasks(tmp_path: Path) -> None:
    # 409 «already exists»: the task is queued, running, or done.
    spool = make_spool(tmp_path)
    put_task(spool, "inbox", "t1", "docs/a.xlsx", "aa" * 32, "accepted")
    put_task(spool, "outbox", "t2", "docs/b.xlsx", "bb" * 32, "done")
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32) == "t1"
    assert dedup_lookup(spool, "docs/b.xlsx", "bb" * 32) == "t2"


def test_a_task_whose_folder_is_gone_is_still_named(tmp_path: Path) -> None:
    import shutil

    spool = make_spool(tmp_path)
    put_task(spool, "outbox", "t1", "docs/a.xlsx", "aa" * 32, "done")
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32) == "t1"
    shutil.rmtree(spool.outbox / "t1")
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32) is None


def test_dedup_ignores_terminal_failures_and_others(tmp_path: Path) -> None:
    # failed/rejected/cancelled do not block a new task on the same key.
    spool = make_spool(tmp_path)
    put_task(spool, "rejected", "t3", "docs/c.xlsx", "cc" * 32, "rejected")
    put_task(spool, "cancelled", "t4", "docs/d.xlsx", "dd" * 32, "cancelled")
    assert dedup_lookup(spool, "docs/c.xlsx", "cc" * 32) is None
    assert dedup_lookup(spool, "docs/d.xlsx", "dd" * 32) is None
    assert dedup_lookup(spool, "docs/other.xlsx", "ee" * 32) is None


def test_read_events_terminal_only(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    spool.append_event({"task_id": "t1", "state": "accepted", "reason": ""})
    spool.append_event({"task_id": "t2", "state": "running", "reason": ""})
    spool.append_event({"task_id": "t3", "state": "done", "reason": ""})
    terminal = spool.read_events(after_id=0, terminal_only=True)
    assert [(event.task_id, event.state) for event in terminal] == [("t3", "done")]

def put_done_task(spool: SpoolLayout, task_id: str, source_ref: str, sha256: str,
                  reader: str | None, reader_version: int | None) -> None:
    import json

    put_task(spool, "outbox", task_id, source_ref, sha256, "done")
    (spool.outbox / task_id / "status.json").write_text(
        json.dumps({"state": "done", "reason": "", "reader": reader,
                    "reader_version": reader_version}),
        encoding="utf-8",
    )


def test_done_task_read_by_the_current_reader_version_is_a_duplicate(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    put_done_task(spool, "t1", "docs/a.xlsx", "aa" * 32, "office", 2)
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32, {"office": 2}) == "t1"


def test_done_task_read_by_an_older_reader_version_is_not_a_duplicate(tmp_path: Path) -> None:
    # The reader changed: the same bytes must be read again, not answered with the old result.
    spool = make_spool(tmp_path)
    put_done_task(spool, "t1", "docs/a.xlsx", "aa" * 32, "office", 1)
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32, {"office": 2}) is None


def test_done_task_of_a_reader_the_service_no_longer_has_is_not_a_duplicate(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    put_done_task(spool, "t1", "docs/a.xlsx", "aa" * 32, "gone", 1)
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32, {"office": 2}) is None


def test_inflight_task_is_a_duplicate_whatever_the_reader_version(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    put_task(spool, "inbox", "t1", "docs/a.xlsx", "aa" * 32, "accepted")
    assert dedup_lookup(spool, "docs/a.xlsx", "aa" * 32, {"office": 2}) == "t1"
