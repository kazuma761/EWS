import logging

import uvicorn

from .main import create_app
from .settings import load

settings = load()
if not settings.api_key:  # also on 127.0.0.1: other users of this machine, or a web page open in a browser here, could
    raise SystemExit("The API needs a key. Set INVOICE_API_KEY=<a long random text> in .env (./start.sh makes one).")
logging.basicConfig(level=logging.WARNING)
print(f"Invoice API: http://{settings.host}:{settings.port}   routes: /docs   model: {settings.model_url}", flush=True)
uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")
