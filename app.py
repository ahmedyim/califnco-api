"""
Califnco notifications service.

Runs the Firestore listeners in notification.py that send order and service
notifications. The daily product post is not part of this service.

Run from the automation folder:
    uvicorn app:app --port 8000
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

# Load .env before notification.py reads its settings.
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

from fastapi import FastAPI  # noqa: E402

import notification  # noqa: E402

log = logging.getLogger("app")

listeners = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Keep the returned handles in memory, or Firestore stops listening.
    listeners.extend(notification.start_listeners())
    log.info("Notifications service started with %d listeners.", len(listeners))
    yield
    for handle in listeners:
        handle.unsubscribe()
    log.info("Notifications service stopped.")


app = FastAPI(title="Califnco notifications", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "listeners": len(listeners)}
