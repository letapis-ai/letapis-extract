"""CLI: run — the service, which starts its worker itself; check — is it fit; read — one file without it."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from letapis_extract.config import ConfigError, find_config, load_settings

#: How long a stop waits for a request in flight, an upload as a rule.
STOP_WAITS_S = 10
#: A copy that was just told to stop holds the queue while it waits, and a little longer.
WAITS_FOR_THE_FORMER_S = STOP_WAITS_S + 5.0


def _socket(config):
    """The port, taken alone: on Windows two may listen on one unless the first forbids it."""
    if sys.platform != "win32":
        return config.bind_socket()
    import socket

    taken = socket.socket(socket.AF_INET6 if ":" in config.host else socket.AF_INET)
    taken.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        taken.bind((config.host, config.port))
    except OSError as exc:
        raise SystemExit(f"{config.host}:{config.port}: {exc}") from exc
    taken.set_inheritable(True)
    return taken


def _first(names: list[str], most: int = 20) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _left_out(outcome) -> list[str]:
    """What the service would lay beside the text or write to meta.yaml, and `read` does not print."""
    from letapis_extract.readers.base import figure_text

    said = []
    if outcome.pages_unread:
        pages = [f"{page} ({reason})" for page, reason in sorted(outcome.pages_unread.items())]
        said.append(f"pages without text: {_first(pages)}")
    if outcome.pictures_left:
        said.append(f"pictures left out: {sum(outcome.pictures_left.values())}")
    unread = [figure.index for figure in outcome.figures if not figure.md]
    if unread:
        said.append(f"pictures inside that no model has read: {_first([f'fig_{index}' for index in unread])}")
    apart = [figure.index for figure in outcome.figures if figure_text(figure)]
    if apart:
        said.append(f"words found on pictures, not in this text: {_first([f'fig_{index}' for index in apart])}")
    if outcome.chapters_error:
        said.append(f"chapters were not read: {outcome.chapters_error}")
    if outcome.text_lost:
        said.append(f"text that was not read: {_first(outcome.text_lost)}")
    return said


def _read(file: Path, settings) -> int:
    import tempfile

    from letapis_extract.check import faults, not_loaded
    from letapis_extract.readers.base import Refusal
    from letapis_extract.readers.registry import picture_of
    from letapis_extract.spool import SpoolLayout
    from letapis_extract.tasks.executor import Executor

    if not file.is_file():
        print(f"no such file: {file}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as scrap:
        executor = Executor(settings, SpoolLayout(Path(scrap)), warm_readers=False)
        outcome = executor.read_alone(file.absolute(), Path(scrap))  # a link is read by its own name
    if isinstance(outcome, Refusal):
        print(f"{outcome.code}: {outcome.message}", file=sys.stderr)
        broken = not_loaded(faults(picture_of(executor.roles).unavailable_readers))
        if outcome.code == "unsupported_ext" and broken:
            print(f"not loaded: {broken}", file=sys.stderr)
        return 1
    for said in _left_out(outcome):
        print(said, file=sys.stderr)
    sys.stdout.reconfigure(encoding="utf-8")  # a Windows console says otherwise, and the text is any
    try:
        print(outcome.markdown, flush=True)
    except BrokenPipeError:  # `| head` has had enough; the exit would flush into the closed pipe again
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="letapis-extract")
    parser.add_argument("--config", type=Path, help="default: ~/.config/letapis/extract.yaml, if it is there")
    subcommands = parser.add_subparsers(dest="command", required=True, metavar="{run,check,read}")
    subcommands.add_parser("run", help="run the service: the API and the worker beside it")
    subcommands.add_parser("check", help="ask the running service if it is fit; exit 0 when it is")
    read = subcommands.add_parser("read", help="read one file without the service and print its text")
    read.add_argument("file", type=Path)
    worker = subcommands.add_parser("worker")  # not for a person: the service starts it and holds its stdin
    worker.add_argument("--leashed", action="store_true", required=True)
    args = parser.parse_args(argv)

    if args.command == "worker":
        from letapis_extract.spool import SpoolLayout
        from letapis_extract.worker import run_worker, told_by_the_keeper

        settings, mark = told_by_the_keeper()
        run_worker(settings, SpoolLayout(Path(settings.spool.path).expanduser()), mark=mark)
        return

    try:
        settings = load_settings(args.config or find_config())
    except ConfigError as exc:
        raise SystemExit(f"config: {exc}")

    if args.command == "check":
        from letapis_extract.check import address, check

        fit, why = check(address(settings.server.host, settings.server.port))
        print(why)
        raise SystemExit(0 if fit else 1)

    if args.command == "read":
        raise SystemExit(_read(args.file, settings))

    from letapis_extract.spool import SpoolLayout

    spool = SpoolLayout(Path(settings.spool.path).expanduser())

    from letapis_extract.lock import Held, hold

    spool.ensure()
    try:
        held = hold(spool.program_lock, WAITS_FOR_THE_FORMER_S)
    except Held as exc:
        raise SystemExit(
            f"the queue {spool.root} is served by another copy, process {exc.process}: "
            "stop it, or give this one a spool.path of its own"
        ) from exc

    import uvicorn

    from letapis_extract.keeper import WorkerProcess
    from letapis_extract.server import create_app

    server: uvicorn.Server | None = None
    beside = WorkerProcess(
        [sys.executable, "-P", "-m", "letapis_extract", "worker", "--leashed"], spool, settings,
        leaving=lambda: server is not None and server.should_exit,
    )
    server = uvicorn.Server(uvicorn.Config(
        create_app(settings, spool, worker=beside), host=settings.server.host,
        port=settings.server.port, timeout_graceful_shutdown=STOP_WAITS_S,
    ))
    with held:
        try:
            server.run(sockets=[_socket(server.config)])
        except KeyboardInterrupt:  # uvicorn has stopped by it and raises it again
            pass


if __name__ == "__main__":
    main()
