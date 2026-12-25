"""Dependency-direction probe: readers never import server/api/tasks/spool/config.

Direction: server/api -> spool/tasks -> readers -> libraries.
AST over sources, stdlib only: the probe must run before anything is installed.
"""

from __future__ import annotations

import ast
import shutil
from pathlib import Path

PKG = "letapis_extract"
FORBIDDEN = {"server", "api", "tasks", "spool", "config"}


def find_violations(source: str) -> list[str]:
    """Return offending import lines from one module's source."""
    hits: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            parts = name.split(".")
            if (
                parts
                and parts[0] == PKG
                and len(parts) > 1
                and parts[1] in FORBIDDEN
            ):
                hits.append(f"{name} (line {node.lineno})")
    return hits


def scan_tree(root: Path) -> list[str]:
    """Scan every reader module under root/src/<pkg>/readers for violations."""
    violations: list[str] = []
    readers_dir = root / "src" / PKG / "readers"
    for py in sorted(readers_dir.rglob("*.py")):
        for hit in find_violations(py.read_text(encoding="utf-8")):
            violations.append(f"{py.relative_to(root)}: {hit}")
    return violations


def test_checker_catches_violator(tmp_path: Path) -> None:
    # Red side: a deliberate violator in readers/ must be caught.
    fake_root = tmp_path / "repo"
    readers = fake_root / "src" / PKG / "readers"
    readers.mkdir(parents=True)
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "violator_reader.py"
    shutil.copy(fixture, readers / "violator_reader.py")
    violations = scan_tree(fake_root)
    assert len(violations) == 2, violations
    assert any("server" in v for v in violations)
    assert any("api" in v for v in violations)


def test_checker_passes_clean_reader() -> None:
    # Green side of the checker: reader imports stay inside readers/ and libs.
    good = (
        "from letapis_extract.readers.base import ReaderManifest\n"
        "from .base import ResultFolder\n"
        "import docling\n"
    )
    assert find_violations(good) == []


def test_repo_tree_is_clean() -> None:
    root = Path(__file__).resolve().parents[2]
    assert scan_tree(root) == []