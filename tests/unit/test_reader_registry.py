"""Reader registry: registration, validation, routing."""

from __future__ import annotations

import pytest

from letapis_extract.readers.base import ReaderManifest
from letapis_extract.readers.registry import (
    RegistrationError,
    build_routing,
    resolve_reader,
)

PROTOCOL = 1


def make_manifest(**overrides: object) -> ReaderManifest:
    fields: dict = {
        "name": "docling_office",
        "extensions": [".xlsx"],
        "version": 1,
        "resource_class": "light",
        "options": {},
        "content_rule": "any",
        "protocol_version": PROTOCOL,
    }
    fields.update(overrides)
    return ReaderManifest(**fields)  # type: ignore[arg-type]


def test_routing_built_from_manifests() -> None:
    routing = build_routing([make_manifest()])
    assert routing == {".xlsx": [{"reader": "docling_office", "when": "any"}]}


def test_config_routing_overrides_manifest_map() -> None:
    routing = build_routing(
        [make_manifest()],
        overrides={".xlsx": [{"reader": "other", "when": "text_layer_absent"}]},
    )
    assert routing[".xlsx"] == [{"reader": "other", "when": "text_layer_absent"}]


def test_duplicate_name_is_refused() -> None:
    # Names are unique: a manifest with someone else's name does not enter.
    first = make_manifest()
    second = make_manifest(name="docling_office", extensions=[".xls"])
    with pytest.raises(RegistrationError):
        build_routing([first, second])


def test_empty_extensions_is_refused() -> None:
    with pytest.raises(RegistrationError):
        build_routing([make_manifest(extensions=[])])


def test_malformed_extension_is_refused() -> None:
    with pytest.raises(RegistrationError):
        build_routing([make_manifest(extensions=["xlsx"])])


def test_incompatible_protocol_version_is_refused() -> None:
    # The module declares protocol_version; an incompatible one is refused
    # with its reason.
    with pytest.raises(RegistrationError):
        build_routing([make_manifest(protocol_version=PROTOCOL + 1)])


def test_resolve_reader_returns_ordered_pairs() -> None:
    routing = build_routing([make_manifest()])
    assert resolve_reader(routing, ".xlsx") == [{"reader": "docling_office", "when": "any"}]


def test_resolve_unknown_extension_is_empty() -> None:
    routing = build_routing([make_manifest()])
    assert resolve_reader(routing, ".pdf") == []