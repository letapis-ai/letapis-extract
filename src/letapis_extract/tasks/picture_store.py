"""Descriptions of pictures, one file per question asked of the strong model.

The key is the picture itself, not its document: a new edition of a file, a new version of
its reader and a second copy of it do not send the same picture to the model again.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from letapis_extract.tasks.strong_model import PROMPT_VERSION


def key_of(png: bytes, labels: str, model: str) -> str:
    digest = hashlib.sha256()
    for part in (png, labels.encode(), model.encode(), str(PROMPT_VERSION).encode()):
        digest.update(hashlib.sha256(part).digest())
    return digest.hexdigest()


def is_due(record: dict | None, now: float) -> bool:
    """Whether the picture is to be asked about now."""
    if record is None:
        return True
    return record["outcome"] is None and record["not_before"] <= now


def after_failure(record: dict | None, reason: str, now: float, *, attempts: int, pause_s: float) -> dict:
    """The record of one more failed attempt; the last one gives the picture its outcome."""
    made = (record["attempts"] if record else 0) + 1
    outcome = None
    if made >= attempts:
        outcome = "no_text" if reason == "empty" else "error"
    return {"outcome": outcome, "text": "", "reason": reason, "attempts": made,
            "not_before": now + pause_s, "at": now}


class PictureStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._known: dict[str, dict] = {}  # the worker is the only writer

    def get(self, key: str) -> dict | None:
        if key in self._known:
            return self._known[key]
        try:
            record = json.loads((self.directory / f"{key}.json").read_text(encoding="utf-8"))
            if not isinstance(record["text"], str):
                return None
            record |= {
                "not_before": float(record["not_before"]), "attempts": int(record["attempts"]),
                "at": float(record.get("at", 0)), "outcome": record["outcome"],
            }
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None  # absent or torn: the picture is asked about again
        self._known[key] = record
        return record

    def forget(self, key: str) -> None:
        (self.directory / f"{key}.json").unlink(missing_ok=True)
        self._known.pop(key, None)

    def put(self, key: str, record: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / f".{key}.tmp"
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.directory / f"{key}.json")
        self._known[key] = record
