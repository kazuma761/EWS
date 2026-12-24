import asyncio
import io
import time

import openpyxl
import pytest
from fastapi.testclient import TestClient

import make
from fake_llama import app as fake
from app import sheets
from app.llama import Queue, grammar_of
from app.main import create_app
from app.settings import Settings


@pytest.fixture
def client(model, tmp_path):
    fake.state.pause, fake.state.calls, fake.state.most, fake.state.answers, fake.state.asked = 0.0, 0, 0, [], []
    settings = Settings(company_name="Nilgiri Software Pvt Ltd", gstins=[make.BUYER], model_url=model, data_dir=tmp_path)
    with TestClient(create_app(settings)) as c:
        yield c


def read(client, *files, **form):
    answer = client.post("/api/v1/invoices/read", files=[("files", f) for f in files], data=form)
    assert answer.status_code == 200, answer.text
    return answer.json()["files"] if form.get("format", "json") == "json" else answer.content


def verdict(client, data, name="bill.pdf"):
    found = read(client, (name, data))[0]
    assert found["rows"], found
    return found["rows"][0]["authenticity"]


# ── Reading ──────────────────────────────────────────────────────────────────

def test_a_bill_is_read_with_its_items(client):
    row = read(client, ("a.pdf", make.pdf([make.lines()])))[0]["rows"][0]
    assert row["values"]["InvoiceTotal"] == "2950.00" and row["values"]["VendorGST"] == make.SELLER
    assert [i["values"]["UnitAmount"] for i in row["items"]] == ["2000.00", "500.00"]
    assert row["items"][0]["values"]["Qty"] == "2 Nos" and row["authenticity"]["status"] == "Original"


def test_pages_are_read_side_by_side_and_kept_in_order(client):
    fake.state.pause = 0.2
    pages = [make.lines(number=f"INV-{n}", total=None) for n in range(8)]
    rows = read(client, ("many.pdf", make.pdf(pages)))[0]["rows"]
    assert [r["values"]["InvoiceId"] for r in rows] == [f"INV-{n}" for n in range(8)]
    assert fake.state.most == 4


def test_waiting_in_the_queue_is_not_counted_as_reading(client):
    fake.state.pause, started = 0.5, time.monotonic()
    files = read(client, *((f"{n}.pdf", make.pdf([make.lines(number=f"INV-{n}")])) for n in range(12)))
    assert max(f["seconds"] for f in files) < 0.7 * (time.monotonic() - started)


def test_the_same_file_twice_is_read_once(client):
    data = make.pdf([make.lines()])
    files = read(client, ("a.pdf", data), ("copy of a.pdf", data))
    assert fake.state.calls == 1 and [f["rows"][0]["file"] for f in files] == ["a.pdf", "copy of a.pdf"]
    assert files[1]["rows"][0]["authenticity"]["status"] == "Duplicate" and "a.pdf" in files[1]["rows"][0]["authenticity"]["reasons"][0]


def test_a_long_file_does_not_hold_up_a_short_one(client):
    fake.state.pause = 0.1
    long = make.pdf([make.lines(number=f"INV-{n}", total=None) for n in range(20)])
    files = read(client, ("long.pdf", long), ("short.pdf", make.pdf([make.lines(number="S-1")])))
    assert len(files[0]["rows"]) == 20 and files[1]["rows"][0]["values"]["InvoiceId"] == "S-1"
    assert next(n for n, text in enumerate(fake.state.asked) if "S-1" in text) <= 4


def test_the_queue_keeps_to_slots_and_memory():
    async def go():
        queue, now, most, order = Queue(4, 100), [], [], []

        async def page(turn, size):
            async with queue.place(turn, size):
                now.append(size); most.append((len(now), sum(now))); order.append(size)
                await asyncio.sleep(0.01)
                now.remove(size)

        tasks = [asyncio.create_task(page(n, size)) for n, size in enumerate([20, 20, 20, 20, 20, 60, 50, 500, 10])]
        await asyncio.sleep(0.005)
        tasks[5].cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert max(n for n, _ in most) == 4 and order == [20, 20, 20, 20, 20, 50, 500, 10]
        assert queue._slots == 4 and queue._free == 100 and not queue._waiting

    asyncio.run(go())


