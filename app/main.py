"""The invoice API. Try it at /docs; the page at / uses nothing but these routes.

  GET    /health                     is the service up, does the model answer
  GET    /api/v1/config              file types, columns, our GSTINs, how Confidence is worked out
  POST   /api/v1/invoices/read       files in -> JSON, or the finished xlsx/csv at once
  POST   /api/v1/jobs                files in -> a job id; they are read in the background
  GET    /api/v1/jobs/{id}           how far it is, and the bills read so far
  DELETE /api/v1/jobs/{id}           stop it
  DELETE /api/v1/jobs/{id}/files/{n} stop reading one of its files; the others go on
  POST   /api/v1/compare             looks for the same bill twice in a list of rows
  POST   /api/v1/export              rows in -> xlsx or csv, by a saved or a given layout
  GET    /api/v1/templates           saved layouts;  PUT / DELETE /api/v1/templates/{name}
  POST   /api/v1/templates/upload    your own .xlsx as a layout
  POST   /api/v1/translate           text in an Indian language -> English (Sarvam; 22 languages)

Bills are read in memory and forgotten. Only templates are written to disk (data/templates).
"""

from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from . import authenticity, sheets
from .engine.checks import AMOUNTS, EXPECTED, ITEM_FIELDS, MISSING, ROUND_OFF, SCORE, WEIGHT
from .engine.export import Options
from .engine.reader import ACCEPTED
from .errors import InvoiceError, ModelError, ModelUnavailable
from .jobs import Jobs, new_files, read_all
from .llama import Llama
from .pipeline import InvoicePipeline
from .sarvam import DETECTED, INDIAN_LANGUAGES, REGIONAL, LANGUAGES, Sarvam, SarvamError
from .settings import Settings, load

MEDIA = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv; charset=utf-8"}
MAX_FILES, MAX_BATCH_MB = 200, 400
PAGE = Path(__file__).parent / "static" / "index.html"


class Line(BaseModel):
    values: dict[str, str] = Field(default_factory=dict)
    levels: dict[str, str] = Field(default_factory=dict)


class Row(BaseModel):
    """One bill, as /read and /jobs return it."""
    file: str = ""
    pages: list[int] = Field(default_factory=list)
    kind: str = ""
    values: dict[str, str] = Field(default_factory=dict)
    levels: dict[str, str] = Field(default_factory=dict)
    notes: dict[str, str] = Field(default_factory=dict)
    confidence: float | None = None
    items: list[Line] = Field(default_factory=list, max_length=500)
    authenticity: dict[str, Any] = Field(default_factory=lambda: {"status": "", "reasons": []})
    sha256: str = ""


class LayoutIn(BaseModel):
    columns: list[dict[str, str]] = Field(max_length=200, description='In the order of the sheet: {"title": "Bill No", "field": "InvoiceId"} or, for a fixed text, {"title": "Branch", "value": "Bengaluru"}')
    rows: Literal["lines", "bills"] = Field("lines", description="A row for each line of a bill, or one for each bill")
    only: list[str] = Field(default_factory=list, description="Keep only bills with one of these Authenticity values; empty: all")


class TranslateIn(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=50, description="Up to 50 texts. The same text twice is translated once.")
    source: str = Field("auto", description='The language they are in (hi-IN, ta-IN, ...), or "auto" to detect it. "auto" '
                        'knows Hindi, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil and Telugu.')
    mode: Literal["translate", "spell"] = Field("translate", description='"spell": write a name in English letters instead '
                                                 'of translating its meaning. Only the 10 languages "auto" knows.')


class ExportRequest(BaseModel):
    rows: list[Row] = Field(max_length=5000)
    format: Literal["xlsx", "csv"] = "xlsx"
    template: str = Field("", description="The name of a saved template")
    layout: LayoutIn | None = Field(None, description="A layout given here instead of a saved one")
    checks: bool = Field(False, description="xlsx: add a sheet listing what to check and why")
    summary: bool = Field(False, description="xlsx: add a sheet with one row for each invoice")
    totals: bool = Field(False, description="xlsx: add a last row that adds up the amounts")
    repeat_details: bool = Field(False, description="Number, date, seller and buyer on every row of a bill")
    repeat_totals: bool = Field(False, description="Total and taxes on every row of a bill")


