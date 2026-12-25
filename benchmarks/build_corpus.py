"""Assemble data/benchmarks/ from benchmarks/corpus_manifest.json.

The corpus lives outside git (data/ is ignored); the manifest in git carries
the origin of every file and its sha256, so the corpus is rebuildable and
verifiable. Office files are copied from a local Docling checkout at the
manifest revision; the Latvian PDF is downloaded, then rendered to page
images (pdftoppm) whose text layer (pdftotext) is the ground truth.

Usage:
    uv run python benchmarks/build_corpus.py --docling-clone /path/to/docling
    uv run python benchmarks/build_corpus.py --check   # verify only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "benchmarks" / "corpus_manifest.json"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def check(corpus_root: Path, manifest: dict) -> list[str]:
    """Every manifest file present with the recorded sha256; returns problems."""
    problems: list[str] = []
    for case in manifest["files"]:
        for key in ("source", "groundtruth"):
            path = corpus_root / case[key]
            expected = case.get(f"{key}_sha256")
            if not path.is_file():
                problems.append(f"missing {case['id']}: {case[key]}")
            elif expected and sha256_of(path) != expected:
                problems.append(f"sha256 mismatch {case['id']}: {case[key]}")
    for case in manifest["files"]:
        origin = corpus_root / "omnidoc" / "images" / case["image"] if case.get("image") else None
        if origin is not None and case.get("origin_sha256"):
            if not origin.is_file():
                problems.append(f"missing {case['id']}: origin image {case['image']}")
            elif sha256_of(origin) != case["origin_sha256"]:
                problems.append(f"sha256 mismatch {case['id']}: origin image")
    license_entry = manifest.get("license")
    if license_entry:
        path = corpus_root / license_entry["path"]
        if not path.is_file():
            problems.append(f"missing {license_entry['path']} (licence)")
        elif sha256_of(path) != license_entry["sha256"]:
            problems.append(f"sha256 mismatch {license_entry['path']} (licence)")
    return problems


def build_office(corpus_root: Path, manifest: dict, clone: Path) -> int:
    """Copy office sources, groundtruth and the licence from the Docling checkout."""
    license_entry = manifest.get("license")
    if license_entry:
        src = clone / license_entry["source"]
        if not src.is_file():
            raise SystemExit(f"licence {src} not found in the Docling clone")
        dst = corpus_root / license_entry["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    tests_data = clone / "tests" / "data"
    copied = 0
    for case in manifest["files"]:
        if case.get("kind") == "latvian_scan":
            continue
        fmt = case["format"]
        name = Path(case["source"]).name
        for key, sub in (("source", "sources"), ("groundtruth", "groundtruth")):
            src = tests_data / fmt / sub / (name if key == "source" else name + ".md")
            dst = corpus_root / case[key]
            if not src.is_file():
                print(f"skip {case['id']}: {src} not in clone", file=sys.stderr)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            copied += 1
    return copied


def build_latvian(corpus_root: Path, manifest: dict) -> None:
    """Download the source PDF, render pages, keep the text layer as ground truth."""
    origin = manifest["latvian_origin"]
    pdf = corpus_root / "latvian" / Path(origin["url"]).name
    latvian_dir = corpus_root / "latvian"
    latvian_dir.mkdir(parents=True, exist_ok=True)
    if not pdf.is_file():
        print(f"downloading {origin['url']}")
        urllib.request.urlretrieve(origin["url"], pdf)
    actual = sha256_of(pdf)
    if actual != origin["sha256"]:
        raise SystemExit(f"latvian pdf sha256 mismatch: {actual} != {origin['sha256']}")
    pages = latvian_dir / "scans" / "pages"
    gt = latvian_dir / "scans" / "gt"
    pages.mkdir(parents=True, exist_ok=True)
    gt.mkdir(parents=True, exist_ok=True)
    for case in manifest["files"]:
        if case.get("kind") != "latvian_scan":
            continue
        n = int(case["id"].split("-")[1])
        page_png = pages / f"page-{n:02d}.png"
        gt_txt = gt / f"page-{n}.txt"
        if not page_png.is_file():
            subprocess.run(
                ["pdftoppm", "-r", "200", "-png", "-f", str(n), "-l", str(n),
                 str(pdf), str(pages / f"page-{n:02d}")],
                check=True,
            )
            produced = pages / f"page-{n:02d}-{n}.png"
            if produced.is_file() and produced != page_png:
                produced.rename(page_png)
        if not gt_txt.is_file():
            text = subprocess.run(
                ["pdftotext", "-f", str(n), "-l", str(n), str(pdf), "-"],
                check=True, capture_output=True, text=True,
            ).stdout
            gt_txt.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_corpus")
    parser.add_argument("--docling-clone", type=Path,
                        help="local Docling checkout at the manifest revision")
    parser.add_argument("--corpus-root", type=Path, default=ROOT / "data" / "benchmarks")
    parser.add_argument("--check", action="store_true",
                        help="verify the existing corpus against the manifest and stop")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    # Per-file sha256 for verification is recorded from the manifest itself.
    if args.check:
        problems = check(args.corpus_root, manifest)
        for problem in problems:
            print(problem, file=sys.stderr)
        print(f"check: {len(manifest['files'])} cases, {len(problems)} problems")
        return 1 if problems else 0

    if args.docling_clone is None:
        parser.error("--docling-clone is required to build (or run with --check)")
    copied = build_office(args.corpus_root, manifest, args.docling_clone)
    build_latvian(args.corpus_root, manifest)
    # PDF cases need the Latvian pages above and download the rest by manifest sha256.
    from benchmarks import build_pdf_corpus

    pdf_cases = [case for case in manifest["files"] if case["format"] == "pdf"]
    build_pdf_corpus.build_latvian_pdfs(args.corpus_root)
    build_pdf_corpus.build_docling_pdfs(
        args.corpus_root, [c for c in pdf_cases if c["kind"] == "pdf_docling"]
    )
    build_pdf_corpus.build_omni(
        args.corpus_root, [c for c in pdf_cases if c["kind"] == "pdf_omni"]
    )
    print(f"corpus built: {copied} office files copied, latvian rendered, "
          f"{len(pdf_cases)} PDF cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())