def test_an_e_way_bill_page_does_not_double_the_items(client):
    rows = read(client, ("a.pdf", make.pdf([make.lines(), ["e-Way Bill"] + make.lines()])))[0]["rows"]
    assert len(rows) == 1 and len(rows[0]["items"]) == 2 and fake.state.calls == 1


def test_one_bad_file_does_not_stop_the_others(client):
    good, bad, old = read(client, ("a.pdf", make.pdf([make.lines()])), ("b.pdf", b"not a pdf"), ("c.xls", b"\xd0\xcf\x11\xe0 old"))
    assert good["state"] == "done" and bad["state"] == old["state"] == "error" and "c.xls" in old["message"]


def test_an_unusable_answer_is_said_and_not_remembered(client):
    fake.state.answers = ["{ cut off"]
    data = make.pdf([make.lines()])
    assert "could not be used" in read(client, ("a.pdf", data))[0]["notices"][0]
    assert read(client, ("a.pdf", data))[0]["rows"]


def test_a_misread_year_is_marked(client):
    row = read(client, ("a.pdf", make.pdf([make.lines(day="12-Sep-2023")])))[0]["rows"][0]
    assert row["levels"]["InvoiceDate"] == "check" and row["values"]["InvoiceDate"] == "12-Sep-2023"


def test_jobs(client):
    fake.state.pause = 0.2
    job = client.post("/api/v1/jobs", files=[("files", ("a.pdf", make.pdf([make.lines()])))]).json()
    assert job["state"] == "reading"
    while (view := client.get(f"/api/v1/jobs/{job['id']}").json())["state"] != "done":
        time.sleep(0.05)
    assert view["files"][0]["rows"][0]["values"]["InvoiceId"] == "INV-101"
    fake.state.pause = 5
    job = client.post("/api/v1/jobs", files=[("files", ("b.pdf", make.pdf([make.lines(number="B-22")])))]).json()
    assert client.delete(f"/api/v1/jobs/{job['id']}").json() == {"stopped": True}
    assert client.get(f"/api/v1/jobs/{job['id']}").status_code == 404



def test_one_file_can_be_removed_while_it_is_read(client):
    fake.state.pause = 1.5
    files = [("files", (name, make.pdf([make.lines(number=name)] * pages))) for name, pages in (("BIG-24", 3), ("SMALL-1", 1))]
    job = client.post("/api/v1/jobs", files=files).json()
    while (view := client.get(f"/api/v1/jobs/{job['id']}").json())["files"][0]["state"] != "reading":
        time.sleep(0.02)
    assert client.delete(f"/api/v1/jobs/{job['id']}/files/0").json() == {"removed": True}
    while (view := client.get(f"/api/v1/jobs/{job['id']}").json())["state"] != "done":
        time.sleep(0.05)
    big, small = view["files"]
    assert big["state"] == "removed" and big["rows"] == []  # stopped, and nothing of it comes back later
    assert small["state"] == "done" and small["rows"][0]["values"]["InvoiceId"] == "SMALL-1"  # the other file went on
    assert client.delete(f"/api/v1/jobs/{job['id']}/files/1").json() == {"removed": True}  # already read: left as it is
    assert client.get(f"/api/v1/jobs/{job['id']}").json()["files"][1]["state"] == "done"
    assert client.delete(f"/api/v1/jobs/{job['id']}/files/7").json() == {"removed": False}
    assert client.delete("/api/v1/jobs/no-such-job/files/0").json() == {"removed": False}

def test_model_down_and_key(tmp_path):
    with TestClient(create_app(Settings(model_url="http://127.0.0.1:9", data_dir=tmp_path, api_key="k"))) as c:
        down = c.get("/health")
        assert down.status_code == 503 and down.json()["ok"] is False and "llamacpp/server/start.sh" in down.json()["fix"]
        assert c.get("/api/v1/config").status_code == 401
        found = c.post("/api/v1/invoices/read", files={"files": ("a.pdf", make.pdf([make.lines()]))}, headers={"X-API-Key": "k"}).json()["files"][0]
        assert found["state"] == "error" and "llama-server" in found["message"]


# ── Authenticity ─────────────────────────────────────────────────────────────

