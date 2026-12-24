"""Keeps the invoice API running, and lets other programs start, stop and restart it. It runs beside the API, on the
next port (8201 for 8200), and restarts the API when its process ends or it stops answering.

  GET  /status    up or down, since when, how many restarts, the last problem and what to do about it
  POST /start     start it (also after a crash loop) and wait until it answers
  POST /stop      stop it; it stays stopped, also after a reboot, until /start
  POST /restart   stop it and start it again

  .venv/bin/python -m app.keeper [--own]       or as a service: deploy/install-keeper.sh
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .settings import ROOT, key_matches, load

CHECK_EVERY = 15  # seconds between two health checks
ANSWER_WITHIN = 5  # seconds a health check waits for an answer
MISSES = 3  # health checks in a row without an answer: the API hangs, and is restarted
CRASHES, WINDOW = 5, 600  # this many restarts within WINDOW seconds: a crash loop, the keeper stops restarting
START_WITHIN = 600  # seconds start.sh may take (--own loads the model first)
LOG_LINES = 20

MODEL_DOWN = "Nothing answers at"  # what start.sh says when the model server is down
FIXES = [  # (text in start.sh's output or the API's log, the problem, what to do)
    (MODEL_DOWN, "The model server is down, so the API cannot start.",
     "Start it: in ollama-webui run llamacpp/server/start.sh (or install the keeper with --own). "
     "The keeper starts the API by itself as soon as the model answers."),
    ("address already in use", "Port {port} is taken by another program.",
     "Find it with: ss -ltnp | grep :{port}. Stop it, or set another server.port in config.local.yaml, then POST /start."),
    ("Python 3.11 or newer", "Python 3.11 or newer is missing.", "Install Python 3.11 or newer, then POST /start."),
    ("No module named", "A Python package is missing.", "Run .venv/bin/pip install -r requirements.txt, then POST /start."),
    ("Set INVOICE_API_KEY", "server.host opens the API to the network, but no key is set.",
     "Put INVOICE_API_KEY=<a long random text> in .env, then POST /start."),
]


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (ProcessLookupError, PermissionError, FileNotFoundError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"  # a zombie has ended


class Keeper:
    def __init__(self, root: Path = ROOT, start: list[str] | None = None, port: int = 8200, every: float = CHECK_EVERY,
                 answer_within: float = ANSWER_WITHIN, misses: int = MISSES, crashes: int = CRASHES, window: float = WINDOW):
        self.root, self.port, self.every = root, port, every
        self.command = start or ["./start.sh"]
        self.answer_within, self.misses_allowed, self.crashes, self.window = answer_within, misses, crashes, window
        self.health = f"http://127.0.0.1:{port}/health"
        self.marker = root / ".keeper-stopped"  # an asked-for stop outlives a restart of the keeper or the machine
        self.state, self.since, self.model = "stopped", None, ""
        self.problem = self.fix = ""
        self.restarts, self.recent, self.last_restart = 0, deque(), None
        self.missed = 0
        self.lock = asyncio.Lock()
        self._http = httpx.AsyncClient(timeout=answer_within, trust_env=False)

    # what it says
    def status(self) -> dict[str, Any]:
        pid = self.pid()
        return {
            "state": self.state, "up": self.state == "running", "model": self.model, "pid": pid,
            "api": f"http://127.0.0.1:{self.port}", "since": self.since, "restarts": self.restarts,
            "last_restart": self.last_restart, "problem": self.problem, "fix": self.fix,
            "log": self.log() if self.problem else [],
        }

    def log(self) -> list[str]:
        try:
            return (self.root / "invoice-api.log").read_text(errors="replace").splitlines()[-LOG_LINES:]
        except FileNotFoundError:
            return []

    def note(self, text: str) -> None:
        line = f"{now()}  {text}"
        print(line, flush=True)
        with (self.root / "keeper.log").open("a") as file:
            file.write(line + "\n")

    def pid(self) -> int | None:
        try:
            pid = int((self.root / ".pid").read_text().strip())
        except (FileNotFoundError, ValueError):
            return None
        try:
            ours = b"app" in Path(f"/proc/{pid}/cmdline").read_bytes()  # not a later program that got the same number
        except FileNotFoundError:
            return None
        return pid if ours and alive(pid) else None

    # what it does
    async def answers(self) -> bool:
        """Is the API answering? Notes what it says of the model."""
        try:
            answer = await self._http.get(self.health)
            body = answer.json()
        except (httpx.HTTPError, ValueError):
            return False
        if body.get("ok"):
            self.model, self.problem, self.fix = "ready", "", ""
        else:
            self.model = str(body.get("model") or "not ready")
            self.problem = f"The API is up, but the model does not answer it: {self.model}"
            self.fix = body.get("fix") or "Start the model server: in ollama-webui run llamacpp/server/start.sh."
        return True

    async def start(self, why: str) -> None:
        if self.state != "waiting":  # while the model server is down it stays "waiting", also between two tries
            self.state = "starting"
        self.missed = 0
        quiet = self.state == "waiting"  # tried again every check while the model server is down: said once, not each time
        if not quiet:
            self.note(f"starting the API ({why})")
        try:
            run = await asyncio.create_subprocess_exec(*self.command, cwd=self.root, stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.STDOUT)
            said = (await asyncio.wait_for(run.communicate(), START_WITHIN))[0].decode(errors="replace")
            ok = run.returncode == 0
        except asyncio.TimeoutError:
            run.kill()
            said, ok = f"start.sh took more than {START_WITHIN} s.", False
        except asyncio.CancelledError:  # the keeper itself is being stopped: leave nothing half started
            run.kill()
            await run.wait()
            raise
        except OSError as exc:
            said, ok = f"Could not run {self.command[0]}: {exc}", False
        if ok and self.pid() and await self.answers():
            self.state, self.since = "running", now()
            self.note("the API is up" + (f"; {self.problem}" if self.problem else ""))
            return
        text = said + "\n" + "\n".join(self.log())
        for found, problem, fix in FIXES:
            if found.lower() in text.lower():
                self.problem, self.fix = problem.format(port=self.port), fix.format(port=self.port)
                break
        else:
            self.problem = "The API did not start."
            self.fix = "Read the log lines below, fix the cause, then POST /start."
        self.state = "waiting" if MODEL_DOWN in said else "down"  # waiting: started again as soon as the model is back
        self.model = "down" if MODEL_DOWN in said else self.model
        if not (quiet and self.state == "waiting"):
            self.note(f"the API did not start: {self.problem}")

    async def stop(self) -> None:
        pid = self.pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
            for _ in range(100):  # 10 s to finish, then it is killed
                if not alive(pid):
                    break
                await asyncio.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
        (self.root / ".pid").unlink(missing_ok=True)

    async def restart(self, why: str) -> None:
        """Restarted by the keeper itself, when it found the API ended or hung. A crash loop stops it."""
        moment = time.monotonic()
        while self.recent and moment - self.recent[0] > self.window:
            self.recent.popleft()
        if len(self.recent) >= self.crashes:
            self.state = "failing"
            self.problem = (f"It stopped working {len(self.recent)} times in {self.window / 60:.0f} minutes, so the keeper "
                            f"stopped restarting it. Last: {why} {self.problem}").strip()
            if not self.fix or self.fix.startswith("Read the log"):
                self.fix = "Read the log lines below, fix the cause, then POST /start."
            self.note(f"crash loop, not restarting any more: {why}")
            return
        self.recent.append(moment)
        self.restarts += 1
        self.last_restart = {"at": now(), "reason": why}
        self.note(f"restarting the API: {why}")
        await self.stop()
        await self.start(why)

    async def check(self) -> None:
        if self.marker.exists():  # POST /stop, or ./stop.sh by hand
            if self.state != "stopped" and not self.pid():
                self.state, self.since, self.problem, self.fix = "stopped", now(), "", ""
                self.note("the API was stopped (./stop.sh); not restarted until POST /start or ./start.sh")
            return
        if self.state in ("failing", "starting"):
            return
        if not self.pid():
            if self.state in ("waiting", "stopped"):  # the model server was down, or ./start.sh took the stop back
                await self.start("waiting for the model server" if self.state == "waiting" else "the stop was taken back")
            else:
                await self.restart("The API process ended." if self.state == "running" else "It did not start.")
            return
        if await self.answers():
            self.missed = 0
            if self.state != "running":
                self.state, self.since = "running", self.since or now()
            return
        self.missed += 1
        if self.missed >= self.misses_allowed:
            await self.restart(f"It did not answer {self.missed} health checks in a row ({self.answer_within:g} s each): it hung.")

    async def run(self) -> None:
        async with self.lock:
            if self.marker.exists():
                self.note("asked to stay stopped (POST /start starts it)")
            elif self.pid() and await self.answers():
                self.state, self.since = "running", now()
                self.note(f"found the API running (pid {self.pid()})")
            else:
                await self.start("the keeper started")
        while True:
            await asyncio.sleep(self.every)
            async with self.lock:
                try:
                    await self.check()
                except Exception as exc:  # the keeper must not stop keeping
                    self.note(f"check failed: {type(exc).__name__}: {exc}")

    # what it is asked
    async def asked_start(self) -> None:
        async with self.lock:
            self.marker.unlink(missing_ok=True)
            self.recent.clear()  # a person looked: the crash loop count starts again
            if self.pid() and await self.answers():
                self.state = "running"
                return
            await self.stop()
            await self.start("asked to start")

    async def asked_stop(self) -> None:
        async with self.lock:
            self.marker.touch()
            await self.stop()
            self.state, self.since, self.problem, self.fix = "stopped", now(), "", ""
            self.note("stopped, as asked")

    async def asked_restart(self) -> None:
        async with self.lock:
            self.marker.unlink(missing_ok=True)
            self.recent.clear()
            self.note("restarting, as asked")
            await self.stop()
            await self.start("asked to restart")

    async def close(self) -> None:
        await self._http.aclose()


def create_keeper_app(keeper: Keeper, api_key: str) -> FastAPI:
    if not api_key:  # it can stop the API: without a key any local user, or a web page open on this machine, could
        raise ValueError("The keeper needs a key (INVOICE_API_KEY).")
    @asynccontextmanager
    async def life(_: FastAPI):
        task = asyncio.create_task(keeper.run())
        yield
        task.cancel()
        await keeper.close()

    app = FastAPI(title="Invoice API keeper", version="1.0", lifespan=life, description=__doc__)

    def allowed(request: Request) -> None:
        if not key_matches(request.headers, api_key):
            raise HTTPException(401, "An API key is needed: send it as the X-API-Key header.")

    guard = [Depends(allowed)]

    def answer() -> JSONResponse:  # 200 when the API is running after the action, 503 (with what to do) when not
        status = keeper.status()
        return JSONResponse(status, status_code=200 if status["up"] or status["state"] == "stopped" else 503)

    @app.get("/status", dependencies=guard)
    async def status() -> dict[str, Any]:
        """Always 200: `state` is running, starting, waiting (for the model server), down, failing (a crash loop: needs
        POST /start) or stopped. `problem` and `fix` say what is wrong and what to do; `log` has the API's last lines."""
        return keeper.status()

    @app.post("/start", dependencies=guard)
    async def start() -> JSONResponse:
        """Starts the API and waits until it answers: 200 running, 503 with `problem` and `fix` when it did not start."""
        await keeper.asked_start()
        return answer()

    @app.post("/stop", dependencies=guard)
    async def stop() -> JSONResponse:
        """Stops the API. It stays stopped, also after a restart of the keeper or the machine, until POST /start."""
        await keeper.asked_stop()
        return answer()

    @app.post("/restart", dependencies=guard)
    async def restart() -> JSONResponse:
        """Stops the API and starts it again: 200 running, 503 with `problem` and `fix` when it did not start."""
        await keeper.asked_restart()
        return answer()

    return app


def main() -> None:
    import uvicorn

    settings = load()
    host, port = settings.host, int(os.environ.get("KEEPER_PORT") or settings.port + 1)
    if not settings.api_key:  # also on 127.0.0.1: a web page in a browser here could otherwise POST /stop
        raise SystemExit("The keeper can stop and start the API, so it needs a key. Set INVOICE_API_KEY=<a long random text> in .env first.")
    command = ["./start.sh", *(["--own"] if "--own" in sys.argv[1:] else [])]
    keeper = Keeper(ROOT, command, settings.port)
    print(f"Invoice API keeper: http://{host}:{port}   (/status, /start, /stop, /restart)   keeps: {keeper.health}", flush=True)
    uvicorn.run(create_keeper_app(keeper, settings.api_key), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
