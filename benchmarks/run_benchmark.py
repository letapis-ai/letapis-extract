"""One-command benchmark: run every corpus case through the routed reader.

Dispatch is the service's own: the corpus file's extension goes through
build_routing/resolve_reader, so a reader added to the service later (a
pictures reader, a PDF reader) joins the benchmark without any edit
here — the harness never names a reader. Cases whose ground truth is born
through LibreOffice leave the denominator when LibreOffice is not installed.

Usage:
    uv run python benchmarks/run_benchmark.py [--threshold 0.95] [--reader pdf] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # direct script runs put benchmarks/ on sys.path, not the repo root
    sys.path.insert(0, str(ROOT))

from benchmarks.cer_wer import score_texts
from benchmarks.compare import DEFAULT_THRESHOLD, compare_texts
from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder
from letapis_extract.readers.registry import (
    acting_reader,
    build_routing,
    discover_manifests,
)

MANIFEST = ROOT / "benchmarks" / "corpus_manifest.json"
MAX_FILE_BYTES = 200_000_000  # generous: the corpus is small, limits are not the subject


@dataclass
class CaseOutcome:
    case_id: str
    fmt: str
    reader: str | None  # None when no reader covers the extension
    counted: bool = False
    ratio: float = 0.0
    matched: int = 0
    total: int = 0
    missing: list[str] = field(default_factory=list)
    skipped: bool = False  # refused / no ground truth / LO-excluded
    reason: str = ""
    cer: float | None = None  # edit-distance measure; None when skipped
    wer: float | None = None


def build_readers(manifests: list[ReaderManifest], model_url: str = "", model_name: str = "") -> dict[str, object]:
    """The service's own construction, once per name.

    Without the model pair the heavy readers refuse scans and pictures with
    needs_runtime_unavailable, as they do in the service.
    """
    readers: dict[str, object] = {}
    for manifest in manifests:
        if manifest.build is None:
            continue
        try:
            reader = manifest.build(max_file_bytes=MAX_FILE_BYTES, model_url=model_url, model_name=model_name)
            # Mirror the executor's discovery loop, warm included: production
            # pays the reader's imports at startup, so the harness must too —
            # otherwise its first-read seconds carry a cold import the service
            # no longer has.
            if manifest.warm is not None:
                manifest.warm()
            readers[manifest.name] = reader
        except Exception:  # the service refuses such a reader at discovery; here it is simply absent
            continue
    return readers


def run_case(case: dict, routing: dict, readers: dict[str, object],
             corpus_root: Path, workdir_root: Path, threshold: float,
             spare: dict[str, list[str]] | None = None) -> CaseOutcome:
    source = corpus_root / case["source"]
    suffix = source.suffix.lower()
    # A PDF case is told apart by its kind (text layer, scan, mixed): the path a file takes
    # inside the one PDF reader is what the table has to show.
    fmt = f"pdf:{case['kind']}" if case["format"] == "pdf" else case["format"]
    outcome = CaseOutcome(case_id=case["id"], fmt=fmt, reader=None)

    # libreoffice_dependent is provenance only (the ground truth was born via a
    # LibreOffice path); these readers do not use LO, and the measure compares
    # content, so the flag does not leave the denominator.

    outcome.reader = acting_reader(routing, suffix)
    if outcome.reader is None:
        outcome.skipped = True
        waiting = (spare or {}).get(suffix)
        outcome.reason = (f"nobody acts for {suffix}; name a spare reader with --reader: {', '.join(waiting)}"
                          if waiting else f"no reader declares {suffix}")
        return outcome

    reader = readers.get(outcome.reader)
    if reader is None:
        outcome.skipped = True
        outcome.reason = f"reader {outcome.reader} declared but not buildable"
        return outcome

    workdir = workdir_root / case["id"].replace("/", "__")
    workdir.mkdir(parents=True, exist_ok=True)
    result = reader.read(source, workdir)
    if isinstance(result, Refusal):
        outcome.skipped = True
        outcome.reason = f"refused: {result.code}: {result.message}"
        return outcome
    if not isinstance(result, ResultFolder):
        outcome.skipped = True
        outcome.reason = f"unexpected reader return: {type(result).__name__}"
        return outcome

    groundtruth = (corpus_root / case["groundtruth"]).read_text(encoding="utf-8")
    edit_score = score_texts(groundtruth, result.markdown)
    outcome.cer = edit_score.cer
    outcome.wer = edit_score.wer
    comparison = compare_texts(groundtruth, result.markdown, threshold=threshold)
    outcome.counted = comparison.counted
    outcome.ratio = comparison.ratio
    outcome.matched = comparison.matched
    outcome.total = comparison.total
    outcome.missing = comparison.missing[:5]
    if comparison.skipped:
        outcome.skipped = True
        outcome.reason = "empty ground truth"
    return outcome


def aggregate(outcomes: list[CaseOutcome]) -> dict[str, dict]:
    """Group by (reader, format): counted/total files and the refused share."""
    table: dict[str, dict] = {}
    for outcome in outcomes:
        key = f"{outcome.reader or '—'} · {outcome.fmt}"
        row = table.setdefault(key, {"counted": 0, "total": 0, "skipped": 0,
                                     "ratios": [], "outcomes": []})
        row["outcomes"].append(outcome)
        if outcome.skipped:
            row["skipped"] += 1
            continue
        row["total"] += 1
        row["ratios"].append(outcome.ratio)
        if outcome.counted:
            row["counted"] += 1
    return table


def print_table(table: dict[str, dict], outcomes: list[CaseOutcome]) -> None:
    print(f"{'reader · type':<34} {'matched/total':>14} {'excluded':>10}  mean ratio")
    for key in sorted(table):
        row = table[key]
        mean = sum(row["ratios"]) / len(row["ratios"]) if row["ratios"] else 0.0
        print(f"{key:<34} {row['counted']:>6}/{row['total']:<7} {row['skipped']:>10}  {mean:.3f}")
    print()
    for outcome in outcomes:
        if outcome.skipped:
            continue
        if not outcome.counted:
            print(f"MISMATCH {outcome.case_id} [{outcome.reader}] "
                  f"ratio={outcome.ratio:.2f} matched={outcome.matched}/{outcome.total}")
            for item in outcome.missing:
                print(f"    not found: {item[:120]}")
    refused = [o for o in outcomes if o.skipped and o.reason]
    if refused:
        print("\nexcluded/refused:")
        for outcome in refused:
            print(f"    {outcome.case_id}: {outcome.reason}")


CER_PAGE_THRESHOLD = 0.05  # the per-page pass threshold; rationale: cer_wer.PAGE_CER_THRESHOLD


def cer_summary(outcomes: list[CaseOutcome]) -> dict[str, dict]:
    """Per reader and format: cases scored, how many are within the CER threshold, median CER."""
    groups: dict[str, list[float]] = {}
    for outcome in outcomes:
        if outcome.skipped or outcome.cer is None:
            continue
        groups.setdefault(f"{outcome.reader or '—'} · {outcome.fmt}", []).append(outcome.cer)
    summary = {}
    for key, values in groups.items():
        ordered = sorted(values)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
        summary[key] = {
            "scored": len(values),
            "within": sum(1 for v in values if v <= CER_PAGE_THRESHOLD),
            "median_cer": round(median, 4),
        }
    return summary


def print_cer_summary(outcomes: list[CaseOutcome]) -> None:
    summary = cer_summary(outcomes)
    if not summary:
        return
    print(f"\n{'reader · type':<34} {'CER<=0.05/scored':>18} {'median CER':>12}")
    for key in sorted(summary):
        row = summary[key]
        print(f"{key:<34} {row['within']:>9}/{row['scored']:<8} {row['median_cer']:>12.3f}")


def print_edit_scores(outcomes: list[CaseOutcome]) -> None:
    """Per-case edit-distance table: CER and WER next to the line share."""
    scored = [o for o in outcomes if not o.skipped and o.cer is not None]
    if not scored:
        return
    print(f"\n{'case':<40} {'line share':>11} {'CER':>7} {'WER':>7}")
    for outcome in scored:
        cer = f"{outcome.cer:.3f}" if outcome.cer is not None else "—"
        wer = f"{outcome.wer:.3f}" if outcome.wer is not None else "—"
        print(f"{outcome.case_id:<40} {outcome.ratio:>11.2f} {cer:>7} {wer:>7}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_benchmark")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--corpus-root", type=Path, default=ROOT / "data" / "benchmarks")
    parser.add_argument("--json", type=Path, default=None, help="write outcomes as JSON")
    parser.add_argument("--format", default=None,
                        help="run only cases of this format (e.g. pdf)")
    parser.add_argument("--reader", action="append", default=[],
                        help="let this reader act for every format it declares, spare ones too; may be repeated")
    parser.add_argument("--model-url", default="", help="the model server of the heavy readers")
    parser.add_argument("--model-name", default="", help="the name that server knows the model under")
    args = parser.parse_args(argv)

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifests = discover_manifests()
    known = {m.name: m for m in manifests}
    if unknown := [name for name in args.reader if name not in known]:
        parser.error(f"not installed: {', '.join(unknown)}; there are {', '.join(sorted(known))}")
    routing = build_routing(manifests, {
        ext: [{"reader": name, "when": "any"}] for name in args.reader for ext in known[name].extensions
    })
    spare = {ext: [m.name for m in manifests if m.spare and ext in m.extensions]
             for m in manifests if m.spare for ext in m.extensions}
    readers = build_readers(manifests, args.model_url, args.model_name)
    print(f"routing: {sorted(routing)}; readers built: {sorted(readers)}")

    outcomes: list[CaseOutcome] = []
    with tempfile.TemporaryDirectory(prefix="bench_") as tmp:
        workdir_root = Path(tmp)
        for case in manifest["files"]:
            if args.format and case["format"] != args.format:
                continue
            outcomes.append(run_case(case, routing, readers,
                                      args.corpus_root, workdir_root,
                                      args.threshold, spare))
    table = aggregate(outcomes)
    print_table(table, outcomes)
    print_edit_scores(outcomes)
    print_cer_summary(outcomes)

    if args.json:
        args.json.write_text(json.dumps([{
            "case_id": o.case_id, "format": o.fmt, "reader": o.reader,
            "counted": o.counted, "ratio": round(o.ratio, 4),
            "matched": o.matched, "total": o.total, "skipped": o.skipped,
            "reason": o.reason, "missing": o.missing,
            "cer": round(o.cer, 4) if o.cer is not None else None,
            "wer": round(o.wer, 4) if o.wer is not None else None,
        } for o in outcomes], ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\njson: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())