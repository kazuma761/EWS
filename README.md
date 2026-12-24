# Invoice API

Bills in (JPG, PNG, PDF, Word .docx), an Excel sheet out. One page to drop files on, and an API for everything it does.
The model is Gemma 4 12B on llama.cpp. Nothing leaves the machine unless you turn on Sarvam for Indian languages (below), and no bill is written to disk.

## Turn it on

```bash
cd invoice-api
```

```bash
./start.sh
```

Open http://127.0.0.1:8200. The routes are at http://127.0.0.1:8200/docs. `./stop.sh` turns it off.

The first start installs the packages into `.venv` and needs Python 3.11 or newer.

It uses the web app's running llama-server (port 8101) and its settings, so it takes no more of the GPU. The key is read
from `../backend/.env`, as the web app's own `start.sh` does; if this folder is somewhere else, copy `env.example` to
`.env` and put `LLAMACPP_API_KEY` there. If `parallel` or `ctx-size` changes in the web app's `models.ini`, change
`parallel` and `context` in `config.yaml` too.

`./start.sh --own` starts a separate model instead. It needs about 10.5 GB of free GPU memory, so not beside the web app's.
It looks at pages in twice the detail, which helps with small or blurred photos.

### Is it faster?

This reads the same bills the new way and then the old way (one page after another), on the same server, and prints both
times and every value that differs:

```bash
.venv/bin/python -m app.speed ~/bills/*.pdf
```

The port and the reading settings are in `config.yaml`. Our company name and GSTINs go in `config.local.yaml`: copy
`config.yaml` to it and fill them in. It is used instead of `config.yaml` when it exists, and git leaves it out.

## Indian languages (Sarvam)

Names, addresses and item lines printed in an Indian script (Hindi, Marathi, Bengali, Gujarati, Punjabi, Odia, Tamil,
Telugu, Kannada, Malayalam) can be put into English by Sarvam AI's cloud API. Put `SARVAM_API_KEY=<your key>` in `.env`
and start again. Without the key nothing is sent anywhere.

- **What goes to Sarvam:** only those values, one at a time. Never the picture, the page, an amount, a date, a bill
  number or a GSTIN. English values are not sent either.
- **Names** (seller, buyer, the names with the addresses) are spelled in English letters, not translated: "ಶ್ರೀ ಲಕ್ಷ್ಮಿ
  ಸ್ಟೋರ್ಸ್" becomes "Shri Lakshmi Stores". **Addresses and item lines** are translated (model `mayura:v1`, which
  detects the language itself).
- **The text as printed is kept** in the cell's note and on the "what to check" sheet. A translated value counts as
  read, not confirmed, since the English cannot be found in the file.
- Digits in an Indian script ("೨,೯೫೦") are turned into 0-9 on this machine, with or without a key.
- If Sarvam fails (no network, quota used up), the text stays as printed and the file's notices say why.

## The Authenticity column

| Value | What it means |
|---|---|
| Original (verified) | The government e-invoice QR agrees with the bill, or its digital signature is intact |
| Original | No sign of a change was found. **This is not a proof** |
| Check | Something is odd, but there can be an innocent reason. A person should look |
| Edited | The file shows it was changed, or the bill contradicts itself |
| Generated | Made in Word, a design program or an AI tool while posing as something else |
| Duplicate | The same bill is in this batch more than once |

The reasons are beside each bill on the page, on the "what to check" sheet, and can be a column of their own.
No AI decides this. It looks at: earlier versions left inside a PDF, text hidden under a white box or typed over a scan,
Acrobat's edit marks, broken signatures, the e-invoice QR and its IRN, payment QR amounts, dates whose weekday is wrong,
old files reworked, app receipts typed in an office program, picture editors and AI tools named in the file, GST check
digits, and sums that do not give the printed total.

What it cannot see: a photo or a WhatsApp picture has lost its history, so a careful change in one can pass as Original.
The QR's data is compared, but the tax portal's signature on it is not checked. Duplicates are found within one batch, not
against bills claimed in earlier months.

