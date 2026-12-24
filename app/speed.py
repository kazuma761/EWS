"""Reads the same bills the new way and the old way on the same model server, and compares time and values.

    .venv/bin/python -m app.speed bill1.pdf bill2.jpg ...
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from .errors import InvoiceError
from .jobs import new_files, read_all
from .llama import Llama
from .pipeline import InvoicePipeline
from .settings import ROOT, load


def values(row: dict) -> dict[str, str]:
    found = dict(row["values"])
    for n, item in enumerate(row["items"], 1):
        found.update({f"item {n} {field}": value for field, value in item["values"].items()})
    return {field: value for field, value in found.items() if value}


async def timed(settings, paths: list[Path], old: bool) -> tuple[float, list[dict]]:
    slots = 1 if old else settings.parallel
    llama = Llama(settings.model_url, settings.model_name, settings.model_key, slots, settings.context, one_line=not old)
    await llama.models()
    files = new_files([p.name for p in paths])
    started = time.monotonic()
    await read_all(InvoicePipeline(llama, settings), files, [p.read_bytes() for p in paths])
    took = time.monotonic() - started
    await llama.close()
    return took, files


async def main(paths: list[Path]) -> None:
    web_app = ROOT.parent / "backend" / ".env"
    if not os.environ.get("LLAMACPP_API_KEY") and web_app.exists():
        for line in web_app.read_text(encoding="utf-8").splitlines():
            if line.startswith("LLAMACPP_API_KEY="):
                os.environ["LLAMACPP_API_KEY"] = line.split("=", 1)[1]
    settings = load()
    new, new_files_ = await timed(settings, paths, old=False)  # first, so that what the server remembers helps the old way
    pages = sum(f["pages"] for f in new_files_)
    print(f"New way: {new:6.1f} s for {len(paths)} files, {pages} pages")
    old, old_files = await timed(settings, paths, old=True)
    print(f"Old way: {old:6.1f} s, one page after another")
    for a, b in zip(old_files, new_files_):
        if a["state"] == "error" or b["state"] == "error" or len(a["rows"]) != len(b["rows"]):
            print(f"{a['file']}: old {a['state']}, {len(a['rows'])} bills {a['message']} | new {b['state']}, {len(b['rows'])} bills {b['message']}")
            continue
        for x, y in zip(a["rows"], b["rows"]):
            x, y = values(x), values(y)
            for field in dict.fromkeys([*x, *y]):
                if x.get(field) != y.get(field):
                    print(f"{a['file']}: {field}: old {x.get(field, '')!r} | new {y.get(field, '')!r}")


if __name__ == "__main__":
    chosen = [Path(p) for p in sys.argv[1:]]
    if not chosen or not all(p.is_file() for p in chosen):
        sys.exit(__doc__)
    try:
        asyncio.run(main(chosen))
    except InvoiceError as exc:
        sys.exit(str(exc))
