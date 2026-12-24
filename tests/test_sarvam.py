"""Sarvam: only Indian-script values go, names spelled and the rest translated, the original kept; off without a key."""
import asyncio
import json

import httpx
from fastapi.testclient import TestClient

import make
from fake_llama import app as fake
from app.engine.checks import clean, merge
from app.main import create_app
from app.sarvam import Sarvam
from app.settings import Settings, load

NAME, ADDRESS, LINE = "ಶ್ರೀ ಲಕ್ಷ್ಮಿ ಸ್ಟೋರ್ಸ್", "காந்தி சாலை, சென்னை", "चावल 5 किलो"
ENGLISH = {NAME: ("Shri Lakshmi Stores", "kn-IN"), ADDRESS: ("Gandhi Road, Chennai", "ta-IN"), LINE: ("Rice 5 kg", "hi-IN")}


def answer():
    return {"kind": "invoice", "VendorName": NAME, "VendorAddress": ADDRESS, "VendorGST": make.SELLER, "InvoiceId": "೭೭",
            "InvoiceDate": "12-09-2026", "CustomerName": "Nilgiri Software Pvt Ltd", "InvoiceTotal": "೫೫೦.೦೦", "unsure": [],
            "Items": [{"Description": LINE, "Qty": "1", "UnitPrice": "", "Amount": "500.00", "HSNSAC": "1006", "Discount": ""},
                      {"Description": "Carry bag", "Qty": "1", "UnitPrice": "", "Amount": "50.00", "HSNSAC": "", "Discount": ""}]}


def stand_in(sent, status=200):
    """Sarvam's /translate and /transliterate as its docs describe them."""
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((request.url.path, body, request.headers.get("api-subscription-key")))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "Quota exceeded", "code": "insufficient_quota_error"}})
        english, language = ENGLISH[body["input"]]
        field = "transliterated_text" if request.url.path == "/transliterate" else "translated_text"
        return httpx.Response(200, json={"request_id": None, field: english, "source_language_code": language})
    return httpx.MockTransport(handle)


def row():
    return merge([{"pages": [1], **clean(answer(), "", "%d-%b-%Y")}])[0]


def test_only_indian_script_values_go_and_come_back_in_english():
    sent, bill = [], row()
    problem = asyncio.run(Sarvam("the-key", stand_in(sent)).translate(bill))
    assert problem == ""
    assert sorted(body["input"] for _, body, _ in sent) == sorted([NAME, ADDRESS, LINE])  # the recipient, a copy of the name, asked once
    assert all(key == "the-key" for _, _, key in sent)
    route = {body["input"]: (path, body) for path, body, _ in sent}
    assert route[NAME][0] == "/transliterate" and "model" not in route[NAME][1]  # a name is spelled, not translated
    for text in (ADDRESS, LINE):
        path, body = route[text]
        assert path == "/translate" and body["model"] == "mayura:v1" and body["source_language_code"] == "auto"
        assert body["target_language_code"] == "en-IN"
    v, notes = bill["values"], bill["notes"]
    assert v["VendorName"] == v["VendorAddressRecipient"] == "Shri Lakshmi Stores" and v["VendorAddress"] == "Gandhi Road, Chennai"
    assert [i["values"]["Description"] for i in bill["items"]] == ["Rice 5 kg", "Carry bag"]
    assert NAME in notes["VendorName"] and "Kannada" in notes["VendorName"] and ADDRESS in notes["VendorAddress"]
    assert LINE in notes["Description"]
    assert v["InvoiceId"] == "77" and v["InvoiceTotal"] == "550.00"  # digits put right here, never sent


def test_a_value_found_in_the_text_is_no_longer_confirmed_once_translated():
    text = f"{NAME} {ADDRESS} Invoice 77 {LINE} 500.00 Carry bag 50.00 Total 550.00"
    bill = merge([{"pages": [1], **clean(answer(), text, "%d-%b-%Y")}])[0]
    assert bill["levels"]["VendorName"] == "ok"
    asyncio.run(Sarvam("k", stand_in([])).translate(bill))
    assert bill["levels"]["VendorName"] == "read"  # and so the note with the original is on the Checks sheet


def test_when_sarvam_fails_the_text_stays_as_printed():
    bill = row()
    problem = asyncio.run(Sarvam("k", stand_in([], status=429)).translate(bill))
    assert problem == "Translation failed: Quota exceeded" and bill["values"]["VendorName"] == NAME

    def down(request):
        raise httpx.ConnectError("no route")
    bill = row()
    assert "Can't reach the translation service" in asyncio.run(Sarvam("k", httpx.MockTransport(down)).translate(bill))
    assert bill["items"][0]["values"]["Description"] == LINE


def test_through_the_api_with_and_without_a_key(model, tmp_path, monkeypatch):
    def bill_read(sarvam):
        fake.state.answers = [{"documents": [answer()]}]
        with TestClient(create_app(Settings(gstins=[make.BUYER], model_url=model, data_dir=tmp_path), sarvam=sarvam)) as c:
            found = c.post("/api/v1/invoices/read", files=[("files", ("photo.jpg", make.picture()))]).json()["files"][0]
        return found["rows"][0], found["notices"]

    sent = []
    translated, notices = bill_read(Sarvam("k", stand_in(sent)))
    assert translated["values"]["VendorName"] == "Shri Lakshmi Stores" and len(sent) == 3 and not notices
    assert "Sarvam" not in str(translated) and "Translated from" in str(translated)  # the notes give the original, not the service
    kept, _ = bill_read(None)  # no key: no Sarvam
    assert kept["values"]["VendorName"] == NAME
    failed, notices = bill_read(Sarvam("k", stand_in([], status=429)))
    assert failed["values"]["VendorName"] == NAME and any("Quota exceeded" in n for n in notices)

    monkeypatch.setenv("SARVAM_API_KEY", "from-env")
    assert load().sarvam_key == "from-env"
