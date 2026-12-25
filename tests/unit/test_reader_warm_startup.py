"""Startup warm-up probes: the worker warms readers before the first task.

Two misbehaviors these catch on the code before the fix:

1. A reader that declares ``warm`` is never warmed — its first import lands in
   a pool thread, where two readers importing the same package at once can see
   a partially initialized module.
2. A warm that fails leaves the reader "available" — the failure then surfaces
   at the first task as a refusal against the file (``corrupt_input`` marks a
   good file permanently bad), instead of the reader being unavailable from
   the start, the path a failed build already takes.

The readers are declared through real entry points in the temp directory —
input, not substitution.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from letapis_extract.config import Settings
from letapis_extract.readers.base import Refusal
from letapis_extract.spool import SpoolLayout

GROUP = "letapis_extract.readers"

# A reader whose warm imports a marker package: after startup the marker is in
# sys.modules, so the first read has nothing left to import.
WARM_MARKER_MODULE = '''
import sys
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, ResultFolder


def warm():
    import warmmarker_probe


def manifest():
    return ReaderManifest(
        name="warm_probe",
        extensions=[".warmprobe"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=[],
        build=build,
        warm=warm,
    )


def build(**kwargs):
    return WarmProbeReader()


class WarmProbeReader:
    def read(self, path, workdir):
        return ResultFolder(markdown="warm probe")
'''

# A reader whose warm fails at startup: the reader must be unavailable from the
# start, with the reason, and its tasks refused needs_runtime_unavailable.
FAILING_WARM_MODULE = '''
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def warm():
    raise RuntimeError("runtime broken at startup")


def manifest():
    return ReaderManifest(
        name="fail_warm_probe",
        extensions=[".failwarm"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=[],
        build=build,
        warm=warm,
    )


def build(**kwargs):
    return FailWarmProbeReader()


class FailWarmProbeReader:
    def read(self, path, workdir):
        return ResultFolder(markdown="never reached")
'''


def _declare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dist: str,
             pkg: str, entry_name: str, module_body: str) -> None:
    package = tmp_path / pkg
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "reader.py").write_text(module_body, encoding="utf-8")
    info = tmp_path / f"{dist.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{GROUP}]\n{entry_name} = {pkg}.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


def _executor(tmp_path: Path):
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    from letapis_extract.tasks.executor import Executor

    return Executor(Settings(), spool)


def test_a_declared_warm_runs_at_startup_before_the_first_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare(
        tmp_path, monkeypatch,
        dist="warpprobe-sample", pkg="warpprobe_pkg",
        entry_name="warm_probe", module_body=WARM_MARKER_MODULE,
    )
    marker_dir = tmp_path / "warmmarker_probe"
    marker_dir.mkdir()
    (marker_dir / "__init__.py").write_text('MARKER = "loaded"\n', encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    sys.modules.pop("warmmarker_probe", None)
    try:
        _executor(tmp_path)
        assert "warmmarker_probe" in sys.modules, (
            "the reader declared warm=…, but nothing imported its runtime at "
            "startup — the first read would import it in a pool thread"
        )
    finally:
        sys.modules.pop("warmmarker_probe", None)


def test_a_failing_warm_makes_the_reader_unavailable_from_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare(
        tmp_path, monkeypatch,
        dist="failwarm-sample", pkg="failwarm_pkg",
        entry_name="fail_warm_probe", module_body=FAILING_WARM_MODULE,
    )
    executor = _executor(tmp_path)

    record = next(
        (u for u in executor.unavailable if u.name == "fail_warm_probe"), None
    )
    assert record is not None, (
        "the warm failed, yet the reader is not in the unavailable list — the "
        "failure would surface at the first task as a verdict on the file"
    )
    assert "warm" in record.reason.lower(), (
        f"the reason does not name the warm: {record.reason!r}"
    )
    assert record.extensions == (".failwarm",), (
        "an unavailable reader must still own its extensions, so routing "
        "answers with the reason instead of «no reader covers»"
    )
    built = executor._build_reader("fail_warm_probe")
    assert isinstance(built, Refusal)
    assert built.code == "needs_runtime_unavailable", (
        f"a task routed to the failed reader must be refused as runtime "
        f"unavailable, got {built.code!r}: {built.message!r}"
    )

def test_a_process_that_never_reads_does_not_pay_the_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The serve process builds an Executor for routing and /health but never
    # runs a task: warming it imports Docling before the port binds, for a
    # runtime no task in this process will ever use.
    _declare(
        tmp_path, monkeypatch,
        dist="warmskip-sample", pkg="warmskip_pkg",
        entry_name="warm_probe", module_body=WARM_MARKER_MODULE,
    )
    marker_dir = tmp_path / "warmmarker_probe"
    marker_dir.mkdir(exist_ok=True)
    (marker_dir / "__init__.py").write_text('MARKER = "loaded"\n', encoding="utf-8")

    sys.modules.pop("warmmarker_probe", None)
    try:
        spool = SpoolLayout(tmp_path / "spool")
        spool.ensure()
        from letapis_extract.tasks.executor import Executor

        Executor(Settings(), spool, warm_readers=False)
        assert "warmmarker_probe" not in sys.modules, (
            "warm_readers=False still warmed the reader — a process that "
            "never reads pays the import it will never use"
        )
    finally:
        sys.modules.pop("warmmarker_probe", None)
