"""The keeper: starts the API, restarts it when it ends or hangs, stops after a crash loop, waits for a model server that
is down, and is started, stopped and restarted through its own API. A stand-in API (a real process) plays each case."""
import os
import signal
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.keeper import Keeper, create_keeper_app

FAKE_APP = '''
import http.server, json, os, sys, time
from pathlib import Path
root = Path(__file__).parent
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hang = root / "hang"
        if hang.exists() and hang.read_text() == str(os.getpid()):
            time.sleep(60)
        ok = not (root / "model-off").exists()
        body = {"ok": True, "model": "ready"} if ok else {"ok": False, "model": "Can't reach llama-server", "fix": "Start it."}
        self.send_response(200 if ok else 503); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(body).encode())
    def log_message(self, *args): pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Health).serve_forever()
'''

FAKE_START = '''
import subprocess, sys, time, urllib.request, urllib.error
from pathlib import Path
root = Path(__file__).parent
mode = (root / "mode").read_text() if (root / "mode").exists() else "ok"
with (root / "starts").open("a") as f: f.write("x")
if mode == "model-down":
    print("Nothing answers at http://127.0.0.1:8101. Start the web app's llama-server first"); sys.exit(1)
if mode == "crash":
    (root / "invoice-api.log").write_text("Traceback (most recent call last):\\nRuntimeError: boom\\n")
    print("The service did not start; the reason is above."); sys.exit(1)
log = open(root / "invoice-api.log", "w")
app = subprocess.Popen([sys.executable, str(root / "fake_app.py"), sys.argv[1]], stdout=log, stderr=log, start_new_session=True)
(root / ".pid").write_text(str(app.pid))
with (root / "pids").open("a") as f: f.write(f"{app.pid}\\n")
for _ in range(100):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=1); break
    except urllib.error.HTTPError: break
    except Exception: time.sleep(0.05)
print("Ready")
'''


@pytest.fixture
def root(tmp_path):
    (tmp_path / "fake_app.py").write_text(FAKE_APP)
    (tmp_path / "fake_start.py").write_text(FAKE_START)
    yield tmp_path
    for pid in (tmp_path / "pids").read_text().split() if (tmp_path / "pids").exists() else []:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def keeper(root, api_key="k"):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    kept = Keeper(root, [sys.executable, "fake_start.py", str(port)], port, every=0.1, answer_within=0.3, misses=3,
                  crashes=3, window=60)
    return TestClient(create_keeper_app(kept, api_key), headers={"X-API-Key": api_key})