## Your own sheet

On the page, "Choose columns" sets the columns, their order and headings, fixed columns (the same text on every row), one
row for each item or each bill, and which bills go in. Save it as a template to use it again.

"Use my Excel template" takes your own .xlsx: its row of headings is matched to the fields, the bills are filled in under
it, and the rest of the workbook stays. These are replaced wherever they stand in it:
`{{CompanyName}}` `{{OurGSTIN}}` `{{Date}}` `{{Bills}}` `{{Total}}`

Extra columns: `OurGSTIN`, `GSTMatch` (is the bill made out to one of our GSTINs: Yes, No, Not on bill),
`AuthenticityReason`, `SerialNo`, `Pages`.

## API

```bash
curl -F files=@bill1.pdf -F files=@bill2.jpg http://127.0.0.1:8200/api/v1/invoices/read
```

```bash
curl -F files=@bill1.pdf -F format=xlsx -F template="Claim form" -o bills.xlsx http://127.0.0.1:8200/api/v1/invoices/read
```

| Route | |
|---|---|
| `POST /api/v1/invoices/read` | files in, JSON or the finished xlsx/csv out |
| `POST /api/v1/jobs`, `GET` and `DELETE /api/v1/jobs/{id}` | the same in the background, with progress |
| `DELETE /api/v1/jobs/{id}/files/{n}` | stop reading one file of a job (its place in the list, from 0); the others go on |
| `POST /api/v1/export` | rows in, xlsx or csv out, by a template or a layout given there |
| `GET /api/v1/templates`, `PUT` and `DELETE /api/v1/templates/{name}`, `POST /api/v1/templates/upload` | saved templates |
| `POST /api/v1/compare` | finds the same bill twice in a list of rows |
| `GET /health`, `GET /api/v1/config` | is it up; columns and settings |

To open it to the network, set `INVOICE_API_KEY` in `.env` and `server.host: 0.0.0.0` in `config.yaml`. Callers then send
the key as `X-API-Key`.

## What changed in the engine

`app/engine` is the reader, prompts, checks and export of the web app. How quantities, unit prices
and amounts are read, and how they are written to Excel, is the same. The changes:

- `prompts.py`, `checks.py`, `export.py`: the discount of each item. It goes into the Discount column of the item's row, as money (27.35% becomes 60.95). A bill with one discount for everything still has it once, on its first row
- `llama.py`: the model writes each item on one line, which is less to write; bills take turns, so a long PDF does not hold up the short ones
- `reader.py`: pictures in a Word file are read in their own order (image2 before image10)
- `export.py`: the list of columns can be chosen; control characters no longer stop the export; authenticity is on the "what to check" sheet
- `pipeline.py` around it: an e-way bill page after an invoice is left out, since its items stood twice in the sheet; pages and files are read four at a time instead of one after the other; the same file twice is read once; a date in the future or more than 400 days old is marked, since a year misread as 2023 used to pass

## Stricter reading of photos

A photo or a scan has no text of its own to compare the model's reading with, so on those:

- the model is told to give an empty value, and say it could not read it, when any character of an amount, date,
  number or GSTIN is unclear, instead of guessing it. Such an empty value is marked for checking.
- an amount that no sum and no amount in words confirms is marked for checking. Before, it counted as 80% and was not
  marked. Taxable value + tax = total, the lines adding up, and the amount in words still confirm figures on a photo.
- when the lines of a photo do not add up to the total, each line amount is marked: a line is probably missed,
  merged or misread. On a PDF with text this stays a note, as before.
- the model is told to go down the item table row by row (one entry per printed row), to keep seller and buyer apart,
  and to return a blurred, tilted or cut-off bill rather than skip it.
- our own GSTIN or company name in the seller's place marks seller and buyer: they are probably swapped.

## Tests

```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest tests
```
