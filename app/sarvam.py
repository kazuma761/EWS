"""Indian-language parts of a bill into English, with Sarvam AI's cloud API (https://docs.sarvam.ai).

Only a value written in an Indian script goes to Sarvam, one value at a time: a name, an address, an item's description.
Never the picture, the page, an amount, a date or a GSTIN. Names are spelled in English letters (transliterate: "ಶ್ರೀ
ಲಕ್ಷ್ಮಿ ಸ್ಟೋರ್ಸ್" -> "Shri Lakshmi Stores", not its meaning); addresses and descriptions are translated. The text as
printed stays in the cell's note. Off unless SARVAM_API_KEY is set.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from .engine.checks import SCORE, score

URL = "https://api.sarvam.ai"
INDIAN = re.compile(r"[\u0900-\u0D7F]")  # Devanagari to Malayalam: the scripts Sarvam's translate and transliterate read
NAMES = ("VendorName", "CustomerName", "VendorAddressRecipient", "BillingAddressRecipient")  # spelled, not translated
TEXTS = ("VendorAddress", "BillingAddress")  # translated, like each item's Description
MAX_INPUT = 1000  # characters mayura:v1 takes at once
LANGUAGES = {
    "hi-IN": "Hindi", "bn-IN": "Bengali", "gu-IN": "Gujarati", "kn-IN": "Kannada", "ml-IN": "Malayalam",
    "mr-IN": "Marathi", "od-IN": "Odia", "pa-IN": "Punjabi", "ta-IN": "Tamil", "te-IN": "Telugu",
}


class SarvamError(Exception):
    pass


def indian(value: str) -> bool:
    # shortcut: a value over MAX_INPUT stays as printed; split it into sentences if such addresses turn up
    return bool(INDIAN.search(value)) and len(value) <= MAX_INPUT


class Sarvam:
    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=URL, timeout=httpx.Timeout(30.0), headers={"api-subscription-key": key}, transport=transport,
        )
        self._gate = asyncio.Semaphore(4)

    async def english(self, text: str, name: bool) -> tuple[str, str]:
        """-> (the text in English, the language it was in)."""
        route, field = ("/transliterate", "transliterated_text") if name else ("/translate", "translated_text")
        body: dict[str, Any] = {"input": text, "source_language_code": "auto", "target_language_code": "en-IN"}
        if not name:
            body |= {"model": "mayura:v1", "mode": "formal"}  # mayura is the model that detects the language itself
        try:
            async with self._gate:
                answer = await self._http.post(route, json=body)
        except httpx.HTTPError as exc:
            raise SarvamError(f"Can't reach Sarvam ({type(exc).__name__}).") from exc
        if answer.status_code >= 400:
            raise SarvamError(_message(answer))
        data = answer.json()
        english = str(data.get(field) or "").strip()
        if not english:
            raise SarvamError("Sarvam answered without a translation.")
        return english, LANGUAGES.get(data.get("source_language_code"), "an Indian language")

    async def translate(self, row: dict[str, Any]) -> str:
        """Puts English in place of each Indian-script value of one bill. -> what went wrong, or "" when nothing did.
        A value Sarvam could not do stays as printed."""
        values, levels, notes = row["values"], row["levels"], row["notes"]
        wanted = [(values, levels, f, f in NAMES) for f in (*NAMES, *TEXTS) if indian(values.get(f) or "")]
        wanted += [(i["values"], i["levels"], "Description", False) for i in row["items"] if indian(i["values"].get("Description") or "")]
        if not wanted:
            return ""
        asked: dict[tuple[str, bool], asyncio.Task] = {}  # a recipient is often the name again: asked once
        for vals, _, f, name in wanted:
            if (vals[f], name) not in asked:
                asked[vals[f], name] = asyncio.ensure_future(self.english(vals[f], name))
        await asyncio.gather(*asked.values(), return_exceptions=True)

        problem, lines = "", []
        for vals, lvls, f, name in wanted:
            task = asked[vals[f], name]
            if task.exception():
                problem = problem or str(task.exception())
                continue
            (english, language), printed = task.result(), vals[f]
            vals[f] = english
            if lvls[f] == "ok":  # it was found in the file's text; the English cannot be
                lvls[f] = "read"
            if vals is not values:
                lines.append(printed)
                continue
            said = (f"Spelled in English letters by Sarvam; on the bill, in {language}: {printed}" if name
                    else f"Translated from {language} by Sarvam; on the bill: {printed}")
            notes[f] = f"{notes[f]} {said}" if notes.get(f) else said
        if lines:
            said = "Item lines translated by Sarvam; on the bill: " + " | ".join(lines)
            notes["Description"] = f"{notes['Description']} {said}" if notes.get("Description") else said
            found = [i["levels"]["Description"] for i in row["items"] if i["values"]["Description"]]
            levels["Description"] = min(found, key=lambda level: SCORE.get(level, 0))  # as `checks.finish` does
        row["confidence"] = score(row)
        return problem

    async def close(self) -> None:
        await self._http.aclose()


def _message(answer: httpx.Response) -> str:
    try:
        error = answer.json().get("error")
    except ValueError:
        error = None
    message = error.get("message") if isinstance(error, dict) else error
    return f"Sarvam: {message or f'HTTP {answer.status_code}'}"[:300]
