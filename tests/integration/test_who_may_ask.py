"""Whom the service answers: programs that name this machine, and no page of a browser."""

from __future__ import annotations

import socket
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from letapis_extract.config import load_settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout

PAGE = "page.example.com"
# `localhost` too: a page may be served by another program of this machine.
ORIGINS = [f"http://{PAGE}", "http://localhost:3000", "null"]
DOCKER = Path(__file__).parents[2] / "docker"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = load_settings(None, env={"LETAPIS_EXTRACT_SERVER__NAMES": "letapis_extract, reader.example.org"})
    return TestClient(create_app(settings, SpoolLayout(tmp_path / "spool")), base_url="http://127.0.0.1")


def test_a_page_under_a_name_of_its_own_reads_the_answers(client: TestClient) -> None:
    refused = client.get("/health", headers={"Host": f"{PAGE}:8100"})
    assert (refused.status_code, refused.json()["reason"]) == (403, "host_not_allowed")
    assert PAGE in refused.json()["detail"] and "server.names" in refused.json()["detail"]


@pytest.mark.parametrize("origin", ORIGINS)
def test_a_page_sends_a_file_or_listens_to_the_events(client: TestClient, origin: str) -> None:
    assert client.post("/v1/tasks", headers={"Origin": origin}).status_code == 403
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "ws://127.0.0.1/v1/events", headers={"Origin": origin}
    ) as channel:
        channel.close()


def test_an_engine_on_the_event_channel_is_turned_away(client: TestClient) -> None:
    with client.websocket_connect("ws://127.0.0.1/v1/events") as channel:
        channel.close()


@pytest.mark.parametrize("host", [
    "127.0.0.1:8100",  # beside the engine
    "192.0.2.10:8100", "[fd00::1]:8100",  # on another machine
    "letapis_extract:8100",  # in one network of containers, as `docker run --name` names it
    "host.docker.internal:8100",  # the engine in a container, the service on its host
    "localhost:8100", f"{socket.gethostname()}:8100", "Reader.Example.Org",
])
def test_an_engine_that_names_the_machine_is_turned_away(client: TestClient, host: str) -> None:
    assert client.get("/health", headers={"Host": host}).status_code == 200


def test_the_texts_of_the_documents_are_open_to_other_users_of_the_machine(tmp_path: Path) -> None:
    fresh, former = SpoolLayout(tmp_path / "fresh"), SpoolLayout(tmp_path / "former")
    former.root.mkdir(mode=0o755)
    for spool in (fresh, former):
        spool.ensure()
        assert stat.S_IMODE(spool.root.stat().st_mode) == 0o700


@pytest.mark.parametrize("compose", sorted(DOCKER.glob("docker-compose*.yml")), ids=lambda path: path.name)
def test_a_name_in_the_config_is_lost_in_the_container(tmp_path: Path, compose: Path) -> None:
    import yaml

    service = yaml.safe_load(compose.read_text(encoding="utf-8"))
    given = dict(line.split("=", 1) for line in service["services"]["extract"]["environment"] if "=" in line)
    config = tmp_path / "config.yaml"
    config.write_text("server: {names: [nas.example.org]}", encoding="utf-8")
    client = TestClient(create_app(load_settings(config, env=given), SpoolLayout(tmp_path / "spool")),
                        base_url="http://nas.example.org:8100")
    assert client.get("/health").status_code == 200


def test_a_service_does_not_know_the_name_it_listens_on(tmp_path: Path) -> None:
    settings = load_settings(None, env={"LETAPIS_EXTRACT_SERVER__HOST": "reader.example.org"})
    client = TestClient(create_app(settings, SpoolLayout(tmp_path / "spool")), base_url="http://reader.example.org:8100")
    assert client.get("/health").status_code == 200
    assert client.get("/health", headers={"Origin": "http://reader.example.org:3000"}).status_code == 403
