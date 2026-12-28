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

Bills are read in memory and forgotten. Only templates are written to disk (data/templates).
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as AnyHTTPException

from . import authenticity, sheets
from .engine.checks import AMOUNTS, EXPECTED, ITEM_FIELDS, MISSING, ROUND_OFF, SCORE, WEIGHT
from .engine.export import Options
from .engine.reader import ACCEPTED
from .errors import InvoiceError, ModelError, ModelUnavailable
from .jobs import Jobs, new_files, read_all
from .llama import Llama
from .pipeline import InvoicePipeline
from .request_log import RequestLog
from .sarvam import Sarvam
from .settings import Settings, key_matches, load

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
    app.add_middleware(RequestLog)

    keys = {**settings.caller_keys, **({"shared key": settings.api_key} if settings.api_key else {})}

    def allowed(request: Request) -> None:
        if not keys:
            return
        names = [name for name, key in keys.items() if key_matches(request.headers, key)]
        sent = "x-api-key" in request.headers or "authorization" in request.headers
        request.state.who = names[0] if names else "wrong key" if sent else "no key"  # for the log
        if not names:
            raise HTTPException(401, "An API key is needed: send it as the X-API-Key header.")

    def caller(request: Request) -> dict[str, str]:  # joins the log's line of a batch to the call that sent it
        return {"id": request.state.id, "who": getattr(request.state, "who", "-")}

    @app.exception_handler(RequestValidationError)
    async def malformed(request: Request, exc: RequestValidationError) -> Response:
        request.state.error = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())[:300]
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(AnyHTTPException)  # also the 404 of an address that does not exist
    async def refused(request: Request, exc: AnyHTTPException) -> Response:
        request.state.error = str(exc.detail)[:300]
        return await http_exception_handler(request, exc)

    @app.exception_handler(InvoiceError)
    async def told(request: Request, exc: InvoiceError) -> JSONResponse:
        request.state.error = str(exc)[:300]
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
    async def health() -> Any:
        """200 when bills can be read. 503 when the model does not answer, with the reason and what to do."""
        try:
            names = await llama.models()
            return {"ok": True, "model": "ready", "names": names}
        except ModelUnavailable as exc:
            fix = ("Start the model server: in ollama-webui run llamacpp/server/start.sh (or here ./start.sh --own). "
                   "Bills are refused until it answers; nothing needs a restart here.")
            return JSONResponse({"ok": False, "model": str(exc), "fix": fix}, status_code=503)
        except InvoiceError as exc:
            fix = ("The model server answered with an error. If it is about a key, put the web app's LLAMACPP_API_KEY "
                   "in .env and start this service again (./stop.sh && ./start.sh).")
            return JSONResponse({"ok": False, "model": str(exc), "fix": fix}, status_code=503)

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
        request: Request,
        files: Annotated[list[UploadFile], File(description="PDF, JPG, PNG, WebP, DOCX ...; one or many")],
        format: Annotated[Literal["json", "xlsx", "csv"], Form()] = "json",
        template: Annotated[str, Form(description="For xlsx and csv: the name of a saved template")] = "",
    ):
        """Waits until every file is read. For a large batch use /jobs, which answers at once."""
        if template:
            library.get(template)  # a wrong name is said now, not after the reading
        names, data = await take(files)
        out = new_files(names)
        await read_all(pipeline, out, data, log=caller(request))
        rows = [row for file in out for row in file["rows"]]
        if format == "json":
            return {"files": out}
        if not rows:
            raise InvoiceError(next((f"{f['file']}: {f['message'] or ' '.join(f['notices'])}" for f in out if f["message"] or f["notices"]), "No bill was found."))
        return await asyncio.to_thread(sheet, rows, format, template, None, Options(checks=True))

    @app.post("/api/v1/jobs", status_code=202, dependencies=guard, tags=["read"])
    async def start(request: Request, files: Annotated[list[UploadFile], File()]) -> dict[str, Any]:
        names, data = await take(files)
        return jobs.start(names, data, caller(request)).view()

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
