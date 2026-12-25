"""Service configuration: limits, heartbeat, spool paths.

Settings live in one yaml file (+ env overlay); `run` starts without it, on the defaults.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import httpx
import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

ENV_PREFIX = "LETAPIS_EXTRACT_"


class ConfigError(Exception):
    """Config is absent or broken: the service refuses to start."""


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8100
    event_poll_s: float = 0.5  # internal: how often the event tailer reads the log
    # Names by which engines on other machines call this one; an address needs none.
    names: list[str] = Field(default_factory=list)

    @field_validator("names", mode="before")
    @classmethod
    def from_one_line(cls, value: object) -> object:
        return [name.strip() for name in value.split(",") if name.strip()] if isinstance(value, str) else value


class SpoolConfig(BaseModel):
    path: str = "~/.letapis/extract/spool"


class LimitsConfig(BaseModel):
    max_file_bytes: int = 104857600  # 100 MB; the engine checks its own limit first
    # Below it on the spool's disk nothing is taken or read, because a full disk cuts every record short.
    min_free_mb: int = Field(default=256, ge=0)
    max_bytes_per_page: int = 2097152
    # Bounds on the figure pass (a document reader hands over embedded pictures, the
    # pictures reader reads each). The pass holds the model server alone, so its
    # deadline, and the one read begun before it, is how long every other heavy task
    # may wait for one document. Over a
    # bound the figure keeps the document's own labels and meta.yaml says why.
    max_figures_per_doc: int = 150
    min_figure_side: int = 32  # skip smaller pictures (icons, header logos)
    figure_pass_timeout_s: float = 1500.0
    # Per-read deadline for a heavy reader (the model server call): a hung call
    # cannot be interrupted, so a read that overruns this does not hold the worker — the
    # picture gets outcome `timeout`, the late result is discarded, and the worker
    # stops after writing its tail. Applies to a direct heavy task and the figure
    # pass alike. A reader that reports `deadline_s` overrides it.
    heavy_read_timeout_s: float = 60.0
    # The same for a light reader. Two hung files would otherwise hold both slots forever.
    light_read_timeout_s: float = Field(default=300.0, gt=0)
    # `concurrency` such processes and a worker of `max_rss_mb` have to fit into the memory together.
    read_process_timeout_s: float = Field(default=120.0, gt=0)
    read_process_memory_mb: int = Field(default=512, ge=1)


class HeartbeatConfig(BaseModel):
    # Floats so tests can compress the intervals; the defaults are the service's own numbers.
    worker_interval_s: float = 5
    unhealthy_after_s: float = 30
    status_tick_s: float = 30
    heartbeat_max_s: float = 90

    @model_validator(mode="after")
    def a_few_beats_fit(self) -> "HeartbeatConfig":
        if self.unhealthy_after_s < 3 * self.worker_interval_s:
            raise ValueError("heartbeat.unhealthy_after_s: at least three times worker_interval_s, "
                             "because a worker silent for so long is killed")
        return self


class WorkerConfig(BaseModel):
    # A window below 1 would leave the worker silently taking nothing.
    concurrency: int = Field(default=2, ge=1)
    # One ceiling for every worker class: the model lives in its own
    # server process now, so no weights ride in the reader process and the rss
    # limit does not grow for heavy readers. Over it the worker finishes the
    # batch and exits (the graceful path). Concurrent calls to the model server
    # are limited by the heavy semaphore — one heavy task at a time.
    max_rss_mb: int = 2048


class ModelConfig(BaseModel):
    # The vision model server the heavy readers call: an
    # OpenAI-compatible /v1/chat/completions address, e.g.
    # http://127.0.0.1:8321/v1/chat/completions. Empty — no model behind the
    # service: heavy readers refuse with needs_runtime_unavailable, and the
    # engine's retry round picks the file up once a server appears.
    url: str = ""
    # The name the server knows the model under (a vLLM served-model alias);
    # the request carries it as its model. Empty — the preset's own repository
    # id goes out, which is what a server echoing it (mlx_vlm.server) expects.
    name: str = ""


class PicturesModelConfig(BaseModel):
    """The strong model that describes pictures inside documents; scans stay with `model`.

    Its node serves other work first, so a picture waits until the node is free. No url —
    no such model: the figures are read by the reader that acts for .png, if the config names one.
    """

    # The server's root: /health and /v1/chat/completions are asked under it.
    url: str = ""
    # The model name the server must answer with; another one is not taken for it.
    name: str = ""
    # What results and kept descriptions call the model: pictures are read again when it
    # changes, and not when a gateway names the same model otherwise. Empty — the name.
    label: str = ""
    # The most pixels of one picture, for a node whose /health does not name its limit; a
    # larger one is sent in a smaller copy, the result keeps the picture itself.
    max_pixels: int = Field(default=3686400, ge=1)
    busy_pause_s: float = Field(default=30.0, gt=0)
    call_timeout_s: float = Field(default=180.0, gt=0)
    attempts: int = Field(default=3, ge=1)
    retry_pause_s: float = Field(default=600.0, gt=0)

    @model_validator(mode="after")
    def settle(self) -> "PicturesModelConfig":
        self.url = self.url.rstrip("/")
        self.label = self.label or self.name
        if self.url and not self.name:
            raise ValueError("pictures_model.url needs pictures_model.name to check the answers by")
        if self.url:
            try:
                address = httpx.URL(self.url)
            except httpx.InvalidURL as e:
                raise ValueError(f"pictures_model.url is no address: {e}") from e
            if address.scheme not in ("http", "https") or not address.host:
                raise ValueError("pictures_model.url needs http:// or https:// and a host")
        return self


class RoutingPair(BaseModel):
    reader: str
    when: str = "any"


class ReadersConfig(BaseModel):
    # Override of the ext→reader map: ordered {reader, when} pairs per ext.
    # Empty — the map is built from module manifests (extensions are the source).
    # An empty list switches the extension off.
    routing: dict[str, list[RoutingPair]] = Field(default_factory=dict)

    @field_validator("routing")
    @classmethod
    def one_spelling(cls, value: dict) -> dict:
        lowered = {ext.lower(): pairs for ext, pairs in value.items()}
        if len(lowered) != len(value) or not all(ext.startswith(".") for ext in lowered):
            raise ValueError("readers.routing: each extension once, with its dot, as \".pdf\"")
        return lowered


class Settings(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    spool: SpoolConfig = Field(default_factory=SpoolConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)
    pictures_model: PicturesModelConfig = Field(default_factory=PicturesModelConfig)
    readers: ReadersConfig = Field(default_factory=ReadersConfig)


def _env_overrides(env: Mapping[str, str]) -> dict:
    """Collect LETAPIS_EXTRACT_<PATH> env vars into a nested override dict.

    LETAPIS_EXTRACT_SERVER__PORT=9000 → {"server": {"port": "9000"}};
    pydantic coerces the string to the field type at validation.
    """
    overrides: dict = {}
    for key, value in env.items():
        if not key.startswith(ENV_PREFIX):
            continue
        parts = key[len(ENV_PREFIX):].lower().split("__")
        node = overrides
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return overrides


def _deep_merge(base: dict, extra: dict) -> dict:
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def find_config(env: Mapping[str, str] | None = None) -> Path | None:
    """The config of a service started without `--config`: the one the environment names,
    else the one beside the engine's own, else None — the defaults serve."""
    named = (env if env is not None else os.environ).get("LETAPIS_EXTRACT_CONFIG")
    if named:
        return Path(named)
    beside_the_engine = Path("~/.config/letapis/extract.yaml").expanduser()
    return beside_the_engine if beside_the_engine.is_file() else None


def load_settings(path: Path | None, env: Mapping[str, str] | None = None) -> Settings:
    """The settings of the file; without one, the defaults and the environment."""
    if path is not None and not Path(path).is_file():
        raise ConfigError(f"config not found: {path}")
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) if path is not None else None
        raw = raw or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"broken yaml: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config root must be a mapping: {path}")
    raw = _deep_merge(raw, _env_overrides(env if env is not None else os.environ))
    try:
        return Settings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config: {path}: {exc}") from exc