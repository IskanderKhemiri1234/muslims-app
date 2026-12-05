"""Enzonic entry point: run API, dashboard and paper scheduler in one process."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402


if __name__ == "__main__":
    port = int(os.getenv("PORT") or os.getenv("SERVER_PORT") or "8000")
    uvicorn.run(
        "iskander_trade.api:app",
        host="0.0.0.0",
        port=port,
        workers=1,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
    )
