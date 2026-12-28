# Invoice API

Turns bills into an Excel sheet.

- **In:** photos (JPG, PNG, WEBP, BMP, TIFF), PDFs and Word `.docx` files.
- **Out:** an `.xlsx` or `.csv` sheet, one row for each item of each bill, with every doubtful value shaded.
- **How:** Gemma 4 12B reads each page on this machine (llama.cpp). Code then checks every value it read.
- **Private:** no bill is written to disk. Nothing leaves the machine, except Indian-language text when you turn on
  Sarvam translation (see [Indian languages](#indian-languages)).

There is a page to drop files on, and an API for everything the page does.

## Contents

1. [Start it](#start-it)
   - [Keep it running](#keep-it-running): restarts by itself; start, stop and restart it from another program
2. [Use the page](#use-the-page)
3. [Indian languages](#indian-languages)
4. [How a bill is checked](#how-a-bill-is-checked)
5. [The Authenticity column](#the-authenticity-column)
6. [Your own sheet](#your-own-sheet)
7. [API](#api)
8. [Settings](#settings)
9. [Where the code is](#where-the-code-is)
10. [Tests](#tests)

## Start it

```bash
cd invoice-api
./start.sh
```

Then open http://127.0.0.1:8200. `./stop.sh` turns it off.

**The log**, `invoice-api.log`, has one line for each call: when, a number for the call, who, the address and program
it came from, what was asked, the answer, the seconds, the size sent, and the reason when it was refused or failed. One
more for each batch read: the files' names, pages, bills, and which files failed and why. The caller gets the same number as
the `X-Request-ID` header, so a complaint can be found. It has no bill text and no keys. Left out are `/health` and asking how far a job is. It starts empty at each start.

**Is it up?** `curl http://127.0.0.1:8200/health` answers 200 when bills can be read, and 503 when the model does not
answer, with the reason (`model`) and what to do (`fix`). No answer at all: the service itself is down.

The first start puts the Python packages in `.venv`. It needs Python 3.11 or newer.

**The key.** Every caller needs the API's key, also on this machine. The first `./start.sh` makes one, as
`INVOICE_API_KEY` in `.env` (readable by this user only). Callers send it as the `X-API-Key` header; the page asks
for it once per browser session.

**A key for each caller.** With one shared key the log cannot tell callers apart. `./add-caller.sh accounts` makes a key
for `accounts`, and the log then says `accounts` for its calls. Taking one away: delete its `INVOICE_KEY_accounts` line in
`.env`. Both count from the next `./start.sh`. Only `INVOICE_API_KEY` works on the keeper, so callers cannot stop the API.

**Which model it uses:**

| Command | Model | GPU memory |
|---|---|---|
| `./start.sh` | the web app's running llama-server (port 8101) | none extra |
| `./start.sh --own` | its own model server (port 8110), seeing pages in twice the detail: better for small print and blurred photos | about 10.5 GB free; not next to the web app's |

`./start.sh` finds the model server's key in `../backend/.env`, as the web app does. If this folder is somewhere else,
copy `env.example` to `.env` and put `LLAMACPP_API_KEY` there.

**Once, on a new machine:** copy `config.yaml` to `config.local.yaml` and fill in your company name and GSTINs.
`config.local.yaml` is used instead of `config.yaml` when it exists, and git leaves it out, so they stay private.

## Keep it running

The **keeper** runs the invoice API and keeps it running. Every 15 s it checks `/health` and restarts the API when its
process has ended, or when it did not answer 3 checks in a row (5 s each: it hung). It also lets other programs start,
stop and restart the API, on the next port (8201).

Install it once. It becomes a systemd user service: it starts with the machine, and is itself started again if it ever
ends. No admin rights are needed. It needs `INVOICE_API_KEY` in `.env` first (see below).

```bash
deploy/install-keeper.sh          # or --own: the API with its own model server (./start.sh --own)
```

| Route (port 8201) | What it does | Answer |
|---|---|---|
| `GET /status` | up or down, since when, restarts, the last problem and what to do | always 200 |
| `POST /start` | starts the API and waits until it answers | 200 running; 503 with `problem` and `fix` |
| `POST /stop` | stops it. It stays stopped, also after a reboot, until `/start` | 200 |
| `POST /restart` | stops it and starts it again | 200 running; 503 with `problem` and `fix` |

```bash
curl -H "X-API-Key: $INVOICE_API_KEY" http://127.0.0.1:8201/status
curl -H "X-API-Key: $INVOICE_API_KEY" -X POST http://127.0.0.1:8201/restart
```

```json
{"state": "running", "up": true, "model": "ready", "pid": 50948, "api": "http://127.0.0.1:8200",
 "since": "2026-12-24T16:07:47", "restarts": 1, "last_restart": {"at": "2026-12-24T16:07:46", "reason": "The API process ended."},
 "problem": "", "fix": "", "log": []}
```

| `state` | Meaning | What happens |
|---|---|---|
| running | the API answers | if the model does not answer it, `problem` and `fix` say so; the API is not restarted for that |
| starting | `start.sh` is running | |
| waiting | the model server is down, so the API cannot start | tried again every 15 s; it starts by itself once the model answers |
| down | the API did not start | tried again every 15 s |
| failing | it stopped working 5 times in 10 minutes | no more restarts: read `problem`, `fix` and `log` (the API's last 20 lines), then `POST /start` |
| stopped | asked to stop (`POST /stop`, or `./stop.sh`) | stays stopped until `POST /start` or `./start.sh` |

- The keeper never starts or stops the web app's llama-server: it is shared with the web app and holds the GPU. When
  it is down, `/status` says so and what to do.
- Every start, stop and restart is written to `keeper.log` (and to `journalctl --user -u invoice-keeper`).
- The keeper always asks for `INVOICE_API_KEY`, as `X-API-Key` (or `Authorization: Bearer`), also on this machine, and
  will not start without it: otherwise any user of this machine, or a web page open in a browser here, could stop the
  API. With `server.host: 0.0.0.0` it listens on the network as well.
- `./start.sh` and `./stop.sh` still work, and the keeper respects them. `systemctl --user stop invoice-keeper` stops
  the keeper and the API it started. `deploy/install-keeper.sh --remove` removes it.

## Use the page

1. **Add bills:** drop them on the page, or click to choose them.
2. **Read bills:** starts reading. Each file shows how far it is.
3. **While it reads:**
   - **Remove** next to a file stops reading that file only. The others go on.
   - **Stop** stops every file.
   - **Clear all** stops everything and empties the page for a new session.
4. **Look at the bills:** shaded values need a look.
   - Click a value to correct it.
   - Click a file name to open the bill.
   - Tick **Checked** once you have compared a bill with the paper.
   - **Add item** and **Remove item** fix the lines. Untick a bill to leave it out of the sheet.
5. **Download:** **Excel** or **CSV**. You can add:
   - a sheet of what to check, and why
   - a sheet with one row per bill
   - a totals row
   - the bill's details or its totals repeated on every row

## Indian languages

Put `SARVAM_API_KEY=<your key>` in `.env` and start again. Names, addresses and item lines printed in an Indian script
are then put into English by Sarvam AI's cloud API. Without the key nothing is sent anywhere.

The scripts it handles are Hindi, Marathi, Bengali, Gujarati, Punjabi, Odia, Tamil, Telugu, Kannada and Malayalam.

| | |
|---|---|
| **What goes to Sarvam** | only those values, one at a time. Never the picture, the page, an amount, a date, a bill number, a GSTIN, or a value already in English |
| **Names** (seller, buyer, the names with the addresses) | spelled in English letters, not translated: "ಶ್ರೀ ಲಕ್ಷ್ಮಿ ಸ್ಟೋರ್ಸ್" becomes "Shri Lakshmi Stores" |
| **Addresses and item lines** | translated (Sarvam's `mayura:v1`, which tells the language itself) |
| **The text as printed** | kept in the cell's note and on the "what to check" sheet. A translated value counts as read, not confirmed |
| **Digits** in an Indian script ("೨,೯೫೦") | turned into 0-9 on this machine, with or without a key |
| **If Sarvam fails** (no network, quota used up) | the text stays as printed, and the file's notices say why |

## How a bill is checked

The model can misread a character or pick the wrong block, and it cannot tell when it has. So code checks every value
and gives it one of four levels:

| Level | Meaning | Shaded? | Counts for Confidence |
|---|---|---|---|
| ok | confirmed: found in the file's own text, a GSTIN whose check digit is right, a total that matches the amount in words, or sums that add up | no | 1.0 |
| read | read from a picture, well formed, but nothing to confirm it | no | 0.8 |
| check | a check failed, or the model could not read it clearly | **yes** | 0.35 |
| empty | not on the bill (0.3 when the bill should have it) | no | 0.3 |

**Confidence** is the weighted average of a bill's levels. It is a score from checks, not a probability.

**Checks that work on every bill, scan or not:**

- taxable value + tax = total (within a rupee of round-off)
- the item lines add up to the total
- quantity × unit price = the line's amount
- the total matches the amount in words
- a GSTIN's check digit; look-alike characters (O and 0, I and 1) are put right where the check digit proves it
- dates are read day first; one in the future, or more than 400 days ago, is marked
- our own GSTIN or company name in the seller's place is marked: seller and buyer are probably swapped

**Photos and scans are read more strictly,** since they have no text of their own to compare with:

- When any character of an amount, date, number or GSTIN is unclear, the model leaves the value empty instead of
  guessing it. That empty value is marked.
- An amount that no sum and no amount in words confirms is marked.
- When the lines do not add up to the total, each line amount is marked: a line was probably missed, merged or misread.
  On a PDF with text this is only a note.
- The model is told to go down the item table row by row, to keep seller and buyer apart, and to return a blurred,
  tilted or cut-off bill instead of skipping it.

## The Authenticity column

| Value | What it means |
|---|---|
| Original (verified) | The government e-invoice QR agrees with the bill, or its digital signature is intact |
| Original | No sign of a change was found. **This is not a proof** |
| Check | Something is odd, but there can be an innocent reason. A person should look |
| Edited | The file shows it was changed, or the bill contradicts itself |
| Generated | Made in Word, a design program or an AI tool while posing as something else |
| Duplicate | The same bill is in this batch more than once |

The reasons are beside each bill on the page and on the "what to check" sheet, and can be a column of their own.

No AI decides this. It looks at:
- earlier versions left inside a PDF
- text hidden under a white box or typed over a scan
- Acrobat's edit marks and broken digital signatures
- the e-invoice QR and its IRN, and payment QR amounts
- dates whose weekday is wrong
- old files reworked, and app receipts typed in an office program
- picture editors and AI tools named in the file
- GST check digits, and sums that do not give the printed total

**What it cannot see:**
- A photo or a WhatsApp picture has lost its history, so a careful change in one can pass as Original.
- The QR's data is compared, but the tax portal's signature on it is not checked.
- Duplicates are found within one batch, not against bills claimed in earlier months.

## Your own sheet

**Choose columns** sets:
- the columns, their order and their headings
- fixed columns, with the same text on every row
- one row for each item, or one for each bill
- which bills go in, by their Authenticity

Save it as a template to use it again.

**Use my Excel template** takes your own `.xlsx`. Its row of headings is matched to the fields, the bills are filled in
under it, and the rest of the workbook stays as it is. These are replaced wherever they stand in the workbook:
`{{CompanyName}}` `{{OurGSTIN}}` `{{Date}}` `{{Bills}}` `{{Total}}`.

Extra columns you can add: `OurGSTIN`, `GSTMatch` (is the bill made out to one of our GSTINs: Yes, No, Not on bill),
`AuthenticityReason`, `SerialNo`, `Pages`.

## API

Every route is described, and can be tried, at http://127.0.0.1:8200/docs.

**From your own app:** [INTEGRATION.md](INTEGRATION.md) has the whole flow (send bills, follow a job, read the
results, make the sheet, handle errors) with examples in curl, Python and JavaScript.

```bash
# bills in, JSON out
curl -F files=@bill1.pdf -F files=@bill2.jpg http://127.0.0.1:8200/api/v1/invoices/read

# bills in, the finished Excel file out, in a saved template's layout
curl -F files=@bill1.pdf -F format=xlsx -F template="Claim form" -o bills.xlsx http://127.0.0.1:8200/api/v1/invoices/read
```

| Route | What it does |
|---|---|
| `POST /api/v1/invoices/read` | files in, JSON or the finished xlsx/csv out |
| `POST /api/v1/jobs` | the same in the background: answers at once with a job id |
| `GET /api/v1/jobs/{id}` | how far a job is, and the bills read so far |
| `DELETE /api/v1/jobs/{id}` | stop a job |
| `DELETE /api/v1/jobs/{id}/files/{n}` | stop reading one file of a job (its place in the list, from 0); the others go on |
| `POST /api/v1/export` | rows in, xlsx or csv out, by a template or a layout given there |
| `GET /api/v1/templates` | the saved templates |
| `PUT` and `DELETE /api/v1/templates/{name}`, `POST /api/v1/templates/upload` | save, delete, or upload your own .xlsx |
| `POST /api/v1/compare` | finds the same bill twice in a list of rows |
| `GET /health` | is it up, and does the model answer |
| `GET /api/v1/config` | the columns and settings the page uses |

**From other machines:** set `server.host: 0.0.0.0` in `config.local.yaml`, start again, and open the port in the
firewall (once, needs an admin): `sudo firewall-cmd --permanent --add-port=8200/tcp && sudo firewall-cmd --reload`.
Callers send the key as the `X-API-Key` header, as on this machine.

## Settings

**`config.local.yaml`** (or `config.yaml`). Restart after a change.

| Key | Default | What it is |
|---|---|---|
| `company.name`, `company.gstins` | empty | your company, to tell bills made out to you, and to fill `{{CompanyName}}` and `{{OurGSTIN}}` |
| `server.host`, `server.port` | `127.0.0.1`, `8200` | where the service listens |
| `server.max_upload_mb` | 25 | the largest file taken |
| `model.url`, `model.name` | `http://127.0.0.1:8101`, `gemma4:12B` | the model server |
| `model.parallel`, `model.context` | 4, 16384 | pages read at once, and the memory they share: keep them equal to `parallel` and `ctx-size` in the web app's `models.ini` |
| `reading.max_pages` | 40 | pages read from one file |
| `reading.image_side` | 1600 | the size a page is drawn at for the model, in pixels |
| `reading.date_format` | `%d-%b-%Y` | how dates are written in the sheet (31-Mar-2026) |
| `reading.old_after_days` | 400 | a bill older than this is marked |

**`.env`** (copy `env.example`). Git leaves it out.

| Variable | What it is |
|---|---|
| `LLAMACPP_API_KEY` | the model server's key |
| `SARVAM_API_KEY` | turns on Indian-language translation |
| `INVOICE_API_KEY` | asked of every caller; the service does not start without it. The first `./start.sh` makes one |
| `INVOICE_KEY_<name>` | the key of one caller, made by `./add-caller.sh <name>` |
| `INVOICE_HOST`, `INVOICE_PORT` | override `server.host` and `server.port` |
| `LLAMACPP_URL`, `INVOICE_PARALLEL`, `INVOICE_CONTEXT`, `INVOICE_IMAGE_SIDE` | override the model and reading settings |
| `INVOICE_DATA` | where saved templates go (default `data/`) |

## Where the code is

| File | What it does |
|---|---|
| `app/main.py` | the routes |
| `app/pipeline.py` | a file in, its bills out: pages to the model, checks, merging pages, Authenticity, translation |
| `app/request_log.py` | the log's line for each call and each batch |
| `app/jobs.py` | reading in the background, and stopping a job or one of its files |
| `app/keeper.py` | the keeper: restarts the API when it ends or hangs; `/status`, `/start`, `/stop`, `/restart` |
| `deploy/install-keeper.sh` | installs the keeper as a systemd user service |
| `app/llama.py` | the calls to the model server, and the queue that shares it fairly between files |
| `app/engine/reader.py` | a file into pages: text and a picture of each |
| `app/engine/prompts.py` | what the model is told, and the JSON it must answer in |
| `app/engine/checks.py` | cleaning and checking every value, and the Confidence |
| `app/engine/export.py` | the sheet |
| `app/sarvam.py` | translation with Sarvam |
| `app/authenticity.py` | the Authenticity column |
| `app/sheets.py` | your own columns and Excel templates |
| `app/static/index.html` | the page |
| `model/start-model.sh` | starts the model server of `./start.sh --own` |

`app/engine` started as the web app's invoice engine. What is different here:

- **Discounts:** each item's discount goes in its row, as money (27.35% becomes 60.95). A bill with one discount for
  everything has it once, on its first row.
- **Speed:** the model writes each item on one line, which is less to write. Pages and files are read four at a time,
  and files take turns, so a long PDF does not hold up the short ones. The same file twice is read once.
- **Word files:** pictures are read in their own order (image2 before image10).
- **Export:** the columns can be chosen, control characters no longer stop the export, and Authenticity is on the
  "what to check" sheet.
- **Fewer wrong rows:** an e-way bill page after an invoice is left out, since its items stood twice in the sheet.
- **Checks:** the stricter photo reading, the date limits and the own-company check above.

## Tests

```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest tests
```

The tests use a stand-in for the model and for Sarvam, so they need neither.

**Is it faster?** This reads the same bills the new way and the old way (one page after another) on the same server,
and prints both times and every value that differs:

```bash
.venv/bin/python -m app.speed ~/bills/*.pdf
```
