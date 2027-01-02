"""Readiness gate of the container: HTTP 200 is not readiness.

/health always answers 200 — its payload carries `state` and the reader list
— so a deploy treating the answer as proof accepts an old process, a wrong
config or a missing reader as success. This gate decides from the payload:
state must be `ok` AND every reader this image ships must be present AND, where
the `pdf` reader acts, the weight volume must carry models. Exit 0 only then; any other verdict prints
the reason and exits non-zero, so whoever runs it learns what is wrong.
The verdict logic is pure data in, verdict out, and the unit set loads THIS
file by path — the tested logic is the shipped logic.

The weight check is deliberately cheap — «the volume is not empty» — because
the defect it guards against is an UNFILLED volume: an empty cache surfaces
only at the first layered-PDF read, as needs_runtime_unavailable, while the
deploy stands READY. Whether every model the pipeline demands is present is
the preload step's job: it runs the real initialization and fails on any
missing piece, before the gate is ever asked.
"""

from __future__ import annotations

import glob
import json
import os
import sys
import urllib.request
from pathlib import Path

#: Every reader this image exists to serve; a deploy that ends without one of
#: them installed a container that cannot do its job — the heavy readers'
#: picture, scan and PDF tasks all refuse with needs_runtime_unavailable.
REQUIRED_READERS = ("binary_workbook", "djvu", "docling_office", "dwg", "epub", "legacy_office", "legacy_slides", "legacy_word", "mobi", "pictures", "pdf", "pdf_text")

DEFAULT_URL = "http://localhost:8100/health"


def verdict(payload: dict) -> tuple[bool, str]:
    """Pure decision: is this /health payload a ready service?"""
    state = payload.get("state")
    if state != "ok":
        return False, f"state={state!r}"
    readers = {
        # A spare reader is installed and ready: who acts, if anybody, is the operator's choice.
        r["name"] for r in [*payload.get("readers", []), *payload.get("spare_readers", [])]
        if isinstance(r, dict) and isinstance(r.get("name"), str)
    }
    missing = [name for name in REQUIRED_READERS if name not in readers]
    if missing:
        return False, f"missing readers: {missing}; present: {sorted(readers)}"
    return True, f"state=ok, readers={sorted(readers)}"


def weights_present(hf_home: str | None = None) -> bool:
    """Whether the weight volume carries at least one cached model.

    The hub layout is `$HF_HOME/hub/models--<org>--<repo>/…` (HF_HOME is
    pinned to /hf-cache in the image; the huggingface_hub default stands for
    host-side runs). An empty volume means the preload never ran or never
    succeeded — the deploy must not call that readiness.
    """
    home = hf_home or os.environ.get("HF_HOME") or str(
        Path.home() / ".cache" / "huggingface"
    )
    return bool(glob.glob(str(Path(home) / "hub" / "models--*")))


def needs_weights(payload: dict) -> bool:
    """Only the `pdf` reader loads weights, and a spare one reads nothing."""
    return any(isinstance(r, dict) and r.get("name") == "pdf" for r in payload.get("readers", []))


def main(argv: list[str]) -> int:
    url = argv[1] if len(argv) > 1 else DEFAULT_URL
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            payload = json.load(response)
    except Exception as exc:  # the gate must answer, not raise: a dead server
        print(f"NOT READY: cannot read {url}: {exc}")  # is a named refusal
        return 1
    ok, why = verdict(payload)
    if ok and needs_weights(payload) and not weights_present():
        home = os.environ.get("HF_HOME", "<HF_HOME default>")
        ok, why = False, (
            f"weight cache empty under {home}: the volume was never filled; "
            "the pdf reader would refuse needs_runtime_unavailable at first read"
        )
    print(("READY: " if ok else "NOT READY: ") + why)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))