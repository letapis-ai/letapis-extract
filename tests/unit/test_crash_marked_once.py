"""A crashed task is marked once, and the mark never hides the event.

Every worker start walked all of processing/ and rewrote status.json and
appended a failed(crash) event for each readable task, so the journal grew
with every restart by as many entries as there were dead tasks. The event now
precedes the mark, so a start leaves an already-marked crash alone without
consulting the journal (marking still appends through it, and the append
tolerates a torn line); a crash between the two writes leaves an unmarked
task whose next start re-marks it — one harmless duplicate.
"""

from __future__ import annotations

import json
from pathlib import Path

from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor
from letapis_extract.tasks.models import TaskSpec


def _processing_task(spool: SpoolLayout, task_id: str, *, mark: bool) -> Path:
    directory = spool.processing / task_id
    directory.mkdir(parents=True)
    spec = TaskSpec(
        schema=1, task_id=task_id, source_ref=f"docs/{task_id}.xlsx",
        ext=".xlsx", size_bytes=1, sha256="ee" * 32, reader="auto",
        target_path=f"docs/.letapis/{task_id}.xlsx",
    )
    (directory / "spec.json").write_text(
        spec.model_dump_json(by_alias=True), encoding="utf-8"
    )
    if mark:
        status = {
            "state": "failed", "reason": "crash", "reader": None,
            "reader_version": None, "duration_s": None,
        }
        (directory / "status.json").write_text(json.dumps(status), encoding="utf-8")
    return directory


def _event_lines(spool: SpoolLayout) -> list[dict]:
    if not spool.events_file.is_file():
        return []
    return [json.loads(line) for line in spool.events_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def _event_count(spool: SpoolLayout) -> int:
    return len(_event_lines(spool))


def _healthy_prior_life(spool: SpoolLayout, task_id: str) -> Path:
    """A task marked crashed whose event reached the journal — the state a
    start that survived both writes leaves behind."""
    directory = _processing_task(spool, task_id, mark=True)
    spool.append_event({"task_id": task_id, "state": "failed", "reason": "crash"})
    return directory


def test_a_second_startup_does_not_remark_a_crashed_task(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _healthy_prior_life(spool, "dead0001")
    before_status = (directory / "status.json").read_text(encoding="utf-8")
    before_events = _event_count(spool)

    executor = Executor(Settings(), spool)
    executor._recover_crashed()

    assert _event_count(spool) == before_events, (
        "a restart re-appended the failed(crash) event"
    )
    assert (directory / "status.json").read_text(encoding="utf-8") == before_status


def test_a_torn_write_heals_on_the_next_start_with_one_duplicate(tmp_path: Path) -> None:
    # The new order's own window: the event reached the journal, the process
    # died before the mark. The next start re-marks — one harmless duplicate —
    # and a start after that changes nothing.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _processing_task(spool, "torn0001", mark=False)
    spool.append_event({"task_id": "torn0001", "state": "failed", "reason": "crash"})

    executor = Executor(Settings(), spool)
    executor._recover_crashed()

    status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    assert (status["state"], status["reason"]) == ("failed", "crash")
    events = [(e["task_id"], e["state"], e["reason"]) for e in _event_lines(spool)]
    assert events == [("torn0001", "failed", "crash")] * 2, f"events after healing: {events}"

    before = (directory / "status.json").read_text(encoding="utf-8")
    count_after_healing = _event_count(spool)
    executor._recover_crashed()
    assert _event_count(spool) == count_after_healing, "the third start re-emitted"
    assert (directory / "status.json").read_text(encoding="utf-8") == before


def test_the_first_death_is_still_marked(tmp_path: Path) -> None:
    # Guard for the once-marking: a skip condition too wide would leave a
    # fresh crash unmarked — a silent death is forbidden.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _processing_task(spool, "fresh0001", mark=False)

    executor = Executor(Settings(), spool)
    executor._recover_crashed()

    status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    assert (status["state"], status["reason"]) == ("failed", "crash")
    assert _event_count(spool) == 1


def test_a_corrupted_journal_line_does_not_break_the_start(tmp_path: Path) -> None:
    # A torn line in the journal: recovery consults no journal, so a marked wreck passes untouched.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    _processing_task(spool, "dead0002", mark=True)
    spool.events_file.write_text('{not json at all\n', encoding="utf-8")

    executor = Executor(Settings(), spool)
    executor._recover_crashed()  # must not raise

    status = json.loads((spool.processing / "dead0002" / "status.json").read_text(encoding="utf-8"))
    assert (status["state"], status["reason"]) == ("failed", "crash")
    assert spool.events_file.read_text(encoding="utf-8") == '{not json at all\n'


def test_unmarked_wreckage_is_marked_despite_a_corrupted_journal_line(tmp_path: Path) -> None:
    # An unmarked wreck meets a torn journal line: the append must tolerate it or every start dies before the mark.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _processing_task(spool, "wreck0001", mark=False)
    spool.events_file.write_text('{not json at all\n', encoding="utf-8")

    executor = Executor(Settings(), spool)
    executor._recover_crashed()  # must not raise

    status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    assert (status["state"], status["reason"]) == ("failed", "crash")
    lines = spool.events_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["task_id"] == "wreck0001", lines


def test_a_task_handed_back_but_not_moved_is_marked_crashed(tmp_path: Path) -> None:
    # Where a folder with an open file cannot be moved (Windows), the stop leaves a note in it.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _processing_task(spool, "task0001", mark=False)
    (directory / "handed_back").touch()

    Executor(Settings(), spool)._recover_crashed()

    assert (spool.inbox / "task0001" / "spec.json").is_file()
    assert not (spool.inbox / "task0001" / "handed_back").exists()
    assert _event_count(spool) == 0


def test_a_file_the_disk_had_no_room_for_becomes_a_fall_of_the_worker(tmp_path: Path) -> None:
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    directory = _processing_task(spool, "full0001", mark=False)
    written = json.dumps({"state": "failed", "reason": "disk_full"})
    (directory / "status.json").write_text(written, encoding="utf-8")

    Executor(Settings(), spool)._recover_crashed()

    assert ((directory / "status.json").read_text(encoding="utf-8"), _event_count(spool)) == (written, 0)
