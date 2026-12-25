"""A finished result that is added to: the next edition of it, laid beside the first.

`result` is what the task produced and stays as it was. A revision is a whole folder
`result.N`, seen at one rename: an archive packed file by file from a folder changed under
it could carry the new number and an old description, and that description would be lost.
"""

from __future__ import annotations

import math
import os
import shutil
from pathlib import Path

import yaml

ANNOUNCED = "announced"
#: The outcome of a picture no model is asked about.
TOO_SMALL = "skipped:small"


def meta_text(meta: dict) -> str:
    """meta.yaml: a line for each key and for each chapter, however many there are."""
    return yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, default_flow_style=None, width=math.inf)


def _number(folder: Path) -> int:
    suffix = folder.name.removeprefix("result.")
    return int(suffix) if suffix.isdecimal() else 0


def latest_result(directory: Path) -> Path:
    """The newest edition of a finished task's result."""
    return max(directory.glob("result.*"), key=_number, default=directory / "result")


def lay_revision(directory: Path, number: int, changed: dict[str, str]) -> None:
    """Lay edition `number`: the changed files anew, every other one shared with the last."""
    staging = directory / f".result.{number}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        for item in latest_result(directory).iterdir():
            target = staging / item.name
            if item.name in changed:
                target.write_text(changed[item.name], encoding="utf-8")
                continue
            try:
                os.link(item, target)
            except OSError:  # a file system without links
                shutil.copyfile(item, target)
        staging.rename(directory / f"result.{number}")
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)  # a newer task of the file may leave no second try
        raise
    for older in directory.glob("result.*"):
        # The one before may still be read into an archive.
        if _number(older) < number - 1:
            shutil.rmtree(older, ignore_errors=True)


def announced(directory: Path) -> int:
    """The number of the last revision an event was written about."""
    try:
        return int((directory / ANNOUNCED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
