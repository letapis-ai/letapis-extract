"""Task models: schema, states, reasons."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from letapis_extract.tasks.models import (
    DEDUP_STATES,
    SCHEMA_VERSION,
    TERMINAL_STATES,
    Event,
    TaskSpec,
    TaskState,
    TaskStatus,
    is_supported_schema,
)


def make_spec(**overrides: object) -> TaskSpec:
    fields: dict = {
        "schema": SCHEMA_VERSION,
        "task_id": "t1",
        "source_ref": "docs/report.xlsx",
        "ext": ".xlsx",
        "size_bytes": 10,
        "sha256": "ab" * 32,
        "reader": "auto",
        "target_path": "/docs/.letapis/report.xlsx",
    }
    fields.update(overrides)
    return TaskSpec(**fields)  # type: ignore[arg-type]


def test_task_spec_carries_contract_fields() -> None:
    spec = make_spec()
    assert spec.schema_version == 1  # wire field is `schema`
    assert SCHEMA_VERSION == 1
    assert spec.source_ref == "docs/report.xlsx"
    assert spec.reader == "auto"


def test_status_done_carries_empty_reason() -> None:
    status = TaskStatus(
        state=TaskState.DONE, reason="", reader="docling_office",
        reader_version=1, duration_s=0.1,
    )
    assert status.state == TaskState.DONE


def test_status_not_done_without_reason_is_rejected() -> None:
    # An empty reason is refused in the failure states; accepted/running
    # are not checked.
    with pytest.raises(ValidationError):
        TaskStatus(state=TaskState.FAILED, reason="", reader=None,
                   reader_version=None, duration_s=None)
    with pytest.raises(ValidationError):
        TaskStatus(state=TaskState.REJECTED, reason="", reader=None,
                   reader_version=None, duration_s=None)
    with pytest.raises(ValidationError):
        TaskStatus(state=TaskState.CANCELLED, reason="", reader=None,
                   reader_version=None, duration_s=None)


def test_accepted_and_running_carry_empty_reason() -> None:
    for state in (TaskState.ACCEPTED, TaskState.RUNNING):
        status = TaskStatus(state=state, reason="", reader=None,
                            reader_version=None, duration_s=None)
        assert status.reason == ""


def test_done_with_reason_is_rejected() -> None:
    # reason is empty in done.
    with pytest.raises(ValidationError):
        TaskStatus(state=TaskState.DONE, reason="oops", reader=None,
                   reader_version=None, duration_s=None)


def test_unknown_state_is_rejected() -> None:
    with pytest.raises(ValidationError):
        TaskStatus(state="exploded", reason="x", reader=None,
                   reader_version=None, duration_s=None)


def test_terminal_and_dedup_state_sets() -> None:
    assert {TaskState.DONE, TaskState.FAILED, TaskState.REJECTED,
            TaskState.CANCELLED} == set(TERMINAL_STATES)
    # 409 «already exists»: the task is queued, running, or done.
    assert DEDUP_STATES == {TaskState.ACCEPTED, TaskState.RUNNING, TaskState.DONE}


def test_unsupported_schema_is_named() -> None:
    # An unfamiliar schema → rejected(schema_unsupported), not a separate HTTP code.
    assert is_supported_schema(SCHEMA_VERSION)
    assert not is_supported_schema(SCHEMA_VERSION + 1)
    assert not is_supported_schema(SCHEMA_VERSION - 1)


def test_event_carries_mark_and_task() -> None:
    event = Event(event_id=7, task_id="t9", state=TaskState.DONE, reason="",
                  ts="2026-12-06T00:00:00Z")
    assert event.event_id == 7
    assert event.state == TaskState.DONE