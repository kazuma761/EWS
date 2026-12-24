import logging

import uvicorn

from .main import create_app
from .settings import load

settings = load()
if settings.host not in ("127.0.0.1", "localhost") and not settings.api_key:
    raise SystemExit("server.host opens the API to the network. Set INVOICE_API_KEY=<a long random text> in .env first.")
logging.basicConfig(level=logging.WARNING)
print(f"Invoice API: http://{settings.host}:{settings.port}   routes: /docs   model: {settings.model_url}", flush=True)
uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")
