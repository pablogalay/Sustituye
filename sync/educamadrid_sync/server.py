import hmac
import logging
import os
import threading

from fastapi import FastAPI, Header, HTTPException

from .run import run

logger = logging.getLogger(__name__)

app = FastAPI(title="EducaMadrid sync trigger")

# The button and the scheduled task may arrive at once, and a run reads and rewrites the files of
# data/. Per process: the container runs a single worker (Dockerfile).
_running = threading.Lock()


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/run")
def trigger_run(x_sync_token: str | None = Header(default=None, alias="X-Sync-Token")):
    """Runs the EducaMadrid sync on demand. Only reachable from the internal Docker
    network (no published host port); the shared token is an extra layer of defense
    since this endpoint drives browser automation with real EducaMadrid credentials."""
    expected = os.getenv("SYNC_TRIGGER_TOKEN", "").strip()
    if not expected:
        raise HTTPException(500, "SYNC_TRIGGER_TOKEN is not configured on the sync service")
    if not hmac.compare_digest((x_sync_token or "").encode(), expected.encode()):
        raise HTTPException(403, "Invalid sync trigger token")
    if not _running.acquire(blocking=False):
        raise HTTPException(409, "Another sync run is in progress")
    try:
        return run()
    except Exception as exc:
        # The cause may quote answers or addresses: it stays in this service's log.
        logger.exception("Triggered sync run failed")
        raise HTTPException(500, "Sync run failed; see the log of the sync service") from exc
    finally:
        _running.release()
