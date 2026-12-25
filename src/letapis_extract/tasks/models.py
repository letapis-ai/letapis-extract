"""Task models: contract fields and state transitions.

The task directory in the spool is the single carrier of a task's truth:
spec.json and status.json inside it. No second index beside it.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, model_validator

SCHEMA_VERSION = 1


class TaskState(str, Enum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {TaskState.DONE, TaskState.FAILED, TaskState.REJECTED, TaskState.CANCELLED}
)

# Dedup answers 409 «already exists» while a task on the same key is queued,
# running, or done; failed/rejected/cancelled do not block a new task on the same key.
DEDUP_STATES = frozenset({TaskState.ACCEPTED, TaskState.RUNNING, TaskState.DONE})


# Refusals no wait will change: the same bytes read by the same reader give the same outcome.
# Any other reason — a missing runtime, a deadline, a crash, a reason nobody named yet —
# may pass on a repeat.
FINAL_REASONS = frozenset(
    {"too_big", "ext", "schema_unsupported", "corrupt_input", "no_text"}
)


def is_final(state: TaskState, reason: str) -> bool | None:
    """Whether a refusal is final; None where the state is not a refusal."""
    if state == TaskState.REJECTED:
        return reason in FINAL_REASONS
    if state == TaskState.FAILED:
        return False
    return None


def is_supported_schema(schema: int) -> bool:
    """Unrecognized schema version → rejected(schema_unsupported), not an HTTP code."""
    return schema == SCHEMA_VERSION


class TaskSpec(BaseModel):
    # Wire field is `schema`; the Python name avoids shadowing BaseModel.schema.
    schema_version: int = Field(validation_alias="schema", serialization_alias="schema")
    task_id: str
    source_ref: str  # path inside the engine's watched area; the file itself travels as a stream
    ext: str
    size_bytes: int
    sha256: str
    reader: str = "auto"  # auto or a module name (sent only when the folder has parser:)
    target_path: str  # where the engine will put the result; needed for meta.yaml.source


class TaskStatus(BaseModel):
    state: TaskState
    reason: str  # required in failed/rejected/cancelled, empty in done; unchecked in accepted/running
    reader: str | None = None
    reader_version: int | None = None
    duration_s: float | None = None

    @model_validator(mode="after")
    def check_reason(self) -> "TaskStatus":
        # reason is required in the failure states (failed/rejected/cancelled) and
        # empty in done; accepted/running carry no explanation.
        if self.state == TaskState.DONE:
            if self.reason:
                raise ValueError("reason must be empty in done")
        elif self.state in (TaskState.FAILED, TaskState.REJECTED, TaskState.CANCELLED):
            if not self.reason:
                raise ValueError("reason is required in failed/rejected/cancelled")
        return self


class Event(BaseModel):
    """One line of the event log: mark, task, transition."""

    event_id: int
    task_id: str
    state: TaskState
    reason: str = ""
    ts: str
    # Only on a `done` about a result that was added to after it had been handed over.
    revision: int | None = None
    target_path: str | None = None