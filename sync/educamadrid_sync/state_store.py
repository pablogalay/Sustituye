import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


# A run never lasts this long: a lock older than this belongs to a process that died.
STALE_LOCK_SECONDS = 30 * 60


class AlreadyRunning(RuntimeError):
    """Another run is using the files of data/."""


@contextmanager
def only_run(path: Path):
    """One run at a time, whoever starts it: the button, the scheduled task, run_sync.ps1 or the
    command line (R2-09). A file, and not a lock of the operating system, because the container
    and the computer share data/ through a mounted folder."""
    mine = uuid.uuid4().hex
    _discard_stale(path, path.with_name(f"{path.name}.{mine}"))
    try:
        with open(path, "x", encoding="ascii") as lock:
            lock.write(mine)
    except FileExistsError:
        raise AlreadyRunning("Another sync run is in progress") from None
    try:
        yield
    finally:
        # Not the one of whoever took over from a run that went on for too long.
        if path.exists() and path.read_text(encoding="ascii") == mine:
            path.unlink(missing_ok=True)


def _discard_stale(path: Path, aside: Path) -> None:
    """Moves the lock away before judging it again: of two processes that find it stale at once,
    only one can move it, and one that moves a new lock by mistake gives it back."""
    def stale(lock: Path) -> bool:
        return time.time() - lock.stat().st_mtime > STALE_LOCK_SECONDS

    try:
        if not stale(path):
            return
        os.rename(path, aside)
    except FileNotFoundError:
        return
    if not stale(aside):
        os.rename(aside, path)
        raise AlreadyRunning("Another sync run is in progress")
    logger.warning("Ignoring the lock of a run that never finished")
    aside.unlink(missing_ok=True)


def _write(path: Path, data: dict) -> None:
    """Whole or not at all: another request may be reading it, and a run may die here."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def load_pending(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_pending(path: Path, pending: dict[str, dict]) -> None:
    _write(path, pending)


def load_imported_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data.get("imported_ids", []))


def save_imported_ids(path: Path, imported_ids: set[str]) -> None:
    _write(path, {"imported_ids": sorted(imported_ids)})


def load_reasons(path: Path) -> dict[str, dict]:
    """Why each pending response was not imported in the last run."""
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_reasons(path: Path, reasons: dict[str, dict]) -> None:
    _write(path, reasons)


def review_list(pending: dict[str, dict], reasons: dict[str, dict], columns: dict[str, str]) -> list[dict]:
    """What an administrator needs to resolve each pending response, and no more: neither the
    task nor the observations."""
    listed = []
    for response_id, row in sorted(pending.items(), key=lambda item: int(item[0]) if item[0].isdigit() else 0):
        fields = {name: str(row.get(columns.get(name)) or "").strip() or None for name in ("username", "date", "period", "class_group")}
        reason = reasons.get(response_id) or {"code": "NOT_TRIED", "detail": None}
        listed.append({"response_id": response_id, **fields, "code": reason["code"], "detail": reason.get("detail"),
                       "assignment_ids": reason.get("assignment_ids") or []})
    return listed


def merge_new_rows(
    rows: list[dict],
    response_id_column: str,
    pending: dict[str, dict],
    imported_ids: set[str],
) -> dict[str, dict]:
    """Add freshly fetched rows to the pending set, skipping anything already
    imported in a previous run. Returns a new dict; does not mutate `pending`."""
    merged = dict(pending)
    added = 0
    for row in rows:
        response_id = str(row.get(response_id_column, "")).strip()
        if not response_id:
            logger.warning("Skipping a response row with no %s column", response_id_column)
            continue
        if response_id in imported_ids:
            continue
        if response_id not in merged:
            added += 1
        merged[response_id] = row
    logger.info("Merged %d new response(s) into the pending set (%d total pending)", added, len(merged))
    return merged


def drop_malformed_rows(pending: dict[str, dict]) -> dict[str, dict]:
    """Remove entries whose id is not a LimeSurvey response number. These are
    pieces of free text that a CSV parsing error once turned into fake rows; they
    can never be imported and no later export would replace them. Returns a new
    dict; does not mutate `pending`."""
    cleaned = {}
    for response_id, row in pending.items():
        if response_id.isdigit():
            cleaned[response_id] = row
        else:
            logger.warning("Discarding malformed pending row with id %r", response_id)
    return cleaned


def mark_imported(
    response_id: str,
    pending: dict[str, dict],
    imported_ids: set[str],
) -> tuple[dict[str, dict], set[str]]:
    """Remove a successfully-imported response from pending and add it to the
    imported ledger. Returns new (pending, imported_ids); does not mutate inputs."""
    new_pending = {k: v for k, v in pending.items() if k != response_id}
    new_imported_ids = set(imported_ids) | {response_id}
    return new_pending, new_imported_ids
