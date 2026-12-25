"""Who may ask the service: programs that name this machine, and never a page of a browser.

The service has no password, and it holds the texts of the user's documents. A page can point a
name of its own at 127.0.0.1, but it cannot come under an address: so any address will do, and a
name has to be known. A page that sends a form or opens the event channel gives itself away by
`Origin`, which programs do not send.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def name_in(host: str) -> str:
    """The name of a `Host` header without its port."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0].rstrip(".")


def is_ours(name: str, own: Iterable[str]) -> bool:
    if name in own:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class OnlyPrograms:
    def __init__(self, app: ASGIApp, names: Iterable[str], host: str = ""):
        self._app = app
        self._named = {name.lower() for name in names}
        self._own = {"localhost", "host.docker.internal", socket.gethostname().lower(), *self._named}
        if host:  # the name it listens on; a page under it is no program for that
            self._own.add(host.lower())

    def _refusal(self, headers: Headers) -> dict | None:
        name = name_in(headers.get("host", ""))
        if not is_ours(name, self._own):
            return {"reason": "host_not_allowed",
                    "detail": f"{name!r} is not known as a name of this machine: add it to server.names"}
        origin = headers.get("origin")
        if origin is not None and name_in(origin.partition("://")[2]) not in self._named:
            return {"reason": "origin_not_allowed",
                    "detail": f"a page of {origin!r} is not answered: its name is not in server.names"}
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = self._refusal(Headers(scope=scope)) if scope["type"] in ("http", "websocket") else None
        if refusal is None:
            await self._app(scope, receive, send)
        elif scope["type"] == "http":
            await JSONResponse(refusal, status_code=403)(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008, "reason": refusal["reason"]})
