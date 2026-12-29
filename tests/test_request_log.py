"""The log's lines: who called, what, and how it went."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import make
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings, load


@pytest.fixture
def client(model, tmp_path):
    with TestClient(create_app(Settings(model_url=model, api_key="right", data_dir=tmp_path))) as client:
        client.headers["User-Agent"] = "erp/1.0"
        yield client


def lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_each_call_says_who_and_how_it_went(client, capsys):
    for headers in ({}, {"X-API-Key": "guess"}, {"X-API-Key": "right"}):
        client.get("/api/v1/config", headers=headers)
    client.get("/health")
    out = lines(capsys)
    assert [(line["who"], line["status"]) for line in out] == [("no key", 401), ("wrong key", 401), ("shared key", 200)]
    assert out[2]["call"] == "GET /api/v1/config" and out[2]["app"] == "erp/1.0" and out[2]["address"] and out[2]["time"]
    assert "guess" not in json.dumps(out)
    assert "API key is needed" in out[0]["error"] and out[2]["error"] == ""


def test_a_failure_says_why(tmp_path, capsys):
    with TestClient(create_app(Settings(model_url="http://127.0.0.1:9", data_dir=tmp_path)), raise_server_exceptions=False) as client:
        refused = client.post("/api/v1/export", json={"rows": [], "template": "none"})
        client.app.get("/broken")(lambda: 1 / 0)
        client.get("/broken")
        client.get("/nowhere")
        client.post("/api/v1/compare", json=[{"file": 7331}])
    first, second, third, fourth = lines(capsys)
    assert first["status"] == 422 and "no template" in first["error"] and refused.headers["X-Request-ID"] == first["id"]
    assert second["status"] == 500 and second["error"].startswith("ZeroDivisionError")
    assert third["status"] == 404 and third["error"] == "Not Found"
    assert fourth["status"] == 422 and "file" in fourth["error"] and "7331" not in fourth["error"]


def test_a_batch_says_what_was_read_but_not_what_the_bill_says(client, capsys):
    key = {"X-API-Key": "right"}
    sent = [("files", ("good.pdf", make.pdf([make.lines()]))), ("files", ("odd.xyz", b"?"))]
    client.post("/api/v1/invoices/read", files=sent, headers=key)
    job = client.post("/api/v1/jobs", files=sent, headers=key).json()["id"]
    while client.get(f"/api/v1/jobs/{job}", headers=key).json()["state"] != "done":
        time.sleep(0.05)
    out = lines(capsys)
    reads = [line for line in out if line["event"] == "read"]
    assert [(r["who"], r["files"], r["bills"], r["failed"]) for r in reads] == [("shared key", 2, 1, 1)] * 2
    assert reads[0]["names"] == "good.pdf, odd.xyz" and reads[0]["error"].startswith("odd.xyz: invoices are read from")
    calls = [line for line in out if line["event"] == "call"]
    assert [c["id"] for c in calls] == [r["id"] for r in reads] and calls[0]["id"] != calls[1]["id"] and calls[0]["kb"] > 0
    assert [c["call"] for c in calls] == ["POST /api/v1/invoices/read", "POST /api/v1/jobs"]  # not the asking
    assert not any(word in json.dumps(out) for word in ("INV-101", "Kaveri", "2950", "right"))


def test_a_caller_cannot_write_a_line_of_its_own(client, capsys):
    client.get('/x%0a{"event":"call","who":"boss"}')
    assert [line["who"] for line in lines(capsys)] == ["-"]


def test_the_log_names_the_caller_of_each_key(model, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("INVOICE_KEY_accounts", "k1")
    monkeypatch.setenv("INVOICE_KEY_erp", "k2")
    monkeypatch.setenv("INVOICE_KEY_empty", "")  # a line without a key must not let everybody in
    keys = load().caller_keys
    with TestClient(create_app(Settings(model_url=model, api_key="right", caller_keys=keys, data_dir=tmp_path))) as client:
        for headers in ({"X-API-Key": "k1"}, {"Authorization": "Bearer k2"}, {"X-API-Key": "right"}, {"X-API-Key": ""}, {}):
            client.get("/api/v1/config", headers=headers)
    assert [(line["who"], line["status"]) for line in lines(capsys)] == [("accounts", 200), ("erp", 200), ("shared key", 200), ("wrong key", 401), ("no key", 401)]


def test_add_caller(tmp_path):
    script = shutil.copy(Path(__file__).parent.parent / "add-caller.sh", tmp_path)
    (tmp_path / ".env").write_text("A=1")  # no line break at its end
    run = lambda *name: subprocess.run([script, *name], capture_output=True, text=True)
    key = run("accounts").stdout.splitlines()[1]
    assert (tmp_path / ".env").read_text() == f"A=1\nINVOICE_KEY_accounts={key}\n" and len(key) == 43
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    assert run("accounts").returncode == run("bad name").returncode == run().returncode == 1
    assert (tmp_path / ".env").read_text().count("INVOICE_KEY_") == 1
