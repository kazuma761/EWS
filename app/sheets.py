"""What goes into the sheet: which columns, in which order, under which names, for which bills -
or the company's own Excel template, filled in. The writing itself is `engine/export.py`, as before."""

from __future__ import annotations

import difflib
import io
import json
import re
from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .authenticity import CHECK, DUPLICATE, EDITED, GENERATED
from .engine import export
from .engine.checks import COLUMNS, ITEM_FIELDS, parse_amount
from .engine.export import Options, to_csv, to_xlsx
from .errors import InvoiceError
from .settings import Settings

export.WIDTHS.update({"Authenticity": 18, "AuthenticityReason": 60, "OurGSTIN": 19, "GSTMatch": 14, "SerialNo": 7, "Pages": 9})

# The sheet as it always was, plus Authenticity. Confidence stays last.
STANDARD = (*COLUMNS[:-1], ("Authenticity", "Authenticity"), COLUMNS[-1])
EXTRA = (
    ("Authenticity Reason", "AuthenticityReason"), ("Our GSTIN", "OurGSTIN"), ("Our GSTIN on bill", "GSTMatch"),
    ("Sl. No.", "SerialNo"), ("Pages", "Pages"),
)
FIELDS = (*STANDARD, *EXTRA)  # everything a column can hold, with its usual heading
KEYS = {key for _, key in FIELDS}
SUSPECT = (CHECK, EDITED, GENERATED, DUPLICATE)

# Headings people use, for matching the columns of an uploaded template.
_NAMES = {
    "file": "invoice file name|file name|file|attachment",
    "InvoiceId": "invoiceid|invoice id|invoice no|invoice number|inv no|bill no|bill number|document no|invoice",
    "InvoiceDate": "invoice date|bill date|date|dated|document date|inv date",
    "DueDate": "duedate|due date|payment due date",
    "InvoiceTotal": "invoicetotal|invoice total|total|total amount|grand total|bill amount|invoice amount|invoice value|net amount|gross amount|amount|total invoice value|claim amount",
    "VendorName": "vendorname|vendor name|vendor|supplier|supplier name|party name|party|seller|seller name|merchant|name of supplier",
    "VendorAddress": "vendoraddress|vendor address|supplier address|party address",
    "VendorAddressRecipient": "vendoraddressrecipient|vendor address recipient",
    "VendorGST": "vendorgst|vendor gst|vendor gstin|supplier gstin|supplier gst no|gstin of supplier|party gstin|seller gstin|gstin|gst no|gst number|gstin uin",
    "CustomerName": "customername|customer name|customer|buyer|buyer name|bill to|recipient name",
    "CustomerId": "customerid|customer id|customer code|client code",
    "CustomerGST": "customergst|customer gst|customer gstin|buyer gstin|recipient gstin|gstin on bill",
    "BillingAddress": "billingaddress|billing address|buyer address|customer address",
    "BillingAddressRecipient": "billingaddressrecipient|billing address recipient",
    "Description": "description|particulars|item|items|narration|item description|details|expense details",
    "Qty": "qty|quantity|nos", "UnitPrice": "unitprice|unit price|rate|price", "UnitAmount": "unitamount|unit amount|line amount|item amount",
    "Discount": "discount", "TaxableValue": "taxablevalue|taxable value|taxable amount|basic amount|base amount|sub total|amount before tax",
    "CGSTAmount": "cgstamount|cgst amount|cgst", "SGSTAmount": "sgstamount|sgst amount|sgst|sgst utgst", "IGSTAmount": "igstamount|igst amount|igst",
    "TotalTaxAmount": "totaltaxamount|total tax amount|total tax|gst amount|tax amount|total gst|gst",
    "HSNSAC": "hsnsac|hsn sac|hsn|sac|hsn code|sac code|hsn sac code", "Currency": "currency", "kind": "documenttype|document type|bill type",
    "confidence": "confidence", "Authenticity": "authenticity|original or generated|genuine|bill status",
    "AuthenticityReason": "authenticity reason|reason|remarks|remark", "OurGSTIN": "our gstin|our gst|our gst no|company gstin|company gst|company gst no",
    "GSTMatch": "our gstin on bill|gst match|gstin match|gst matched", "SerialNo": "sl no|s no|sr no|serial no|sno|slno|no", "Pages": "pages|page",
}
_BY_NAME = {re.sub(r"[^a-z0-9]", "", name): key for key, names in _NAMES.items() for name in names.split("|")}


