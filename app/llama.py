"""The one call the invoice reader makes to llama-server: a page in, JSON held to a schema out."""

from __future__ import annotations

import asyncio
import base64
import heapq
import itertools
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx

from .errors import ModelError, ModelUnavailable

TIMEOUT = httpx.Timeout(10.0, read=900.0)


class Queue:
    """Who is next at the model. Files take turns, page by page, so a long file does not hold up the short ones. As many
    pages go at once as there are slots and as fit in the server's memory (its ctx-size, which the slots share)."""

    def __init__(self, slots: int, room: int):
        self._slots, self._free, self._full = slots, room, room
        self._waiting: list = []
        self._order = itertools.count()

    @asynccontextmanager
    async def place(self, turn: int, size: int):
        size = min(size, self._full)
        go = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (turn, next(self._order), size, go))
        self._next()
        try:
            await go
            yield
        finally:
            if go.done() and not go.cancelled():
                self._slots, self._free = self._slots + 1, self._free + size
            self._next()

    def _next(self) -> None:
        while self._waiting:
            _, _, size, go = self._waiting[0]
            if not go.cancelled():
                if not self._slots or size > self._free:
                    return
                self._slots, self._free = self._slots - 1, self._free - size
                go.set_result(None)
            heapq.heappop(self._waiting)


class Llama:
    def __init__(self, url: str, model: str, key: str = "", parallel: int = 4, context: int = 16384, one_line: bool = True):
        self.url, self.model, self._one_line = url, model, one_line
        self._queue = Queue(parallel, context)
        self._http = httpx.AsyncClient(
            base_url=url, timeout=TIMEOUT, trust_env=False,  # never through a proxy: invoices stay on this machine
            headers={"Authorization": f"Bearer {key}"} if key else {},
            limits=httpx.Limits(max_connections=parallel + 4),
        )

    async def models(self) -> list[str]:
        try:
            answer = await self._http.get("/v1/models", timeout=5)
        except httpx.HTTPError as exc:
            raise ModelUnavailable(f"Can't reach llama-server at {self.url}. Is it running? (./start.sh)") from exc
        if answer.status_code >= 400:
            raise ModelError(_message(answer))
        return [m["id"] for m in answer.json().get("data") or []]

    async def ask(self, system: str, text: str, image: bytes | None, schema: dict[str, Any], max_tokens: int, started=None, turn: int = 0) -> Any:
        """The model's answer as a Python object, or None when it is not usable JSON.
        `started` is called when the page gets its turn; `turn` is its place within its file."""
        content: Any = text
        if image:
            url = "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")
            content = [{"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": text}]
        body = {
            "model": self.model, "stream": False, "temperature": 0, "max_tokens": max_tokens, "cache_prompt": True,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if self._one_line:
            body["grammar"] = grammar_of(schema)
        else:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}
        async with self._queue.place(turn, 3000 + len(text) // 2):  # the prompt and picture, the page's text, the answer
            if started:
                started()
            answer = await self._post(body)
        choice = (answer.get("choices") or [{}])[0]
        try:
            return json.loads((choice.get("message") or {}).get("content") or "")
        except ValueError:
            return None

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in (1, 2, 3):
            try:
                answer = await self._http.post("/v1/chat/completions", json=body)
            except httpx.HTTPError as exc:
                if attempt == 1 and isinstance(exc, httpx.RemoteProtocolError):
                    continue  # the server closed a kept connection: ask once more
                raise ModelUnavailable(f"Can't reach llama-server at {self.url} ({type(exc).__name__}). Is it running? (./start.sh)") from exc
            if answer.status_code < 400:
                return answer.json()
            if attempt < 3 and answer.status_code >= 500:
                await asyncio.sleep(attempt * attempt)  # still loading the model, or its memory is full for a moment
                continue
            raise ModelError(_message(answer))
        raise ModelError("llama-server gave no answer.")

    async def close(self) -> None:
        await self._http.aclose()


def grammar_of(schema: dict[str, Any]) -> str:
    """The schema as a llama.cpp grammar, laid out as the model lays out JSON by itself, except that each item of a bill
    stands on one line: that saves about 13 tokens an item. (Without any white space it finds no bill on some photos.)"""
    rules = {"string": r'''"\"" ([^"\\\x7F\x00-\x1F] | "\\" (["\\/bfnrt] | "u" [0-9a-fA-F]{4}))* "\""'''}
    quoted = lambda text: json.dumps(text, ensure_ascii=False)
    named = lambda value: quoted(json.dumps(value, ensure_ascii=False))
    line = lambda depth: "\n" + "  " * depth

    def rule(part: dict[str, Any], name: str, depth: int) -> str:
        if "enum" in part:
            rules[name] = " | ".join(named(value) for value in part["enum"])
        elif part["type"] == "object":
            flat = all(value["type"] == "string" for value in part["properties"].values())
            fields = [f"{named(key)} \": \" {rule(value, f'{name}-{key}', depth + 1)}" for key, value in part["properties"].items()]
            start, between, end = ("", ", ", "") if flat else (line(depth + 1), "," + line(depth + 1), line(depth))
            rules[name] = quoted("{" + start) + " " + f" {quoted(between)} ".join(fields) + " " + quoted(end + "}")
        elif part["type"] == "array":
            item, short = rule(part["items"], f"{name}-item", depth + 1), part["items"]["type"] == "string"
            start, between, end = ("", ", ", "") if short else (line(depth + 1), "," + line(depth + 1), line(depth))
            most = f"{{0,{part['maxItems'] - 1}}}" if "maxItems" in part else "*"
            rules[name] = f'"[]" | {quoted("[" + start)} {item} ({quoted(between)} {item}){most} {quoted(end + "]")}'
        elif part["type"] == "string":
            return "string"
        else:
            raise ValueError(f"No grammar for {part['type']!r}")
        return name

    rule(schema, "root", 0)
    return "\n".join(f"{name} ::= {body}" for name, body in rules.items())


def _message(answer: httpx.Response) -> str:
    try:
        error = answer.json().get("error")
    except ValueError:
        error = None
    message = error.get("message") if isinstance(error, dict) else error
    return str(message or answer.text or f"llama-server returned HTTP {answer.status_code}")[:500]