ODD = {
    "a figure saved over the old one": (make.saved_again(make.pdf([make.lines()]), "Total: 2950.00", "Total: 9950.00"), "Edited", "earlier version"),
    "a white box with a new total": (make.pdf([make.lines(total="9950.00")], extra="1 g 45 645 160 16 re f 0 g BT /F1 11 Tf 50 638 Td (Total: 9950.00) Tj ET").replace(b"Total: 9950.00) Tj ET\nBT /F1 11 Tf 50 620", b"Total: 2950.00) Tj ET\nBT /F1 11 Tf 50 620"), "Edited", "white box"),
    "Acrobat's edit tool": (make.pdf([make.lines()], extra="/TouchUp_TextEdit MP"), "Edited", "Acrobat"),
    "a total that neither the sum nor the words give": (make.pdf([make.lines(total="9950.00", words="Two Thousand Nine Hundred Fifty Only")]), "Edited", "2,950.00"),
    "a date whose weekday is wrong": (make.pdf([make.lines(day="Sun, March 16, 2026")]), "Edited", "Monday"),
    "an old bill reworked": (make.pdf([make.lines()], info="/CreationDate (D:20240110090000) /ModDate (D:20260913090000)"), "Edited", "reworked"),
    "an app's receipt typed in Word": (make.pdf([make.lines(seller="Uber India")], info="/Creator (Microsoft Word 2019)"), "Generated", "Microsoft Word"),
    "an e-invoice QR of another total": (make.pdf([make.lines()], make.qr(total=1950.0)), "Edited", "1,950.00"),
    "a new grand total beside the old amount": (make.pdf([make.lines(total="9950.00") + ["Balance: 2950.00"]], make.qr()), "Check", "2,950.00"),
    "an invented e-invoice QR": (make.pdf([make.lines()], make.qr(broken=True)), "Generated", "not genuine"),
    "made in Excel": (make.pdf([make.lines()], info="/Creator (Microsoft Excel 2021)"), "Check", "Excel"),
    "a total far above its items, and no words": (make.pdf([make.lines(total="9950.00")]), "Check", "Another charge"),
    "only the words differ": (make.pdf([make.lines(items=(), total="2950.00", tax=0, words="Two Thousand Fifty Only")]), "Check", "in words"),
    "a photo saved by Photoshop": (make.picture("Adobe Photoshop 25.0 (Windows)"), "Edited", "Photoshop"),
    "a photo changed by an AI tool": (make.picture() + b"<xmp>compositeWithTrainedAlgorithmicMedia</xmp>", "Edited", "changed part"),
    "a picture made by an AI tool": (make.picture() + b"<xmp>digitalsourcetype/trainedAlgorithmicMedia</xmp>", "Generated", "AI image tool"),
    "a shop with an app's name in it": (make.pdf([make.lines(seller="Indigo Prints")], info="/Creator (CorelDRAW 2025)"), "Check", "CorelDRAW"),
    "a picture from an AI tool": (make.picture(kind="PNG", parameters="receipt, photo, Steps: 30"), "Generated", "AI image tool"),
}


@pytest.mark.parametrize("what", ODD)
def test_changed_and_made_up_bills(client, what):
    data, status, reason = ODD[what]
    if not data.startswith(b"%PDF"):
        fake.state.answers = [{"documents": [{"kind": "receipt", "VendorName": "Tea shop", "InvoiceTotal": "120.00", "Items": []}]}]
    found = verdict(client, data, "bill.pdf" if data.startswith(b"%PDF") else "bill.png" if data[1:4] == b"PNG" else "bill.jpg")
    assert found["status"] == status and reason in " ".join(found["reasons"]), found


def test_real_bills_are_left_alone(client):
    assert verdict(client, make.pdf([make.lines()], make.qr()))["status"] == "Original (verified)"
    assert verdict(client, make.pdf([make.lines(day="Mon, March 16, 2026")]))["status"] == "Original"
    assert verdict(client, make.pdf([make.lines(words="Two Thousand Nine Hundred Fifty Only")], info="/Producer (iLovePDF) /CreationDate (D:20260912090000) /ModDate (D:20260920090000)"))["status"] == "Original"
    assert verdict(client, make.pdf([make.lines(total="3050.00", words="Three Thousand Fifty Only")]))["status"] == "Original"  # delivery 100
    assert verdict(client, make.pdf([make.lines(total="3050.00")]))["status"] == "Original"
    fake.state.answers = [{"documents": [{"kind": "receipt", "VendorName": "Tea shop", "InvoiceTotal": "120.00", "Items": []}]}]
    assert verdict(client, make.picture("Android 15"), "photo.jpg")["status"] == "Original"


