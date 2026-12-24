import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import threading
import time

import pytest
import uvicorn

from fake_llama import app as fake


@pytest.fixture(scope="session")
def model():
    """The stand-in llama-server, for every test file."""
    server = uvicorn.Server(uvicorn.Config(fake, port=0, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
