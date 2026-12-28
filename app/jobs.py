"""Batches that are read in the background. In memory only: a job is gone when it is deleted, 30 minutes after
it finished, or when the service stops."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from . import authenticity
from .errors import InvoiceError
from .pipeline import InvoicePipeline
from .request_log import write

KEPT_SECONDS = 1800


@dataclass
class Job:
    id: str
    files: list[dict[str, Any]]
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    task: asyncio.Task | None = None
    reading: list[asyncio.Task] = field(default_factory=list)  # one for each file, in the order of `files`

    def rows(self) -> list[dict[str, Any]]:
        return [row for file in self.files for row in file["rows"]]

    def view(self) -> dict[str, Any]:
        state = "reading" if self.ended is None else "done"
        return {"id": self.id, "state": state, "seconds": round((self.ended or time.monotonic()) - self.started, 1), "files": self.files}


async def read_all(pipeline: InvoicePipeline, files: list[dict[str, Any]], data: list[bytes], reading: list | None = None,
                   log: dict[str, str] | None = None) -> None:
    """Reads the files side by side and writes what happens into `files`. Their tasks go into `reading`, so that one
    file can be stopped (`Jobs.remove`) while the others go on."""

    async def one(file: dict[str, Any], content: bytes) -> None:
        def progress(message: str, done: int, pages: int) -> None:
            if file["state"] != "removed":  # a page of a removed file can still report once before it stops
                file.update(state="waiting" if message.startswith("Waiting") else "reading", message=message, done=done, pages=pages)

        try:
            answer = await pipeline.read(file["file"], content, progress)
            if file["state"] == "removed":
                return
            file.update(state="partial" if answer["notices"] else "done", message="", done=answer["pages"], **{k: answer[k] for k in ("pages", "rows", "notices", "seconds")})
        except InvoiceError as exc:
            file.update(state="error", message=str(exc))
        except Exception:
            logging.getLogger("invoice-api").exception("A file could not be read")
            file.update(state="error", message="Something went wrong with this file. The reason is in the log of the service.")

    started = time.monotonic()
    tasks = [asyncio.ensure_future(one(file, content)) for file, content in zip(files, data)]
    if reading is not None:
        reading[:] = tasks
    await asyncio.gather(*tasks, return_exceptions=True)  # a removed file ends as cancelled; `one` catches the rest
    authenticity.across([row for file in files for row in file["rows"]])
    failed = [file["message"] if file["file"] in file["message"] else f'{file["file"]}: {file["message"]}' for file in files if file["state"] == "error"]
    write("read", **(log or {}), files=len(files), names=", ".join(file["file"] for file in files)[:500], pages=sum(file["pages"] for file in files), bills=sum(len(file["rows"]) for file in files),
          failed=len(failed), error="; ".join(failed)[:500], seconds=round(time.monotonic() - started, 1))


def new_files(names: list[str]) -> list[dict[str, Any]]:
    return [{"file": name, "state": "waiting", "message": "Waiting", "done": 0, "pages": 0, "rows": [], "notices": [], "seconds": 0} for name in names]


class Jobs:
    def __init__(self, pipeline: InvoicePipeline):
        self.pipeline = pipeline
        self._jobs: dict[str, Job] = {}

    def start(self, names: list[str], data: list[bytes], log: dict[str, str] | None = None) -> Job:
        self._forget_old()
        job = Job(secrets.token_urlsafe(12), new_files(names))
        self._jobs[job.id] = job

        async def work() -> None:
            try:
                await read_all(self.pipeline, job.files, data, job.reading, log)
            finally:
                job.ended = time.monotonic()

        job.task = asyncio.create_task(work())
        return job

    def get(self, key: str) -> Job | None:
        self._forget_old()
        return self._jobs.get(key)

    def stop(self, key: str) -> bool:
        job = self._jobs.pop(key, None)
        if job and job.task:
            job.task.cancel()
        return job is not None

    def remove(self, key: str, index: int) -> bool:
        """Stops reading one file of a job and frees the model of its pages; the other files go on."""
        job = self._jobs.get(key)
        if not job or not 0 <= index < len(job.files):
            return False
        file = job.files[index]
        if file["state"] in ("waiting", "reading"):
            file.update(state="removed", message="Removed while it was read", rows=[])
            if index < len(job.reading):
                job.reading[index].cancel()
        return True

    def _forget_old(self) -> None:
        now = time.monotonic()
        for key in [k for k, j in self._jobs.items() if j.ended and now - j.ended > KEPT_SECONDS]:
            del self._jobs[key]