def test_one_bill_number_with_two_totals(client):
    files = read(client, ("a.pdf", make.pdf([make.lines()])), ("b.pdf", make.pdf([make.lines(items=(("Laptop stand", "8473", "9 Nos", "1000.00", "9000.00"),))])))
    assert [f["rows"][0]["authenticity"]["status"] for f in files] == ["Check", "Check"]
    rows = [f["rows"][0] for f in files]
    assert [a["status"] for a in client.post("/api/v1/compare", json=rows[:1]).json()] == ["Original"]


# ── Export ───────────────────────────────────────────────────────────────────

def sheet(content):
    return [[c.value for c in line] for line in openpyxl.load_workbook(io.BytesIO(content)).worksheets[0].iter_rows()]


def test_standard_sheet(client):
    table = sheet(read(client, ("a.pdf", make.pdf([make.lines()])), format="xlsx"))
    assert table[0] == [t for t, _ in sheets.STANDARD] and table[0][-2:] == ["Authenticity", "Confidence"]
    assert len(table) == 3 and table[1][table[0].index("UnitAmount")] == 2000 and table[2][0] is None


def test_own_columns_and_rows(client):
    rows = [f["rows"][0] for f in read(client, ("a.pdf", make.pdf([make.lines()], make.qr())), ("b.pdf", make.pdf([make.lines(number="B-2")], info="/Creator (Canva)")))]
    layout = {"columns": [{"title": "Sl", "field": "SerialNo"}, {"title": "Bill", "field": "InvoiceId"}, {"title": "Branch", "value": "=Bengaluru"},
                          {"title": "Ours?", "field": "GSTMatch"}, {"title": "Our GST", "field": "OurGSTIN"}, {"title": "Items", "field": "Description"}, {"title": "Amount", "field": "UnitAmount"}],
              "rows": "bills", "only": []}
    assert client.put("/api/v1/templates/Claims", json=layout).status_code == 200
    table = sheet(client.post("/api/v1/export", json={"rows": rows, "template": "Claims"}).content)
    assert table[1] == [1, "INV-101", "=Bengaluru", "Yes", make.BUYER, "Laptop stand; Mouse", 2500] and len(table) == 3
    layout["only"] = ["Original (verified)"]
    assert len(sheet(client.post("/api/v1/export", json={"rows": rows, "layout": layout}).content)) == 2
    layout["only"] = ["Edited"]
    assert client.post("/api/v1/export", json={"rows": rows, "layout": layout}).status_code == 422
    assert client.put("/api/v1/templates/x", json={"columns": [{"title": "a", "field": "nope"}]}).status_code == 422
    assert client.put("/api/v1/templates/..%2Fx", json=layout).status_code in (404, 405, 422)


def test_own_workbook(client):
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Claim"
    for cell, value in {"A1": "{{CompanyName}} - {{OurGSTIN}}", "A3": "S.No", "B3": "Bill No.", "C3": "Party Name", "D3": "Supplier GST No.", "E3": "Bill Amount (Rs)", "F3": "Approved by", "G3": "Half",
                        "G4": "=E4/2", "A5": "Total", "E5": "=SUM(E4:E4)", "A7": "Signature"}.items():
        ws[cell] = value
    ws.merge_cells("A7:C7")
    ws["B4"].font = openpyxl.styles.Font(italic=True)
    out = io.BytesIO()
    book.save(out)
    made = client.post("/api/v1/templates/upload", files={"file": ("Claim form.xlsx", out.getvalue())}).json()
    assert [c["field"] for c in made["columns"]] == ["SerialNo", "InvoiceId", "VendorName", "VendorGST", "InvoiceTotal", "", ""] and made["rows"] == "bills"
    rows = [f["rows"][0] for f in read(client, *((f"{n}.pdf", make.pdf([make.lines(number=f"INV-{n}")])) for n in range(3)))]
    book = openpyxl.load_workbook(io.BytesIO(client.post("/api/v1/export", json={"rows": rows, "template": "Claim form"}).content))
    ws = book["Claim"]
    assert ws["A1"].value == f"Nilgiri Software Pvt Ltd - {make.BUYER}"
    assert [ws[f"B{n}"].value for n in (4, 5, 6)] == ["INV-0", "INV-1", "INV-2"] and ws["B6"].font.italic
    assert (ws["A7"].value, ws["E7"].value, ws["G6"].value) == ("Total", "=SUM(E4:E6)", "=E6/2")
    assert ws["A9"].value == "Signature" and "A9:C9" in [str(m) for m in ws.merged_cells.ranges]
    made["columns"][5]["field"] = "Authenticity"
    assert client.put("/api/v1/templates/Claim form", json={k: made[k] for k in ("columns", "rows", "only")}).json()["sheet"] == "Claim"
    book = openpyxl.load_workbook(io.BytesIO(client.post("/api/v1/export", json={"rows": rows, "template": "Claim form"}).content))
    assert book["Claim"]["F4"].value == "Original"


