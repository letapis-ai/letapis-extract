"""Pictures reader: images and scans through a model server over the network.

One model reads what is on the picture: text (OCR), and — where there is no text
— a description of the picture (`<detailed>` task; the capability check
showed one converter with `tasks=[detailed]` returns both). The
model is NOT in this process: the reader sends each page to a vision model
server over an OpenAI-compatible API (Docling's `ApiVlmEngine`), the address
comes from the service config (`model.url`). The server is a singleton for
calls — `resource_class: heavy_vlm`, and the executor serialises heavy tasks.

A server that is down, or an address that is not configured, is a runtime
problem, never a file fault: the read refuses with needs_runtime_unavailable,
and the engine's retry round picks the file up once the server is back.

The reader knows nothing of the service transport: `read(path, workdir)` returns
the same `ResultFolder`/`Refusal` shape as the office readers. It is connected
by declaration (entry point + `build`/`requires`), never by a name in the core.
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from urllib.parse import urlsplit

from letapis_extract.readers.base import ReaderManifest, Refusal, ResultFolder

PROTOCOL_VERSION = 1
MODEL_REPO = "ibm-granite/granite-docling-v2-500m"
PRESET = "granite_docling_v2_500m"
# The archive is mostly jpg/gif/png; the common raster formats ride along.
EXTENSIONS = [".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".webp"]
# The reachability probe before a read: seconds to the model server's port.
PROBE_TIMEOUT_S = 2.0
# Seconds one HTTP call to the model server may take; the read deadline is built from it,
# so a silent server answers with an error before the read is given up.
VLM_CALL_TIMEOUT_S = 50.0
# Around that call: encoding the picture and exporting the answer; a task waits for all three.
ENCODE_ROOM_S = 38.0
PICTURE_DEADLINE_S = VLM_CALL_TIMEOUT_S + PROBE_TIMEOUT_S + ENCODE_ROOM_S

# One converter per server address and served name, built lazily on the first
# read that needs it.
_CONVERTERS: dict[tuple[str, str], object] = {}
# Server calls are serialised — the lock covers the office reader's figures too,
# which the executor's second pass fills through this reader. Reentrant: the
# converter cache is touched while read() already holds it.
_MODEL_LOCK = threading.RLock()


def manifest() -> ReaderManifest:
    """Entry point letapis_extract.readers: a callable without arguments."""
    return ReaderManifest(
        name="pictures",
        extensions=list(EXTENSIONS),
        version=2,
        resource_class="heavy_vlm",
        # A folder may hold thousands of pictures nobody means to be read.
        spare=True,
        options={},
        content_rule="any",
        protocol_version=PROTOCOL_VERSION,
        requires=["docling"],
        build=build_reader,
        warm=warm,
        model={"model": MODEL_REPO, "runtime": "api"},
    )


def warm():
    """Land the VLM runtime's modules in the startup thread; the converter
    still builds per address on the first read, under its lock."""
    from docling.datamodel import base_models, pipeline_options, vlm_engine_options, vlm_prompts  # noqa: F401
    from docling import document_converter  # noqa: F401
    from docling.pipeline import vlm_pipeline  # noqa: F401


def build_reader(
    max_file_bytes: int, converter_factory=None, model_url: str = "",
    model_name: str = "",
) -> "PicturesReader":
    """The declaration's factory: the service calls it with its numbers.

    Building is cheap — it does NOT contact the model server. The converter is
    built lazily on the first `read` (once per address, not at discovery), so
    discovery and `/health` never pay for it. ``converter_factory`` is a seam
    for probes: the service passes nothing and gets the real Docling converter
    aimed at ``model_url``. ``model_name`` is the name the server knows the
    model under; empty — the request carries the preset's repository id.
    """
    return PicturesReader(
        max_file_bytes=max_file_bytes,
        converter_factory=converter_factory,
        model_url=model_url,
        model_name=model_name,
    )


def _probe_server(url: str) -> None:
    """Raise OSError when the model server cannot be reached.

    A failed HTTP request inside Docling comes back as an empty result, not an
    exception — a dead server would read as a blank picture (no_text, a final
    refusal). The probe turns "the server is not there" into a named runtime
    refusal before a single byte is sent.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        raise OSError(f"model server url has no host: {url!r}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT_S):
            return
    except OSError as exc:
        raise OSError(
            f"model server unreachable: {host}:{port}: {type(exc).__name__}: {exc}"
        ) from exc


def _get_converter(model_url: str, model_name: str = ""):
    """The shared Docling converter for one server address, built once.

    `tasks=[detailed]` is what makes one converter serve both cases: text on a
    picture with text, a description on a picture without. The engine is the
    network one (`ApiVlmEngine`): the picture leaves as a base64 PNG in an
    OpenAI-compatible chat request, and a failed request comes back as an empty
    result, never a torn document (docling api_image_request). A configured
    `model_name` rides the request as its model — a server serving the model
    under an alias answers 404 to the preset's repository id.
    """
    key = (model_url, model_name)
    cached = _CONVERTERS.get(key)
    if cached is not None:
        return cached
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        DocLangOptions,
        VlmConvertOptions,
        VlmPipelineOptions,
    )
    from docling.datamodel.vlm_prompts import DocLangTask
    from docling.datamodel.vlm_engine_options import ApiVlmEngineOptions, VlmEngineType
    from docling.document_converter import DocumentConverter, ImageFormatOption
    from docling.pipeline.vlm_pipeline import VlmPipeline

    engine_options = ApiVlmEngineOptions(
        engine_type=VlmEngineType.API, url=model_url, timeout=VLM_CALL_TIMEOUT_S,
        **({"params": {"model": model_name}} if model_name else {}),
    )
    vlm_options = VlmConvertOptions.from_preset(
        PRESET,
        engine_options=engine_options,
        doclang=DocLangOptions(tasks=[DocLangTask.DETAILED]),
    )
    converter = DocumentConverter(
        format_options={
            InputFormat.IMAGE: ImageFormatOption(
                pipeline_cls=VlmPipeline,
                pipeline_options=VlmPipelineOptions(
                    vlm_options=vlm_options, enable_remote_services=True
                ),
            )
        }
    )
    with _MODEL_LOCK:
        _CONVERTERS[key] = converter
    return converter