def match_field(heading: Any) -> str:
    """"Supplier GST No." -> "VendorGST"; "" when nothing fits."""
    plain = re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)|₹|\b(inr|rs)\b", "", str(heading or "").lower()))
    if not plain:
        return ""
    if plain in _BY_NAME:
        return _BY_NAME[plain]
    near = difflib.get_close_matches(plain, _BY_NAME, 1, 0.86)
    return _BY_NAME[near[0]] if near and len(plain) > 4 else ""


@dataclass
class Layout:
    """A saved export: `columns` are {"title", "field"} or {"title", "value"} (the same text for every bill)."""
    name: str
    columns: list[dict[str, str]]
    rows: str = "lines"  # "lines": one row for each line of a bill; "bills": one row for each bill
    only: list[str] = field(default_factory=list)  # Authenticity values to keep; empty: all
    sheet: str = ""  # of the uploaded workbook, when there is one
    header_row: int = 0

    def check(self) -> None:
        if not self.columns:
            raise InvoiceError("Choose at least one column.")
        for column in self.columns:
            if column.get("column") and not column.get("field"):
                continue  # a column of an uploaded workbook that is left to its owner
            if "value" not in column and column.get("field") not in KEYS:
                raise InvoiceError(f"There is no field called {column.get('field')!r}.")
        if self.rows not in ("lines", "bills"):
            raise InvoiceError('`rows` is "lines" or "bills".')


def gst_match(row: dict[str, Any], settings: Settings) -> str:
    written = (row["values"].get("CustomerGST") or "").upper()
    return "Not on bill" if not written else "Yes" if written in settings.gstins else "No"


def _with_extras(rows: list[dict[str, Any]], layout: Layout, settings: Settings) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        verdict = row.get("authenticity") or {}
        if layout.only and verdict.get("status") not in layout.only:
            continue
        row = deepcopy(row)
        row["values"].update({
            "Authenticity": verdict.get("status") or "", "AuthenticityReason": " ".join(verdict.get("reasons") or []),
            "OurGSTIN": settings.gstins[0] if settings.gstins else "", "GSTMatch": gst_match(row, settings),
            "SerialNo": len(out) + 1, "Pages": ", ".join(map(str, row.get("pages") or [])),
            **{f"fixed:{n}": column["value"] for n, column in enumerate(layout.columns) if "value" in column},
        })
        if row["values"]["CustomerGST"] and row["values"]["GSTMatch"] == "Yes":
            row["values"]["OurGSTIN"] = row["values"]["CustomerGST"].upper()  # the one of our numbers this bill was made out to
        if layout.rows == "bills":
            row["items"] = [_one_line(row.get("items") or [])]
        if verdict.get("status") in SUSPECT:
            row["levels"]["Authenticity"] = "check"  # shaded, like any value that needs a look
        out.append(row)
    return out


def _one_line(items: list[dict[str, Any]]) -> dict[str, Any]:
    """The lines of a bill as one: what was bought, the codes, and the sum. A price or quantity only if there is one line."""
    real = [i for i in items if any((i.get("values") or {}).values())]
    if len(real) < 2:
        return real[0] if real else {"values": {}, "levels": {}}
    joined = lambda f: "; ".join(dict.fromkeys(v for i in real if (v := i["values"].get(f))))
    amounts = [parse_amount(i["values"].get("UnitAmount") or "") for i in real]
    values = {"Description": joined("Description"), "HSNSAC": joined("HSNSAC"),
              "UnitAmount": f"{sum(amounts):.2f}" if all(a is not None for a in amounts) else ""}
    return {"values": {f: values.get(f, "") for f in ITEM_FIELDS}, "levels": {}}


