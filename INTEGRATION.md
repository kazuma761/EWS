# Use the Invoice API from your app

Send bills (PDF, Word `.docx`, photos), get back each bill's fields and line items as JSON, or a finished Excel or CSV
sheet. Every example below was run against the service as it is.

## The basics

| | |
|---|---|
| **Address** | `http://<server>:8200`. Every route, with a "Try it out" button: `http://<server>:8200/docs` |
| **Key** | send the service's key (`INVOICE_API_KEY` in its `.env`) as the `X-API-Key` header, or as `Authorization: Bearer <key>` |
| **Files** | PDF, `.docx`, JPG, PNG, WEBP, BMP, TIFF. Up to 200 files a call, 400 MB together. By default 25 MB a file, and 40 pages of a file are read |
| **Time** | a page takes a few seconds. For more than a few files, use a job (below) and show progress |
| **Errors** | JSON: `{"detail": "what went wrong"}`. See [Errors](#errors) |

**Call it from your app's server, not from a browser.** The key must not reach your users' browsers, and the service
does not answer web pages from other addresses (it sends no CORS headers).

## Two ways to read bills

1. **One call**: `POST /api/v1/invoices/read` waits until every file is read. Good for one or a few files.
2. **A job**: `POST /api/v1/jobs` answers at once with a job id; ask `GET /api/v1/jobs/{id}` every 2 seconds until
   `state` is `done`. Good for batches, and to show progress. `DELETE /api/v1/jobs/{id}` stops it;
   `DELETE /api/v1/jobs/{id}/files/{n}` stops one file (its place in the list, from 0) and the others go on.
   A finished job is kept for 30 minutes.

Both take the files as `multipart/form-data`, each in a field called `files`.

### curl

```bash
# one call: JSON back
curl -H "X-API-Key: $INVOICE_API_KEY" -F files=@bill1.pdf "$INVOICE_API/api/v1/invoices/read"

# one call: the finished Excel file back (format=csv for CSV)
curl -H "X-API-Key: $INVOICE_API_KEY" -F files=@bill1.pdf -F format=xlsx -o bills.xlsx "$INVOICE_API/api/v1/invoices/read"

# a job: start it, then ask how far it is
curl -H "X-API-Key: $INVOICE_API_KEY" -F files=@bill1.pdf "$INVOICE_API/api/v1/jobs"
curl -H "X-API-Key: $INVOICE_API_KEY" "$INVOICE_API/api/v1/jobs/<id>"
```

### Python

Uses [httpx](https://www.python-httpx.org/) (`pip install httpx`). With `requests` the calls are the same, but its
`raise_for_status()` returns nothing: call it on its own line.

```python
import os
import time
from pathlib import Path

import httpx

API = os.environ.get("INVOICE_API", "http://127.0.0.1:8200")
api = httpx.Client(base_url=API, headers={"X-API-Key": os.environ["INVOICE_API_KEY"]}, timeout=60)


def read_bills(paths):
    """Bills in, the files' results out. Waits for the job, and waits again while the model server is down."""
    files = [("files", (Path(p).name, Path(p).read_bytes())) for p in paths]
    for _ in range(20):  # up to 10 minutes while the model server is down (503): /health says why
        answer = api.post("/api/v1/jobs", files=files)
        if answer.status_code != 503:
            break
        time.sleep(30)
    answer.raise_for_status()
    job = answer.json()
    while job["state"] != "done":
        time.sleep(2)
        job = api.get(f"/api/v1/jobs/{job['id']}").raise_for_status().json()
    return job["files"]


files = read_bills(["bill1.pdf"])
for file in files:
    if file["state"] in ("error", "removed"):
        print(file["file"], "not read:", file["message"])
        continue
    for bill in file["rows"]:
        v = bill["values"]
        check = [field for field, level in bill["levels"].items() if level == "check"]
        print(file["file"], v["InvoiceId"], v["InvoiceDate"], v["VendorName"], v["InvoiceTotal"],
              f"confidence {bill['confidence']:.0%}", "check:", check or "nothing")
        for item in bill["items"]:
            print("   ", item["values"]["Description"], item["values"]["Qty"], item["values"]["UnitAmount"])

# the same bills as an Excel sheet, with a sheet listing what to check
bills = [bill for file in files for bill in file["rows"]]
sheet = api.post("/api/v1/export", json={"rows": bills, "format": "xlsx", "checks": True}).raise_for_status()
Path("bills.xlsx").write_bytes(sheet.content)
```

### JavaScript (Node 18 or newer)

```js
import { readFile, writeFile } from "node:fs/promises";
import { basename } from "node:path";

const API = process.env.INVOICE_API ?? "http://127.0.0.1:8200";
const headers = { "X-API-Key": process.env.INVOICE_API_KEY };
const wait = (ms) => new Promise((done) => setTimeout(done, ms));

async function call(path, options = {}) {
  const answer = await fetch(API + path, { ...options, headers: { ...headers, ...options.headers } });
  if (!answer.ok) throw new Error(`${answer.status}: ${JSON.stringify((await answer.json()).detail)}`);
  return answer;
}

async function readBills(paths) {
  const form = new FormData();
  for (const path of paths) form.append("files", new Blob([await readFile(path)]), basename(path));
  let job = await (await call("/api/v1/jobs", { method: "POST", body: form })).json();
  while (job.state !== "done") {
    await wait(2000);
    job = await (await call(`/api/v1/jobs/${job.id}`)).json();
  }
  return job.files;
}

const files = await readBills(["bill1.pdf"]);
for (const file of files) {
  if (file.state === "error" || file.state === "removed") { console.log(file.file, "not read:", file.message); continue; }
  for (const bill of file.rows) {
    const check = Object.keys(bill.levels).filter((field) => bill.levels[field] === "check");
    console.log(file.file, bill.values.InvoiceId, bill.values.VendorName, bill.values.InvoiceTotal, "check:", check);
  }
}

const bills = files.flatMap((file) => file.rows);
const sheet = await call("/api/v1/export", {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ rows: bills, format: "xlsx", checks: true }),
});
await writeFile("bills.xlsx", Buffer.from(await sheet.arrayBuffer()));
```

## What comes back

A job (`POST /api/v1/jobs` answers `202`, then `GET /api/v1/jobs/{id}`):

```json
{"id": "GOEuKho1cTJk4n5q", "state": "done", "seconds": 7.4,
 "files": [{"file": "bill1.pdf", "state": "done", "message": "", "done": 1, "pages": 1, "notices": [], "seconds": 7.1,
            "rows": [ ...one entry for each bill in the file... ]}]}
```

`POST /api/v1/invoices/read` answers `{"files": [...]}`, the same `files` list.

| Job `state` | |
|---|---|
| `reading` | still reading |
| `done` | every file is finished |

| File `state` | | What to do |
|---|---|---|
| `waiting`, `reading` | `done` of `pages` pages read so far | wait |
| `done` | read | use `rows` |
| `partial` | read, but something was left out | use `rows`, and show `notices` |
| `error` | not read | show `message` (wrong file type, password, damaged file...) |
| `removed` | stopped by `DELETE .../files/{n}` | nothing |

One file can hold several bills (a claim with three receipts), so `rows` is a list. Each bill:

```json
{"file": "bill1.pdf", "pages": [1], "kind": "invoice", "confidence": 1.0,
 "values": {"InvoiceId": "INV-101", "InvoiceDate": "12-Sep-2026", "DueDate": "", "InvoiceTotal": "2950.00",
            "VendorName": "Kaveri Office Supplies", "VendorGST": "29ABCDE1234F1ZW",
            "CustomerName": "Nilgiri Software Pvt Ltd", "CustomerGST": "29PQRSX6789K1ZO", "...": "..."},
 "levels": {"InvoiceId": "ok", "InvoiceDate": "ok", "DueDate": "empty", "InvoiceTotal": "ok", "...": "..."},
 "notes": {},
 "items": [{"values": {"Description": "Laptop stand", "Qty": "2 Nos", "UnitPrice": "1000.00", "UnitAmount": "2000.00",
                       "HSNSAC": "8473"},
            "levels": {"Description": "ok", "Qty": "ok", "UnitPrice": "ok", "UnitAmount": "ok", "HSNSAC": "ok"}}],
 "authenticity": {"status": "Original", "reasons": ["No sign of a change was found."]},
 "sha256": "f5036ab4..."}
```

- **`values`**: every field as text, `""` when it is not on the bill. Dates are written as `31-Mar-2026`, amounts with
  two decimals. The field names are the sheet's columns (`GET /api/v1/config` lists them).
- **`levels`**, for each field: `ok` confirmed (found in the file's text, a GSTIN whose check digit is right, sums that
  add up), `read` read from a picture with nothing to confirm it, **`check`** a check failed or the model could not
  read it clearly: **show these to a person**, `empty` not on the bill.
- **`notes`**: why a field is marked, or the text as printed when it was translated.
- **`confidence`**: 0 to 1, the weighted score of the levels. A score from checks, not a probability.
- **`kind`**: `invoice`, `receipt` or `payment`. **`authenticity.status`**: `Original (verified)`, `Original`,
  `Check`, `Edited`, `Generated` or `Duplicate`, with the `reasons`.
- **`sha256`** of the file: the same bill sent twice has the same one.

## Excel or CSV from the rows

`POST /api/v1/export` takes the bills (`rows`, as they came back, corrected or not) and answers with the file:

| Field | |
|---|---|
| `rows` | the bills, up to 5000 |
| `format` | `xlsx` (default) or `csv` |
| `template` | the name of a template saved on the page ("Choose columns", "Use my Excel template") |
| `checks` | xlsx: a sheet listing what to check, and why |
| `summary` | xlsx: a sheet with one row for each bill |
| `totals` | xlsx: a last row adding up the amounts |
| `repeat_details`, `repeat_totals` | the bill's number, date, seller and buyer, or its totals, on every item row |

## Errors

| Answer | Means | What your app should do |
|---|---|---|
| `200`, a file with `state: "error"` | that file could not be read; `message` says why | show it; the other files are fine |
| `401` | no key, or the wrong one | check the key |
| `404` on a job | it was stopped, or finished more than 30 minutes ago | start it again |
| `413` | more than 200 files, a file over 25 MB, or more than 400 MB together | send fewer or smaller files |
| `422` | the request is wrong: no files, an unknown `template`, a wrong field; or no bill found for an xlsx/csv answer | fix the request; `detail` says what |
| `502` | the model answered with an error | try once more; then look at `/health` |
| `503` | the model server cannot be reached | wait 30 s and try again; `GET /health` says why |

**Is it up?** `GET /health` needs no key: `{"ok": true, "model": "ready"}` when bills can be read; otherwise `ok` is
false and `model` says why. No answer at all: the service itself is down.