def _is_content(markdown: str) -> bool:
    """Whether the model produced something a reader can use.

    A picture with no text and no description yields only the `<!-- image -->`
    placeholder (or nothing) — that is `no_text`, not a result.
    """
    stripped = markdown.strip()
    if not stripped:
        return False
    # Drop the image placeholder; whatever remains is the text or the description.
    cleaned = stripped.replace("<!-- image -->", "").strip()
    return bool(cleaned)


class PicturesReader:
    """read(path, workdir): one image or scan -> markdown text or description."""

    def __init__(self, max_file_bytes: int, converter_factory=None, model_url: str = "",
                 model_name: str = ""):
        self.max_file_bytes = max_file_bytes
        # The converter factory is a seam: the service uses the real Docling
        # converter aimed at model_url, a probe injects one that answers or
        # fails in a controlled way.
        self._converter_factory = converter_factory
        self._model_url = model_url
        self._model_name = model_name

    def deadline_s(self, path: Path) -> float:
        """The seconds one read may take: the model call and what surrounds it."""
        return PICTURE_DEADLINE_S

    def server_answers(self) -> bool:
        """Whether the model server's port takes a connection now."""
        try:
            _probe_server(self._model_url)
        except OSError:
            return False
        return True

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        path = Path(path)
        declared = manifest().extensions
        if path.suffix.lower() not in declared:
            return Refusal(
                code="unsupported_ext",
                message=f"reader declares {declared}, got {path.suffix!r}",
            )
        try:
            # Source access is the environment, never a verdict on the file.
            size = path.stat().st_size
        except OSError as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"source file not accessible: {type(exc).__name__}: {exc}",
            )
        if size > self.max_file_bytes:
            return Refusal(
                code="too_big", message=f"{size} bytes over limit {self.max_file_bytes}"
            )
        # The real path needs a configured server; a probe's injected factory
        # decides for itself and is not second-guessed.
        if self._converter_factory is None and not self._model_url:
            return Refusal(
                code="needs_runtime_unavailable",
                message="no model server configured: set model.url in the service config",
            )
        # Building the converter is the runtime, never the file: a failure here
        # (no weights or module, unreachable server, disk, network) is
        # needs_runtime_unavailable, not corrupt_input — the file is not the
        # problem and a retry after fixing the environment must not need a
        # new task.
        try:
            with _MODEL_LOCK:
                if self._converter_factory is not None:
                    converter = self._converter_factory()
                else:
                    _probe_server(self._model_url)
                    converter = _get_converter(self._model_url, self._model_name)
        except Exception as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"pictures runtime unavailable: {type(exc).__name__}: {exc}",
            )
        try:
            with _MODEL_LOCK:
                # raises_on_error=False: a failed conversion comes back as a
                # result carrying errors, never as an exception blaming the file.
                result = converter.convert(str(path), raises_on_error=False)
                document = getattr(result, "document", None)
                markdown = figure_markdown = ""
                if document is not None:
                    markdown = document.export_to_markdown()
                    # A description is the model's guess, often a wrong one; inside a
                    # document only the text it read and the kind of picture stay.
                    figure_markdown = document.export_to_markdown(
                        blocked_meta_names={"description"}, image_placeholder=""
                    )
        except (ImportError, OSError) as exc:
            # runtime: missing module, network down, server died mid-read — the
            # file is whole, the environment is not.
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"pictures runtime unavailable: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # the file itself could not be parsed
            return Refusal(
                code="corrupt_input", message=f"{type(exc).__name__}: {exc}"
            )
        # A dead or broken server answers with empty text, never an exception
        # (docling api_image_request), and those pages carry INFERENCE_FAILURE
        # errors: the environment failed, not the file. Transient refusal — the
        # retry round reads it again once the server is back. A FAILURE status
        # without an inference fault is the file's own: invalid input, an
        # undecodable picture — corrupt_input, never a blank
        # picture's no_text. An empty reading with neither is a genuinely blank
        # picture: no_text stands.
        from docling.datamodel.base_models import ConversionStatus, FailureCategory

        server_failures = [
            error
            for error in getattr(result, "errors", None) or ()
            if error.category is FailureCategory.INFERENCE_FAILURE
        ]
        if server_failures:
            return Refusal(
                code="needs_runtime_unavailable",
                message=(
                    "model server failed on this picture: "
                    f"{server_failures[0].error_message}"
                ),
                # Docling words an answer cut by length or filtered this way.
                fault="page" if all(
                    str(error.error_message).startswith("VLM output incomplete")
                    for error in server_failures
                ) else "server",
            )
        if getattr(result, "status", None) is ConversionStatus.FAILURE:
            errors = list(getattr(result, "errors", None) or ())
            reason = errors[0].error_message if errors else "conversion failed"
            return Refusal(code="corrupt_input", message=f"{path.name}: {reason}")
        if not _is_content(markdown):
            return Refusal(
                code="no_text",
                message=f"{path.name}: nothing to extract — no text and no description",
            )
        return ResultFolder(markdown=markdown, figure_markdown=figure_markdown)