import hmac
import logging
import os
import threading

from fastapi import FastAPI, Header, HTTPException

from . import mapping, state_store
from .run import run
from .settings import get_files

logger = logging.getLogger(__name__)

app = FastAPI(title="EducaMadrid sync trigger")

# The button and the scheduled task may arrive at once, and a run reads and rewrites the files of
# data/. This one is per process and answers before anything starts; state_store.only_run also
# sees the runs started outside this container.
_running = threading.Lock()


@app.get("/health")
def health():
    return {"ok": True}


def _require_token(x_sync_token: str | None) -> None:
    expected = os.getenv("SYNC_TRIGGER_TOKEN", "").strip()
    if not expected:
        raise HTTPException(500, "SYNC_TRIGGER_TOKEN is not configured on the sync service")
    if not hmac.compare_digest((x_sync_token or "").encode(), expected.encode()):
        raise HTTPException(403, "Invalid sync token")


@app.get("/pending")
def pending_responses(x_sync_token: str | None = Header(default=None)):
    """The answers waiting for an administrator, with the reason (D-19). Only reads data/."""
    _require_token(x_sync_token)
    files = get_files()  # a school without EducaMadrid account has an empty list, not an error
    pending = state_store.load_pending(files.pending_responses_path)
    if not pending:
        return []
    columns = mapping.load_field_mapping(files.field_mapping_path)["columns"]
    return state_store.review_list(pending, state_store.load_reasons(files.pending_reasons_path), columns)


@app.post("/run")
def trigger_run(x_sync_token: str | None = Header(default=None, alias="X-Sync-Token")):
    """Runs the EducaMadrid sync on demand. Only reachable from the internal Docker
    network (no published host port); the shared token is an extra layer of defense
    since this endpoint drives browser automation with real EducaMadrid credentials."""
    _require_token(x_sync_token)
    if not _running.acquire(blocking=False):
        raise HTTPException(409, "Another sync run is in progress")
    try:
        return run()
    except state_store.AlreadyRunning:
        raise HTTPException(409, "Another sync run is in progress") from None
    except Exception as exc:
        # The cause may quote answers or addresses: it stays in this service's log.
        logger.exception("Triggered sync run failed")
        raise HTTPException(500, "Sync run failed; see the log of the sync service") from exc
    finally:
        _running.release()
