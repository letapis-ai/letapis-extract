"""What an engine that knows only `readers` takes from /health: the first entry that has
the extension. New keys stand beside that list and never inside it."""

from __future__ import annotations

from pathlib import Path

from letapis_extract.config import Settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout


def _health(tmp_path: Path, routing: dict | None = None) -> dict:
    from fastapi.testclient import TestClient

    settings = Settings.model_validate({"readers": {"routing": routing or {}}})
    return TestClient(create_app(settings, SpoolLayout(tmp_path / "spool")), base_url="http://127.0.0.1").get("/health").json()


def _older_engine_hears(health: dict, extension: str) -> str | None:
    return next((r["name"] for r in health["readers"] if extension in r["extensions"]), None)


def test_the_first_entry_with_the_extension_is_the_acting_reader(tmp_path: Path) -> None:
    assert _older_engine_hears(_health(tmp_path), ".pdf") == "pdf_text"
    named = _health(tmp_path, {".pdf": [{"reader": "pdf"}]})
    assert _older_engine_hears(named, ".pdf") == "pdf"


def test_no_extension_is_both_read_and_unread(tmp_path: Path) -> None:
    health = _health(tmp_path, {".pdf": [{"reader": "no_such"}], ".png": []})
    read = {e for r in health["readers"] for e in r["extensions"]}
    unread = {e for r in health["unavailable_readers"] for e in r["extensions"]}
    assert ".pdf" in unread and not read & unread


def test_nothing_read_is_an_empty_list_and_not_a_missing_key(tmp_path: Path) -> None:
    known = _health(tmp_path)
    declared = {e for key in ("readers", "spare_readers") for r in known[key] for e in r["extensions"]}
    health = _health(tmp_path, {extension: [] for extension in declared})
    assert health["readers"] == []
    assert "spare_readers" in health, "the key by which an engine knows this contract is gone"
    assert [r for r in health["spare_readers"] if r["extensions"]] == []


def test_pictures_are_not_asked_for_until_the_config_names_their_reader(tmp_path: Path) -> None:
    assert _older_engine_hears(_health(tmp_path), ".png") is None
    named = _health(tmp_path, {".png": [{"reader": "pictures"}]})
    assert (_older_engine_hears(named, ".png"), _older_engine_hears(named, ".jpg")) == ("pictures", None)
