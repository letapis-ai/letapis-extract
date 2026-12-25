"""Health names the readers: extensions and version per reader, from the manifests."""

from __future__ import annotations

from letapis_extract.readers.base import ReaderManifest
from letapis_extract.readers.registry import readers_payload


def manifest(name: str, extensions: list[str], version: int) -> ReaderManifest:
    return ReaderManifest(
        name=name, extensions=extensions, version=version, resource_class="light"
    )


def test_each_reader_is_named_with_its_extensions_and_version() -> None:
    payload = readers_payload([manifest("office", [".xlsx", ".docx"], 3)])
    assert payload == [{"name": "office", "extensions": [".docx", ".xlsx"], "version": 3}]


def test_two_readers_are_two_entries_in_name_order() -> None:
    payload = readers_payload(
        [manifest("zeta", [".epub"], 1), manifest("alpha", [".pptx"], 7)]
    )
    assert [(r["name"], r["version"]) for r in payload] == [("alpha", 7), ("zeta", 1)]


def test_no_readers_is_an_empty_list_not_a_missing_key() -> None:
    assert readers_payload([]) == []
