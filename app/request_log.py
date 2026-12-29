"""One JSON line in the service's log for each call, and one for each batch read: when, who, what, how it went.
Never what a bill says, and never a key."""

from __future__ import annotations

import json
import secrets
import time
from datetime import datetime
from typing import Any


def write(event: str, **fields: Any) -> None:
    # JSON, so that nothing a caller sends (an address with a line break in it) can make a line of its own
    print(json.dumps({"time": datetime.now().astimezone().isoformat(timespec="seconds"), "event": event, **fields}), flush=True)


class RequestLog:
    """Writes a line when a call has been answered. Left out, because programs repeat them every few seconds: /health, and
    asking how far a job is."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        started, status = time.perf_counter(), 500  # 500 stands when the route fails before it answers
        state = scope.setdefault("state", {})  # the routes add `who` and `error`
        state["id"] = secrets.token_hex(4)

        async def told(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", state["id"].encode())]
            await send(message)

        try:
            await self.app(scope, receive, told)
        except Exception as exc:
            state["error"] = f"{type(exc).__name__}; the lines after this one say where"
            raise
        finally:
            method, path = scope["method"], scope["path"]
            if not (method == "GET" and status == 200 and path.startswith("/api/v1/jobs/")):
                headers = dict(scope["headers"])
                write("call", id=state["id"], who=state.get("who", "-"), address=(scope.get("client") or ["?"])[0],
                      app=headers.get(b"user-agent", b"").decode("latin-1")[:120], call=f"{method} {path[:200]}",
                      status=status, seconds=round(time.perf_counter() - started, 2),
                      kb=round(int(headers.get(b"content-length", 0)) / 1024, 1), error=state.get("error", ""))