def make(rows: list[dict[str, Any]], layout: Layout | None, settings: Settings, kind: str = "xlsx",
         options: Options = Options(), workbook: bytes | None = None) -> bytes:
    layout = layout or Layout("", [{"title": title, "field": key} for title, key in STANDARD])
    layout.check()
    columns = [(c.get("title") or c.get("field") or "", f"fixed:{n}" if "value" in c else c.get("field", "")) for n, c in enumerate(layout.columns)]
    rows = _with_extras(rows, layout, settings)
    if not rows:
        raise InvoiceError("No bill is left to export: every one was filtered out.")
    if kind == "csv":
        return to_csv(rows, options, columns)
    if not workbook:
        return to_xlsx(rows, settings.date_format, options, columns)
    plain = Options(options.repeat_details, options.repeat_totals)  # a template has its own total and its own sheets
    return _into_workbook(workbook, to_xlsx(rows, settings.date_format, plain, columns), layout, rows, settings)


# ── The company's own workbook ───────────────────────────────────────────────

def _open(data: bytes):
    from openpyxl import load_workbook

    try:
        return load_workbook(io.BytesIO(data))
    except Exception as exc:
        raise InvoiceError("The template could not be opened. It must be an Excel .xlsx file.") from exc


def read_template(name: str, data: bytes) -> Layout:
    """Finds the row of headings in an uploaded workbook and matches each to a field."""
    best: tuple[int, Any, int] = (0, None, 0)
    book = _open(data)
    for sheet in book.worksheets:
        for number, cells in enumerate(sheet.iter_rows(min_row=1, max_row=40, values_only=True), 1):
            hits = len({f for c in cells if isinstance(c, str) and "{{" not in c and (f := match_field(c))})
            if hits > best[0]:
                best = (hits, sheet, number)
    hits, sheet, number = best
    if hits < 2:
        raise InvoiceError("No row of column headings was recognised in the template. Give the columns names such as Invoice No, Date, Vendor, GSTIN, Total.")
    columns = [{"title": str(cell.value).strip(), "field": match_field(cell.value), "column": cell.column_letter}
               for cell in sheet[number] if cell.value not in (None, "")]
    return Layout(name, columns, "lines" if any(c["field"] in ITEM_FIELDS for c in columns) else "bills", [], sheet.title, number)


def _into_workbook(template: bytes, made: bytes, layout: Layout, rows: list[dict[str, Any]], settings: Settings) -> bytes:
    """The rows under the template's own headings, in the look of its first empty row. All else stays as it is."""
    from openpyxl.formula.translate import Translator

    book, source = _open(template), _open(made).worksheets[0]
    if layout.sheet not in book.sheetnames:
        raise InvoiceError(f"The template has no sheet called {layout.sheet!r} any more.")
    sheet = book[layout.sheet]
    ours = {c["column"] for c in layout.columns if c.get("field")}

    def free(number: int) -> bool:  # nothing of ours is in it; a formula beside our columns is copied down
        return all(c.value in (None, "") or (c.column_letter not in ours and str(c.value).startswith("=")) for c in sheet[number])

    start, lines = layout.header_row + 1, source.max_row - 1
    while start <= sheet.max_row and not free(start):
        start += 1
    end = start
    while end < start + lines and (end > sheet.max_row or free(end)):
        end += 1
    if end < start + lines:  # a total or a signature is in the way
        _make_room(book, sheet, start, start + lines - max(end, start + 1))
    model = [(c.column_letter, copy(c._style), c.value) for c in sheet[start]]
    for offset in range(lines):
        number = start + offset
        for letter, style, value in model if offset else []:
            cell = sheet[f"{letter}{number}"]
            cell._style = copy(style)
            if isinstance(value, str) and value.startswith("="):
                cell.value = Translator(value, f"{letter}{start}").translate_formula(f"{letter}{number}")
        for index, column in enumerate(layout.columns, 1):
            found = source.cell(offset + 2, index)
            if not column.get("field") or found.value is None:
                continue
            cell = sheet[f"{column['column']}{number}"]
            cell.value = found.value
            if found.data_type == "s":
                cell.data_type = "s"  # text stays text, never a formula
            if cell.number_format == "General":
                cell.number_format = found.number_format
    totals = [parse_amount(r["values"].get("InvoiceTotal") or "") or 0.0 for r in rows]
    marks = {"OurGSTIN": settings.gstins[0] if settings.gstins else "", "CompanyName": settings.company_name,
             "Date": date.today().strftime(settings.date_format), "Bills": str(len(rows)), "Total": f"{sum(totals):,.2f}"}
    for line in sheet.iter_rows():
        for cell in line:
            if isinstance(cell.value, str) and "{{" in cell.value:
                cell.value = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: marks.get(m.group(1), m.group(0)), cell.value)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


