"""Config: limits and heartbeat come from yaml, defaults from the contract."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from letapis_extract.config import ConfigError, load_settings


def write_yaml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def test_load_settings_reads_limits(tmp_path: Path) -> None:
    cfg = write_yaml(
        tmp_path,
        """
        server:
          host: 127.0.0.1
          port: 8123
        limits:
          max_file_bytes: 123
          max_bytes_per_page: 456
        """,
    )
    settings = load_settings(cfg)
    assert settings.limits.max_file_bytes == 123
    assert settings.limits.max_bytes_per_page == 456
    assert settings.server.port == 8123


def test_heartbeat_defaults_match_contract(tmp_path: Path) -> None:
    # The service's own heartbeat numbers: worker ticks every 5 s, unhealthy
    # at 30 s, status tick 30 s, heartbeat max 90 s.
    settings = load_settings(write_yaml(tmp_path, "server:\n  port: 1\n"))
    heartbeat = settings.heartbeat
    assert (heartbeat.worker_interval_s, heartbeat.unhealthy_after_s) == (5, 30)
    assert (heartbeat.status_tick_s, heartbeat.heartbeat_max_s) == (30, 90)


def test_missing_config_is_refused(tmp_path: Path) -> None:
    # A service without config does not start.
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "absent.yaml")


def test_broken_yaml_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(write_yaml(tmp_path, "server: [unclosed\n"))


def test_env_overrides_yaml(tmp_path: Path) -> None:
    # Settings live in config.yaml (+ env overlay), nothing in code.
    cfg = write_yaml(tmp_path, "server:\n  port: 8100\n")
    settings = load_settings(cfg, env={"LETAPIS_EXTRACT_SERVER__PORT": "9000"})
    assert settings.server.port == 9000


def test_foreign_env_is_ignored(tmp_path: Path) -> None:
    cfg = write_yaml(tmp_path, "server:\n  port: 8100\n")
    settings = load_settings(cfg, env={"OTHER_SERVICE_PORT": "9000"})
    assert settings.server.port == 8100


def test_concurrency_below_one_is_refused(tmp_path: Path) -> None:
    # A zero or negative window would leave the worker silently taking nothing
    # while /health still shows a living worker — the config must refuse it.
    cfg = write_yaml(
        tmp_path,
        """
        server:
          port: 8100
        worker:
          concurrency: 0
        """,
    )
    with pytest.raises(ConfigError):
        load_settings(cfg)


def test_concurrency_bound_holds_through_env_override(tmp_path: Path) -> None:
    cfg = write_yaml(tmp_path, "server:\n  port: 8100\n")
    with pytest.raises(ConfigError):
        load_settings(cfg, env={"LETAPIS_EXTRACT_WORKER__CONCURRENCY": "-1"})


def test_concurrency_of_one_is_accepted(tmp_path: Path) -> None:
    # Guard for the bound: too wide a lower limit (ge=2) would refuse the legal
    # minimum; no existing test feeds concurrency=1.
    cfg = write_yaml(
        tmp_path,
        """
        server:
          port: 8100
        worker:
          concurrency: 1
        """,
    )
    settings = load_settings(cfg)
    assert settings.worker.concurrency == 1


def test_the_label_of_the_pictures_model_follows_its_address_or_is_lost(tmp_path: Path) -> None:
    # The label goes into results: a node renamed behind a gateway must not re-read them all.
    named = "pictures_model:\n  url: http://node:8731/\n  name: gateway-qwen\n"
    plain = load_settings(write_yaml(tmp_path, named)).pictures_model
    assert (plain.url, plain.label) == ("http://node:8731", "gateway-qwen")
    assert load_settings(write_yaml(tmp_path, named + "  label: qwen4\n")).pictures_model.label == "qwen4"
    assert load_settings(write_yaml(tmp_path, "server:\n  port: 1\n")).pictures_model.url == ""


def test_a_pictures_model_without_a_name_is_trusted_whatever_answers(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(write_yaml(tmp_path, "pictures_model:\n  url: http://node:8731\n"))


@pytest.mark.parametrize(
    "line",
    [
        "url: http://node:87x", "url: node:8731", "url: http://", "url: ftp://node",
        "busy_pause_s: -1", "call_timeout_s: 0", "retry_pause_s: 0",
    ],
)
def test_a_pictures_model_that_can_never_be_asked_is_accepted(tmp_path: Path, line: str) -> None:
    fields = {"url": "http://node:8731", "name": "qwen"} | dict([line.split(": ", 1)])
    text = "pictures_model:\n" + "".join(f"  {key}: {value}\n" for key, value in fields.items())
    with pytest.raises(ConfigError):
        load_settings(write_yaml(tmp_path, text))


def test_a_service_without_a_file_does_not_start_or_keeps_its_tasks_in_a_chance_folder():
    from letapis_extract.config import load_settings as load

    settings = load(None, env={})
    assert settings.server.port == 8100
    assert settings.spool.path == "~/.letapis/extract/spool"


def test_the_file_the_environment_names_is_not_taken(tmp_path):
    from letapis_extract.config import find_config

    assert find_config({"LETAPIS_EXTRACT_CONFIG": str(tmp_path / "named.yaml")}) == tmp_path / "named.yaml"


def test_a_limit_shorter_than_the_beat_kills_every_worker() -> None:
    with pytest.raises(ConfigError, match="unhealthy_after_s"):
        load_settings(None, env={"LETAPIS_EXTRACT_HEARTBEAT__WORKER_INTERVAL_S": "60"})
