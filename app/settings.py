"""config.local.yaml (or config.yaml), with what .env or the environment overrides."""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Settings:
    company_name: str = ""
    gstins: list[str] = field(default_factory=list)
    host: str = "127.0.0.1"
    port: int = 8200
    max_upload_mb: int = 25
    api_key: str = ""
    caller_keys: dict[str, str] = field(default_factory=dict)  # name -> key, from the INVOICE_KEY_<name> lines
    model_url: str = "http://127.0.0.1:8101"
    model_name: str = "gemma4:12b"
    model_key: str = ""
    sarvam_key: str = ""  # set: Indian-script names, addresses and item lines are put into English by Sarvam's cloud API
    parallel: int = 4
    context: int = 16384
    max_pages: int = 40
    image_side: int = 1600
    date_format: str = "%d-%b-%Y"
    old_after_days: int = 400
    data_dir: Path = ROOT / "data"


def _dotenv() -> dict[str, str]:
    file = ROOT / ".env"
    if not file.exists():
        return {}
    lines = (line.strip() for line in file.read_text(encoding="utf-8").splitlines())
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return {key.strip(): value.strip().strip("\"'") for key, value in pairs}


def load(path: Path | None = None) -> Settings:
    local = ROOT / "config.local.yaml"  # this machine's copy with the real company details; not in git
    raw = yaml.safe_load((path or (local if local.exists() else ROOT / "config.yaml")).read_text(encoding="utf-8")) or {}
    company, server, model, reading = (raw.get(k) or {} for k in ("company", "server", "model", "reading"))
    env = {**_dotenv(), **os.environ}
    default = Settings()
    return Settings(
        company_name=company.get("name") or "",
        gstins=[str(g).strip().upper() for g in company.get("gstins") or []],
        host=env.get("INVOICE_HOST") or server.get("host") or default.host,
        port=int(env.get("INVOICE_PORT") or server.get("port") or default.port),
        max_upload_mb=int(server.get("max_upload_mb") or default.max_upload_mb),
        api_key=env.get("INVOICE_API_KEY") or "",
        caller_keys={name.removeprefix("INVOICE_KEY_"): key for name, key in env.items() if name.startswith("INVOICE_KEY_") and key},
        model_url=(env.get("LLAMACPP_URL") or model.get("url") or default.model_url).rstrip("/"),
        model_name=model.get("name") or default.model_name,
        model_key=env.get("LLAMACPP_API_KEY") or "",
        sarvam_key=env.get("SARVAM_API_KEY") or "",
        parallel=max(1, int(env.get("INVOICE_PARALLEL") or model.get("parallel") or default.parallel)),
        context=int(env.get("INVOICE_CONTEXT") or model.get("context") or default.context),
        max_pages=int(reading.get("max_pages") or default.max_pages),
        image_side=int(env.get("INVOICE_IMAGE_SIDE") or reading.get("image_side") or default.image_side),
        date_format=reading.get("date_format") or default.date_format,
        old_after_days=int(reading.get("old_after_days") or default.old_after_days),
        data_dir=Path(env.get("INVOICE_DATA") or default.data_dir),
    )


def key_matches(headers: Mapping[str, str], key: str) -> bool:
    """The key sent as X-API-Key, or as Authorization: Bearer, compared in constant time. For the API and the keeper."""
    given = headers.get("x-api-key") or headers.get("authorization", "").removeprefix("Bearer ")
    return secrets.compare_digest(given.encode(), key.encode())