GROCERIES = [  # description, HSN, qty, price, amount, discount as printed -> discount as money
    ("Lemon", "07069030", "1", "44.00", "41.00", "-3.00", 3.0), ("Handling Fee", "", "1", "3.00", "0.00", "-3.00", 3.0),
    ("Toor Dal", "07136000", "1", "222.85", "161.90", "27.35%", 60.95), ("Drumstick", "", "1", "26.00", "26.00", "0.00", None),
]


def groceries(client, **more):
    items = [dict(zip(("Description", "HSNSAC", "Qty", "UnitPrice", "Amount", "Discount"), line)) for line in GROCERIES]
    bill = {"kind": "invoice", "VendorName": "Kaveri Fresh", "InvoiceId": "G-1", "InvoiceDate": "12-Sep-2026", "TaxableValue": "228.90",
            "InvoiceTotal": "228.90", "TotalInWords": "", "unsure": [], "Items": items, **more}
    fake.state.answers = [{"documents": [bill]}]
    return read(client, ("g.jpg", make.picture()))[0]["rows"]


def test_the_discount_of_each_item(client):
    rows = groceries(client)
    book = sheet(client.post("/api/v1/export", json={"rows": rows, "totals": True, "summary": True}).content)
    column = lambda title: [line[book[0].index(title)] for line in book[1:5]]
    assert column("Discount") == [line[-1] for line in GROCERIES]
    assert column("UnitPrice") == [44, 3, 222.85, 26] and column("UnitAmount") == [41, 0, 161.9, 26]
    assert book[-1][book[0].index("Discount")] == 66.95
    assert rows[0]["values"]["Discount"] == "66.95" and rows[0]["authenticity"]["status"] == "Original"
    layout = {"columns": [{"title": "Off", "field": "Discount"}], "rows": "bills"}
    assert sheet(client.post("/api/v1/export", json={"rows": rows, "layout": layout}).content)[1] == [66.95]


def test_a_discount_on_the_whole_bill_stands_once(client):
    items = [{"Description": "Desk", "Qty": "1", "UnitPrice": "100.00", "Amount": "100.00"}, {"Description": "Lamp", "Qty": "1", "UnitPrice": "50.00", "Amount": "50.00"}]
    rows = groceries(client, Items=items, Discount="10.00", TaxableValue="140.00", InvoiceTotal="140.00")
    book = sheet(client.post("/api/v1/export", json={"rows": rows}).content)
    assert [line[book[0].index("Discount")] for line in book[1:3]] == [10, None]


def test_the_grammar_has_every_field():
    from app.engine.prompts import SCHEMA
    text = grammar_of(SCHEMA)
    assert all(f'\\"{name}\\"' in text for name in ("kind", "Items", "HSNSAC", "Discount", "TotalInWords", "unsure")) and "{0,59}" in text


def test_nothing_in_a_cell_can_break_or_run(client):
    row = read(client, ("a.pdf", make.pdf([make.lines()])))[0]["rows"][0]
    row["values"]["VendorName"] = "=HYPERLINK(\"http://x\")\x02"
    table = client.post("/api/v1/export", json={"rows": [row]})
    cell = openpyxl.load_workbook(io.BytesIO(table.content)).worksheets[0].cell(2, [t for t, _ in sheets.STANDARD].index("VendorName") + 1)
    assert cell.data_type == "s" and cell.value == '=HYPERLINK("http://x")'
    assert b"'=HYPERLINK" in client.post("/api/v1/export", json={"rows": [row], "format": "csv"}).content


def test_health_is_200_when_the_model_answers(client):
    up = client.get("/health")
    assert up.status_code == 200 and up.json()["ok"] is True and "fix" not in up.json()
