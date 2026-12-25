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
REGIONAL = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u0900-\u0D7F\u1C50-\u1C7F\uABC0-\uABFF]")  # + Urdu/Kashmiri/Sindhi, Santali, Manipuri: all 22
NAMES = ("VendorName", "CustomerName", "VendorAddressRecipient", "BillingAddressRecipient")  # spelled, not translated
TEXTS = ("VendorAddress", "BillingAddress")  # translated, like each item's Description
MAX_INPUT = 1000  # characters mayura:v1 takes at once
LANGUAGES = {  # English and the 22 languages of India's constitution: what Sarvam translates
    "en-IN": "English", "hi-IN": "Hindi", "bn-IN": "Bengali", "gu-IN": "Gujarati", "kn-IN": "Kannada", "ml-IN": "Malayalam",
    "mr-IN": "Marathi", "od-IN": "Odia", "pa-IN": "Punjabi", "ta-IN": "Tamil", "te-IN": "Telugu",
    "as-IN": "Assamese", "brx-IN": "Bodo", "doi-IN": "Dogri", "kok-IN": "Konkani", "ks-IN": "Kashmiri", "mai-IN": "Maithili",
    "mni-IN": "Manipuri", "ne-IN": "Nepali", "sa-IN": "Sanskrit", "sat-IN": "Santali", "sd-IN": "Sindhi", "ur-IN": "Urdu",
}
INDIAN_LANGUAGES = tuple(LANGUAGES)[1:]
DETECTED = tuple(LANGUAGES)[1:11]  # the Indian languages Sarvam can tell by itself, and the only ones it spells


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
        """A value of a bill -> (the value in English, the name of the language it was in)."""
        english, code = await self.convert(text, spell=name)
        return english, LANGUAGES.get(code, "an Indian language")

    async def convert(self, text: str, source: str = "auto", spell: bool = False) -> tuple[str, str]:
        """Indian-language `text` -> (it in English, the code of the language it was in). `spell` writes a name in English
        letters instead of translating it. `source` "auto": mayura:v1 tells the language itself; a named source goes to
        sarvam-translate:v1, which had every one of 25 made-up bill lines right where mayura dropped a word of one."""
        if spell:
            data = await self._ask("/transliterate", {"input": text, "source_language_code": source, "target_language_code": "en-IN"})
            return _result(data, "transliterated_text"), data.get("source_language_code") or source
        model = {"model": "mayura:v1", "mode": "formal"} if source == "auto" else {"model": "sarvam-translate:v1"}
        data = await self._ask("/translate", {"input": text, "source_language_code": source, "target_language_code": "en-IN", **model})
        return _result(data, "translated_text"), data.get("source_language_code") or source

    async def detect(self, text: str) -> str:
        code = (await self._ask("/text-lid", {"input": text})).get("language_code")
        if code not in LANGUAGES:
            raise SarvamError("Could not tell the language of this text: name it as the source.")
        return code

    async def _ask(self, route: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._gate:
                answer = await self._http.post(route, json=body)
        except httpx.HTTPError as exc:
            raise SarvamError(f"Can't reach the translation service ({type(exc).__name__}).") from exc
        if answer.status_code >= 400:
            raise SarvamError(_message(answer))
        return answer.json()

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
            said = (f"Spelled in English letters; on the bill, in {language}: {printed}" if name
                    else f"Translated from {language}; on the bill: {printed}")
            notes[f] = f"{notes[f]} {said}" if notes.get(f) else said
        if lines:
            said = "Item lines translated; on the bill: " + " | ".join(lines)
            notes["Description"] = f"{notes['Description']} {said}" if notes.get("Description") else said
            found = [i["levels"]["Description"] for i in row["items"] if i["values"]["Description"]]
            levels["Description"] = min(found, key=lambda level: SCORE.get(level, 0))  # as `checks.finish` does
        row["confidence"] = score(row)
        return problem

    async def close(self) -> None:
        await self._http.aclose()


def _result(data: dict[str, Any], field: str) -> str:
    text = str(data.get(field) or "").strip()
    if not text:
        raise SarvamError("The translation came back empty.")
    return text


def _message(answer: httpx.Response) -> str:
    try:
        error = answer.json().get("error")
    except ValueError:
        error = None
    message = error.get("message") if isinstance(error, dict) else error
    return f"Translation failed: {message or f'HTTP {answer.status_code}'}"[:300]