_REFERENCE = re.compile(r"((?:'[^']+'|[A-Za-z_][\w.]*)!)?(\$?[A-Z]{1,3}\$?)(\d+)(?::(\$?[A-Z]{1,3}\$?)(\d+))?(?![\w(])")


def _make_room(book, sheet, start: int, count: int) -> None:
    """New rows under `start`, as Excel would insert them: openpyxl moves the cells but not what points at them.
    SUM(E5:E5) becomes SUM(E5:E9), and merged cells and row heights go down with their rows."""
    def moved(match: re.Match, home: bool) -> str:
        where, first, low, last, high = match.groups()
        target = (where or "")[:-1].strip("'")
        if target != sheet.title if where else not home:
            return match.group(0)
        top = int(low) + (count if int(low) > start else 0)
        if not last:
            return f"{where or ''}{first}{top}"
        return f"{where or ''}{first}{top}:{last}{int(high) + (count if int(high) >= start else 0)}"

    merged = [str(m) for m in sheet.merged_cells.ranges]
    for area in merged:
        sheet.unmerge_cells(area)
    heights = {n: d.height for n, d in sheet.row_dimensions.items() if d.height}
    sheet.insert_rows(start + 1, count)
    for area in merged:
        low, high = (int(n) for n in re.findall(r"\d+", area)) if ":" in area else (0, 0)
        shift = count if low > start else 0
        sheet.merge_cells(re.sub(r"\d+", lambda m: str(int(m.group(0)) + shift), area))
    for number, height in heights.items():
        if number > start:
            sheet.row_dimensions[number].height = None
    for number, height in heights.items():
        if number > start:
            sheet.row_dimensions[number + count].height = height
    for other in book.worksheets:
        for line in other.iter_rows():
            for cell in line:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    cell.value = _REFERENCE.sub(lambda m: moved(m, other is sheet), cell.value)


# ── Saved layouts ────────────────────────────────────────────────────────────

class Library:
    """data/templates/<name>.json, and <name>.xlsx beside it when it came from a workbook."""

    def __init__(self, folder: Path):
        self.folder = folder

    def _file(self, name: str) -> Path:
        if not re.fullmatch(r"[\w][\w .()&-]{0,59}", name or "") or ".." in name:
            raise InvoiceError("A template name has letters, digits, spaces and - . ( ) &, at most 60.")
        return self.folder / f"{name}.json"

    def names(self) -> list[str]:
        return sorted(f.stem for f in self.folder.glob("*.json")) if self.folder.exists() else []

    def get(self, name: str) -> tuple[Layout, bytes | None]:
        file = self._file(name)
        if not file.exists():
            raise InvoiceError(f"There is no template called {name!r}.")
        book = self.folder / f"{name}.xlsx"
        return Layout(**json.loads(file.read_text(encoding="utf-8"))), book.read_bytes() if book.exists() else None

    def save(self, layout: Layout, workbook: bytes | None = None) -> None:
        layout.check()
        file, book = self._file(layout.name), self.folder / f"{layout.name}.xlsx"
        self.folder.mkdir(parents=True, exist_ok=True)
        if workbook:
            book.write_bytes(workbook)
        elif book.exists() and all(c.get("column") for c in layout.columns):  # the matching of an uploaded one was changed
            old, _ = self.get(layout.name)
            layout.sheet, layout.header_row = old.sheet, old.header_row
        else:
            book.unlink(missing_ok=True)
        file.write_text(json.dumps(layout.__dict__, ensure_ascii=False, indent=1), encoding="utf-8")

    def delete(self, name: str) -> None:
        self._file(name).unlink(missing_ok=True)
        (self.folder / f"{name}.xlsx").unlink(missing_ok=True)
