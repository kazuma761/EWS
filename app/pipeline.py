"""A file -> its bills. The prompt, the schema, the cleaning and the merging are the engine's own, in the same
order as before. New here: the pages of all files are read side by side, and each bill gets its `authenticity`."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from datetime import date, timedelta
from typing import Any

from . import authenticity
from .engine import prompts
from .engine.checks import _plain, clean, merge, parse_date, score
from .engine.reader import read_file
from .errors import InvoiceError, ModelError, ModelUnavailable
from .llama import Llama
from .sarvam import Sarvam
from .settings import Settings

MAX_ANSWER_TOKENS = 6000  # a page with many lines needs a few thousand; beyond this it is a runaway answer
REMEMBERED = 64  # files whose answers are kept in memory, so that the same file twice costs nothing


def _list(numbers: list[int]) -> str:
    return ("Page " if len(numbers) == 1 else "Pages ") + ", ".join(map(str, sorted(numbers)))


def _bills_only(pages: list) -> list:
    """Leaves out an e-way bill page that follows an invoice: it repeats the invoice's items, which then stood twice."""
    slip = lambda p: re.match(r"\s*e-?\s?way bill\b", p.text or "", re.IGNORECASE) and not re.search(r"tax invoice", p.text, re.IGNORECASE)
    return [p for n, p in enumerate(pages) if not (n and slip(p))]


class _Stopped(Exception):
    pass