def create_app(settings: Settings | None = None, llama: Llama | None = None, sarvam: Sarvam | None = None) -> FastAPI:
    settings = settings or load()
    llama = llama or Llama(settings.model_url, settings.model_name, settings.model_key, settings.parallel, settings.context)
    sarvam = sarvam or (Sarvam(settings.sarvam_key) if settings.sarvam_key else None)
    pipeline = InvoicePipeline(llama, settings, sarvam)
    jobs, library = Jobs(pipeline), sheets.Library(settings.data_dir / "templates")

    @asynccontextmanager
    async def life(_: FastAPI):
        yield
        await llama.close()
        if sarvam:
            await sarvam.close()

    app = FastAPI(title="Invoice API", version="1.0", lifespan=life, description=__doc__)

    def allowed(request: Request) -> None:
        if not settings.api_key:
            return
        given = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
        if not secrets.compare_digest(given.encode(), settings.api_key.encode()):
            raise HTTPException(401, "An API key is needed: send it as the X-API-Key header.")

    @app.exception_handler(InvoiceError)
    async def told(_: Request, exc: InvoiceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 503 if isinstance(exc, ModelUnavailable) else 502 if isinstance(exc, ModelError) else 422)

    async def take(files: list[UploadFile]) -> tuple[list[str], list[bytes]]:
        if len(files) > MAX_FILES:
            raise HTTPException(413, f"At most {MAX_FILES} files at a time.")
        names, data = [], []
        for file in files:
            name = Path((file.filename or "file").replace("\\", "/")).name
            if file.size and file.size > settings.max_upload_mb * 1024 * 1024:
                raise HTTPException(413, f"{name} is larger than {settings.max_upload_mb} MB.")
            names.append(name)
            data.append(await file.read())
        if sum(map(len, data)) > MAX_BATCH_MB * 1024 * 1024:
            raise HTTPException(413, f"These files are more than {MAX_BATCH_MB} MB together. Send them in parts.")
        return names, data

    def sheet(rows: list[dict[str, Any]], kind: str, template: str, layout: sheets.Layout | None, options: Options) -> Response:
        workbook = None
        if template:
            layout, workbook = library.get(template)
        content = sheets.make(rows, layout, settings, kind, options, workbook)
        name = f"invoices_{datetime.now():%Y-%m-%d_%H%M}.{kind}"
        return Response(content, media_type=MEDIA[kind], headers={"Content-Disposition": f'attachment; filename="{name}"'})

    guard = [Depends(allowed)]

    @app.get("/", include_in_schema=False)
    async def page() -> FileResponse:
        return FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    @app.get("/health", tags=["service"])
    async def health() -> dict[str, Any]:
        try:
            names = await llama.models()
            return {"ok": True, "model": "ready", "names": names}
        except InvoiceError as exc:
            return {"ok": False, "model": str(exc)}

    @app.get("/api/v1/config", dependencies=guard, tags=["service"])
    async def config() -> dict[str, Any]:
        return {
            "company": settings.company_name, "gstins": settings.gstins, "accepted": list(ACCEPTED),
            "max_upload_mb": settings.max_upload_mb, "max_pages": settings.max_pages, "parallel": settings.parallel,
            "columns": [list(c) for c in sheets.STANDARD], "extra_columns": [list(c) for c in sheets.EXTRA],
            "item_fields": list(ITEM_FIELDS), "amounts": list(AMOUNTS), "statuses": list(authenticity.STATUSES),
            "scoring": {"weight": WEIGHT, "score": SCORE, "missing": MISSING, "expected": EXPECTED, "round_off": ROUND_OFF},
        }

    @app.post("/api/v1/invoices/read", dependencies=guard, tags=["read"])
    async def read(
        files: Annotated[list[UploadFile], File(description="PDF, JPG, PNG, WebP, DOCX ...; one or many")],
        format: Annotated[Literal["json", "xlsx", "csv"], Form()] = "json",
        template: Annotated[str, Form(description="For xlsx and csv: the name of a saved template")] = "",
    ):
        """Waits until every file is read. For a large batch use /jobs, which answers at once."""
        if template:
            library.get(template)  # a wrong name is said now, not after the reading
        names, data = await take(files)
        out = new_files(names)
        await read_all(pipeline, out, data)
        rows = [row for file in out for row in file["rows"]]
        if format == "json":
            return {"files": out}
        if not rows:
            raise InvoiceError(next((f"{f['file']}: {f['message'] or ' '.join(f['notices'])}" for f in out if f["message"] or f["notices"]), "No bill was found."))
        return await asyncio.to_thread(sheet, rows, format, template, None, Options(checks=True))

    @app.post("/api/v1/jobs", status_code=202, dependencies=guard, tags=["read"])
    async def start(files: Annotated[list[UploadFile], File()]) -> dict[str, Any]:
        names, data = await take(files)
        return jobs.start(names, data).view()

    @app.get("/api/v1/jobs/{job}", dependencies=guard, tags=["read"])
    async def look(job: str) -> dict[str, Any]:
        found = jobs.get(job)
        if not found:
            raise HTTPException(404, "There is no such job. It was stopped, or finished long ago.")
        return found.view()

    @app.delete("/api/v1/jobs/{job}", dependencies=guard, tags=["read"])
    async def stop(job: str) -> dict[str, bool]:
        return {"stopped": jobs.stop(job)}

    @app.delete("/api/v1/jobs/{job}/files/{index}", dependencies=guard, tags=["read"])
    async def remove_file(job: str, index: int) -> dict[str, bool]:
        """Stops reading one file of a job (its place in the list sent, from 0). The other files go on."""
        return {"removed": jobs.remove(job, index)}

    @app.post("/api/v1/compare", dependencies=guard, tags=["read"])
    async def compare(rows: list[Row]) -> list[dict[str, Any]]:
        """The Authenticity of each row, after looking for the same bill twice in the list."""
        plain = [row.model_dump() for row in rows]
        authenticity.across(plain)
        return [row["authenticity"] for row in plain]

    @app.post("/api/v1/export", dependencies=guard, tags=["export"])
    async def export(body: ExportRequest) -> Response:
        options = Options(body.repeat_details, body.repeat_totals, body.checks, body.summary, body.totals)
        layout = sheets.Layout("", **body.layout.model_dump()) if body.layout else None
        return await asyncio.to_thread(sheet, [row.model_dump() for row in body.rows], body.format, body.template, layout, options)

    @app.post("/api/v1/translate", dependencies=guard, tags=["translate"])
    async def translate(body: TranslateIn) -> dict[str, Any]:
        """Text printed in an Indian language -> English (22 languages). Each text gets its own result; one that fails has
        an `error` and does not stop the others. Only a text in an Indian script goes to the cloud translation service:
        any other comes back as it is."""
        if not sarvam:
            raise HTTPException(503, "Translation is turned off: no translation key is set on this server (see the README).")
        spell = body.mode == "spell"
        allowed = DETECTED if spell else INDIAN_LANGUAGES
        if body.source != "auto" and body.source not in allowed:
            raise HTTPException(422, f"Unknown source language {body.source!r}" + (" for spelling" if spell else "") + f". Use auto or one of: {', '.join(allowed)}.")
        limit = 2000 if body.source != "auto" and not spell else 1000  # Sarvam's own limits
        if too_long := next((n for n, text in enumerate(body.texts, 1) if len(text) > limit), None):
            hint = " Name its language as the source to send up to 2000." if limit == 1000 and not spell else ""
            raise HTTPException(422, f"Text {too_long} is longer than {limit} characters.{hint}")

        async def one(text: str) -> dict[str, str]:
            if not REGIONAL.search(text):  # English, numbers, codes: nothing to translate, so nothing is sent
                return {"english": text, "source": "", "language": "", "error": ""}
            try:
                source = body.source
                if source == "auto" and not spell:
                    source = await sarvam.detect(text)  # then sarvam-translate:v1, the more accurate model
                if source == "en-IN":
                    return {"english": text, "source": source, "language": "English", "error": ""}
                english, code = await sarvam.convert(text, source, spell)
                return {"english": english, "source": code, "language": LANGUAGES.get(code, code), "error": ""}
            except SarvamError as exc:
                return {"english": "", "source": "", "language": "", "error": str(exc)}

        unique = list(dict.fromkeys(body.texts))
        answers = dict(zip(unique, await asyncio.gather(*(one(text) for text in unique))))
        return {"mode": body.mode, "results": [{"text": text, **answers[text]} for text in body.texts]}

    @app.get("/api/v1/templates", dependencies=guard, tags=["export"])
    async def templates() -> list[dict[str, Any]]:
        out = []
        for name in library.names():
            layout, workbook = library.get(name)
            out.append({**layout.__dict__, "workbook": workbook is not None})
        return out

    @app.put("/api/v1/templates/{name}", dependencies=guard, tags=["export"])
    async def save(name: str, body: LayoutIn) -> dict[str, Any]:
        layout = sheets.Layout(name, **body.model_dump())
        library.save(layout)
        return layout.__dict__

    @app.post("/api/v1/templates/upload", dependencies=guard, tags=["export"])
    async def upload(file: Annotated[UploadFile, File()], name: Annotated[str, Form()] = "") -> dict[str, Any]:
        """Your own Excel format. Its row of headings is found and matched to the fields; what was matched is returned."""
        name = name.strip() or re.sub(r"[^\w .()&-]", "", Path(file.filename or "template").stem).strip()[:60]
        data = await file.read()
        layout = await asyncio.to_thread(sheets.read_template, name, data)
        library.save(layout, data)
        return {**layout.__dict__, "workbook": True}

    @app.delete("/api/v1/templates/{name}", dependencies=guard, tags=["export"])
    async def remove(name: str) -> dict[str, bool]:
        library.delete(name)
        return {"deleted": True}

    return app
