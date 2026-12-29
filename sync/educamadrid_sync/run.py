import logging
import sys

import httpx

from . import browser_login, limesurvey_export, mapping, state_store
from .app_client import AppClient, AppClientError
from .settings import get_settings

logger = logging.getLogger(__name__)


def _configure_logging(log_path) -> None:
    handlers = [logging.StreamHandler(sys.stdout), logging.FileHandler(log_path, encoding="utf-8")]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    # Playwright/httpx are chatty at INFO; keep the sync's own logging readable.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def run() -> dict:
    settings = get_settings()
    settings.ensure_data_dir()
    _configure_logging(settings.log_path)

    logger.info("Starting EducaMadrid substitution sync")

    storage_state = browser_login.login(
        settings.survey_url, settings.educamadrid_username, settings.educamadrid_password, headless=settings.headless
    )
    rows = limesurvey_export.fetch_responses(
        storage_state, settings.survey_url, settings.survey_id, headless=settings.headless
    )
    complete_rows = [row for row in rows if mapping.is_response_complete(row)]
    logger.info(
        "%d of %d fetched responses are complete; %d still in progress and skipped",
        len(complete_rows), len(rows), len(rows) - len(complete_rows),
    )

    field_mapping = mapping.load_field_mapping(settings.field_mapping_path)
    response_id_column = field_mapping["response_id_column"]

    pending = state_store.load_pending(settings.pending_responses_path)
    imported_ids = state_store.load_imported_ids(settings.imported_ids_path)

    # Persist fetched responses to the local pending file *before* touching the
    # app API, so a later failure never loses data already pulled from EducaMadrid.
    pending = state_store.merge_new_rows(complete_rows, response_id_column, pending, imported_ids)
    pending = state_store.drop_malformed_rows(pending)
    state_store.save_pending(settings.pending_responses_path, pending)

    client = AppClient(settings.app_api_url, settings.sync_api_token)
    teacher_lookup = mapping.build_teacher_lookup(client.get_teachers())
    timeslot_lookup = mapping.build_timeslot_lookup(client.get_timeslots())

    imported_count = 0
    error_count = 0
    reasons = {}  # of this run: what the administrator reviews (D-19)
    for response_id, row in list(pending.items()):
        try:
            payload = mapping.map_response_to_absence(row, field_mapping, teacher_lookup, timeslot_lookup)
            # The API uses it as the idempotency key: if this run dies between its answer and the
            # ledger below, the next one gets the same absence instead of a second one (5.6).
            try:
                client.create_absence({**payload, "external_ref": response_id})
            except AppClientError as exc:
                # The same form sent twice: what it asks for is registered. Kept pending, it
                # would come back by itself the day somebody cancels that absence (D-29).
                if exc.code != "DUPLICATE_ABSENCE":
                    raise
                logger.info("Response %s repeats an absence already registered", response_id)
        except (mapping.MappingError, AppClientError) as exc:
            logger.warning("Leaving response %s pending: %s", response_id, exc)
            if isinstance(exc, AppClientError):
                reasons[response_id] = {"code": exc.code or f"HTTP_{exc.status}", "detail": exc.detail, "assignment_ids": exc.assignment_ids}
            else:
                reasons[response_id] = {"code": "MAPPING", "detail": str(exc)}
            error_count += 1
            continue
        except httpx.TransportError:
            # The API is unreachable, so every remaining row would fail the same way.
            raise
        except Exception:
            logger.exception("Leaving response %s pending after an unexpected error", response_id)
            reasons[response_id] = {"code": "UNEXPECTED", "detail": None}
            error_count += 1
            continue

        pending, imported_ids = state_store.mark_imported(response_id, pending, imported_ids)
        state_store.save_pending(settings.pending_responses_path, pending)
        state_store.save_imported_ids(settings.imported_ids_path, imported_ids)
        imported_count += 1

    client.close()
    state_store.save_reasons(settings.pending_reasons_path, reasons)

    logger.info(
        "Sync finished: %d fetched (%d complete), %d imported, %d left pending",
        len(rows), len(complete_rows), imported_count, error_count,
    )
    return {
        "fetched": len(rows),
        "complete": len(complete_rows),
        "imported": imported_count,
        "pending": error_count,
    }


def main() -> None:
    try:
        result = run()
        sys.exit(1 if result["pending"] else 0)
    except Exception:
        logger.exception("EducaMadrid sync failed")
        sys.exit(2)


if __name__ == "__main__":
    main()