def until(c, wanted, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        status = c.get("/status").json()
        if wanted(status):
            return status
        time.sleep(0.05)
    raise AssertionError(f"not reached; last status: {status}")


def starts(root):
    return len((root / "starts").read_text()) if (root / "starts").exists() else 0


def test_it_starts_the_api_and_an_api_that_ended_is_started_again(root):
    with keeper(root) as c:
        first = until(c, lambda s: s["up"])
        assert first["state"] == "running" and first["model"] == "ready" and first["problem"] == "" and first["pid"]
        os.kill(first["pid"], signal.SIGKILL)  # it crashed
        again = until(c, lambda s: s["up"] and s["pid"] not in (None, first["pid"]))
        assert again["restarts"] == 1 and again["last_restart"]["reason"] == "The API process ended."
    assert "restarting the API: The API process ended." in (root / "keeper.log").read_text()


def test_an_api_that_hangs_is_restarted(root):
    with keeper(root) as c:
        first = until(c, lambda s: s["up"])
        (root / "hang").write_text(str(first["pid"]))  # alive, but it no longer answers
        again = until(c, lambda s: s["restarts"] == 1 and s["up"])
        assert again["pid"] != first["pid"] and "hung" in again["last_restart"]["reason"]


def test_a_crash_loop_stops_and_says_what_to_do_until_asked_to_start(root):
    (root / "mode").write_text("crash")
    with keeper(root) as c:
        failing = until(c, lambda s: s["state"] == "failing")
        assert not failing["up"] and "times in 1 minutes" in failing["problem"] and "POST /start" in failing["fix"]
        assert "RuntimeError: boom" in failing["log"]
        tried = starts(root)
        time.sleep(0.5)
        assert starts(root) == tried  # no more restarts on its own
        (root / "mode").write_text("ok")  # the cause is fixed
        started = c.post("/start")
        assert started.status_code == 200 and started.json()["up"] and started.json()["problem"] == ""


def test_a_model_server_that_is_down_is_waited_for_not_counted_as_a_crash(root):
    (root / "mode").write_text("model-down")
    with keeper(root) as c:
        waiting = until(c, lambda s: s["state"] == "waiting")
        assert waiting["model"] == "down" and "llamacpp/server/start.sh" in waiting["fix"] and not waiting["up"]
        until(c, lambda s: starts(root) >= 5)  # it keeps trying ...
        assert c.get("/status").json()["state"] == "waiting"  # ... and never calls it a crash loop
        assert (root / "keeper.log").read_text().count("did not start") == 1  # said once, not every 15 s
        assert c.post("/start").status_code == 503  # asked to start while it is still down: 503, with what to do
        (root / "mode").write_text("ok")  # the model server is back
        back = until(c, lambda s: s["up"])
        assert back["restarts"] == 0


def test_a_model_that_stops_answering_is_reported_and_the_api_is_not_restarted(root):
    with keeper(root) as c:
        first = until(c, lambda s: s["up"])
        (root / "model-off").touch()
        down = until(c, lambda s: s["problem"])
        assert down["up"] and down["pid"] == first["pid"] and down["restarts"] == 0
        assert down["model"] == "Can't reach llama-server" and down["fix"] == "Start it."
        (root / "model-off").unlink()
        assert until(c, lambda s: s["problem"] == "")["model"] == "ready"


def test_stop_stays_stopped_also_after_the_keeper_restarts_and_start_and_restart_work(root):
    with keeper(root) as c:
        first = until(c, lambda s: s["up"])
        stopped = c.post("/stop")
        assert stopped.status_code == 200 and stopped.json()["state"] == "stopped" and stopped.json()["pid"] is None
        tried = starts(root)
        time.sleep(0.5)
        assert starts(root) == tried and c.get("/status").json()["state"] == "stopped"
    with keeper(root) as c:  # the keeper (or the machine) restarted: still stopped
        time.sleep(0.5)
        assert c.get("/status").json()["state"] == "stopped" and starts(root) == tried
        started = c.post("/start")
        assert started.status_code == 200 and started.json()["up"]
        restarted = c.post("/restart")
        assert restarted.status_code == 200 and restarted.json()["up"] and restarted.json()["pid"] != started.json()["pid"]
        assert restarted.json()["restarts"] == 0  # asked for: not counted as a crash


def test_stop_sh_by_hand_is_not_undone(root):
    with keeper(root) as c:
        first = until(c, lambda s: s["up"])
        (root / ".keeper-stopped").touch()  # what ./stop.sh does, before it ends the API
        os.kill(first["pid"], signal.SIGTERM)
        assert until(c, lambda s: s["state"] == "stopped")["restarts"] == 0
        (root / ".keeper-stopped").unlink()  # what ./start.sh does
        assert until(c, lambda s: s["up"])["restarts"] == 0


def test_the_key_is_always_needed(root, monkeypatch):
    with keeper(root, api_key="secret") as c:
        bare = TestClient(c.app)  # sends no key at all
        assert bare.get("/status").status_code == 401 and bare.post("/stop").status_code == 401
        for wrong in ({"X-API-Key": ""}, {"X-API-Key": "guess"}):
            assert c.get("/status", headers=wrong).status_code == 401 and c.post("/stop", headers=wrong).status_code == 401
        assert c.get("/status").status_code == 200 and c.get("/status", headers={"Authorization": "Bearer secret"}).status_code == 200
    with pytest.raises(ValueError):
        create_keeper_app(Keeper(root), "")  # no keeper without a key, not even on 127.0.0.1
    from app import keeper as module
    monkeypatch.setattr(module, "load", lambda: type("S", (), {"host": "127.0.0.1", "port": 8200, "api_key": ""})())
    with pytest.raises(SystemExit, match="INVOICE_API_KEY"):
        module.main()