class InvoicePipeline:
    def __init__(self, llama: Llama, settings: Settings, sarvam: Sarvam | None = None):
        self.llama, self.settings, self.sarvam = llama, settings, sarvam
        self._inspecting = asyncio.Semaphore(2)
        self._opening = asyncio.Semaphore(2)  # opening and drawing pages is work for the CPU: two files at a time
        self._known: OrderedDict[str, asyncio.Future] = OrderedDict()

    async def read(self, name: str, data: bytes, progress: Callable[[str, int, int], None] = lambda *_: None) -> dict[str, Any]:
        """-> {"file", "pages", "rows", "notices", "seconds"}. Raises InvoiceError with a message for the user."""
        started = time.monotonic()
        key = hashlib.sha256(data).hexdigest()
        while True:
            known = self._known.get(key)
            if known is None:
                answer = await self._first_read(key, name, data, progress)
                break
            progress("Waiting for the same file, which is being read", 0, 0)
            try:
                answer = await asyncio.shield(known)
                break
            except _Stopped:
                continue  # whoever was reading it gave up: read it here
        answer = deepcopy(answer)
        for row in answer["rows"]:
            row["file"] = name
        return {"file": name, "seconds": round(time.monotonic() - started, 1), **answer}

    async def _first_read(self, key: str, name: str, data: bytes, progress) -> dict[str, Any]:
        known = self._known[key] = asyncio.get_running_loop().create_future()
        known.add_done_callback(lambda f: f.cancelled() or f.exception())  # raised to whoever waits, never logged
        try:
            answer, whole = await self._read(name, data, progress)
        except BaseException as exc:
            del self._known[key]
            known.set_exception(_Stopped() if isinstance(exc, asyncio.CancelledError) else exc)
            raise
        known.set_result(answer)
        if not whole:
            del self._known[key]  # a page was lost: another try may read it
        while len(self._known) > REMEMBERED:
            self._known.popitem(last=False)
        return answer

    async def _read(self, name: str, data: bytes, progress) -> tuple[dict[str, Any], bool]:
        s = self.settings
        progress("Opening the file", 0, 0)
        async with self._opening:
            file = await asyncio.to_thread(read_file, name, data, s.max_pages, s.image_side)
        pages = _bills_only(file.pages)
        count, done = len(pages), 0
        progress("Waiting for the model", 0, count)
        began: list[float] = []  # when the model took up its first page: the wait in the queue is not reading time

        def turn() -> None:
            began.append(time.monotonic())
            progress("Reading", done, count)

        async def ask(n, page):
            nonlocal done
            found = await self.llama.ask(
                prompts.SYSTEM, prompts.page_request(page.number, len(file.pages), page.text, bool(page.image)), page.image,
                prompts.SCHEMA, MAX_ANSWER_TOKENS, started=turn, turn=n,
            )
            done += 1
            progress("Reading", done, count)
            return found

        inspection = asyncio.create_task(self._inspect(name, data))  # beside the model, not before it
        tasks = [asyncio.create_task(ask(n, page)) for n, page in enumerate(pages)]
        try:
            answers = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:  # stopped by the user: the model stops too
            for task in (*tasks, inspection):
                task.cancel()
            raise
        evidence = await inspection

        seconds = round(time.monotonic() - began[0], 1) if began else 0.0
        rows, failed, lost = [], [], []
        for page, answer in zip(pages, answers):
            if isinstance(answer, BaseException):
                if not isinstance(answer, (ModelUnavailable, ModelError)):
                    raise answer
                lost.append((page.number, str(answer)))
                continue
            found = answer.get("documents") if isinstance(answer, dict) else None
            if not isinstance(found, list):
                failed.append(page.number)
                continue
            for raw in found:
                row = clean(raw, page.text, s.date_format) if isinstance(raw, dict) else None
                if row:
                    said = {f: raw[f] for f in ("InvoiceDate", "TotalInWords") if isinstance(raw.get(f), str) and raw[f].strip()}
                    rows.append({"file": name, "pages": [page.number], "said": said, **row})
        if lost and not rows:
            raise InvoiceError(lost[0][1])

        merged = merge(list(rows))
        absorbed = [row for row in rows if not any(row is kept for kept in merged)]  # later pages of a bill
        for row in merged:
            words = dict(row.pop("said"))
            for other in absorbed:
                if other["pages"][0] in row["pages"]:
                    words.update(other["said"])  # the amount in words is on the last page
            self._date_gap(row)
            self._own_company(row)
            row["sha256"] = evidence.sha256
            row["authenticity"] = authenticity.judge(row, evidence, words)

        untranslated = ""
        if self.sarvam and merged:  # last, so that every check above was made on the text as printed
            untranslated = next((p for p in await asyncio.gather(*(self.sarvam.translate(row) for row in merged)) if p), "")

        notices = list(file.notes)
        if untranslated:
            notices.append(f"Some Indian-language text was left as printed: {untranslated}")
        if lost:
            notices.append(f"{_list([n for n, _ in lost])} could not be read: {lost[0][1]}")
        if failed:
            notices.append(f"{_list(failed)}: the model's answer could not be used. Try the file again.")
        if not merged and not failed and not lost:
            notices.append("No invoice, bill or receipt was found in this file.")
        return {"pages": count, "rows": merged, "notices": notices, "seconds": seconds}, not lost and not failed and not untranslated

    async def _inspect(self, name: str, data: bytes) -> authenticity.Evidence:
        async with self._inspecting:
            return await asyncio.to_thread(authenticity.inspect, name, data, self.settings.max_pages)

    def _own_company(self, row: dict[str, Any]) -> None:
        """Bills here are made out to us. Our own GSTIN or name in the seller's place: the model swapped seller and buyer,
        or this is a bill we issued. Marked, not swapped: which of the two it is, a person sees at a glance."""
        values, s = row["values"], self.settings
        if not (values["VendorGST"] in s.gstins or (s.company_name and _plain(values["VendorName"]) == _plain(s.company_name))):
            return
        for f in ("VendorName", "VendorGST", "CustomerName", "CustomerGST"):
            if values[f]:
                row["levels"][f] = "check"
                row["notes"][f] = "Our own company is in the seller's place: seller and buyer may be swapped, or this is a bill we issued."
        row["confidence"] = score(row)

    def _date_gap(self, row: dict[str, Any]) -> None:
        """`checks.clean` lets a date pass when it is up to three years old or lies in the next year, so a 2026
        misread as 2023 went through unmarked. The date stays as read; it is only marked for a look."""
        day, today = parse_date(row["values"]["InvoiceDate"]), date.today()
        if not day or row["levels"]["InvoiceDate"] == "check":
            return
        if day > today + timedelta(days=1):
            note = "This date has not come yet: the day or year may be misread."
        elif (today - day).days > self.settings.old_after_days:
            note = f"This is more than {self.settings.old_after_days} days ago: the year may be misread, or it is an old bill."
        else:
            return
        row["levels"]["InvoiceDate"], row["notes"]["InvoiceDate"] = "check", note
        row["confidence"] = score(row)
