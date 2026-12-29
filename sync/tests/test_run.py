"""Orchestration tests for run.run()/run.main(): the browser automation
(browser_login, limesurvey_export) and the app API (AppClient) are mocked out
at the module boundary, while mapping.py and state_store.py run for real
against tmp_path so the persist-before-notify ordering and per-row error
handling are exercised end-to-end, the way they actually run in production."""
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from educamadrid_sync import run as run_module
from educamadrid_sync.app_client import AppClientError
from educamadrid_sync.mapping import MappingError

FIELD_MAPPING = {
    "response_id_column": "id",
    "columns": {
        "username": "Q01", "date": "Q02", "period": "Q03",
        "class_group": "Q04", "classroom": "Q05", "task_left": "Q06", "observations": "Q07",
    },
}
TEACHERS = [{"id": 1, "email": "ana.garcia@school.local"}]
TIMESLOTS = [{"id": 10, "weekday": "Thursday", "period_number": 3, "start_time": "11:10:00", "end_time": "12:05:00"}]


def _make_settings(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    field_mapping_path = tmp_path / "field_mapping.json"
    field_mapping_path.write_text(json.dumps(FIELD_MAPPING), encoding="utf-8")
    settings = SimpleNamespace(
        survey_url="https://formularios.educa.madrid.org/survey",
        educamadrid_username="user", educamadrid_password="pass", survey_id="42",
        app_api_url="https://app.example.test", sync_api_token="own-token",
        headless=True, data_dir=data_dir,
        pending_responses_path=data_dir / "pending_responses.json",
        imported_ids_path=data_dir / "imported_ids.json",
        pending_reasons_path=data_dir / "pending_reasons.json",
        log_path=data_dir / "sync.log",
        field_mapping_path=field_mapping_path,
    )
    settings.ensure_data_dir = lambda: None
    return settings


def _row(row_id="1", **overrides):
    row = {
        "id": row_id, "submitdate": "2026-03-05 10:00:00",
        "Q01": "ana.garcia", "Q02": "2026-03-05", "Q03": "11:10-12:05",
        "Q04": "2ESO A", "Q05": "101", "Q06": "Ejercicios del libro", "Q07": "",
    }
    row.update(overrides)
    return row


def _fake_app_client(create_absence_side_effect=None):
    client = MagicMock(name="AppClient")
    client.get_teachers.return_value = TEACHERS
    client.get_timeslots.return_value = TIMESLOTS
    if create_absence_side_effect is not None:
        client.create_absence.side_effect = create_absence_side_effect
    else:
        client.create_absence.return_value = {"id": 1}
    return client


def _run_with(tmp_path, rows, app_client, headless=True):
    settings = _make_settings(tmp_path)
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=rows), \
         patch("educamadrid_sync.run.AppClient", return_value=app_client):
        return run_module.run(), settings


# --- happy path ----------------------------------------------------------------


def test_run_happy_path_imports_complete_rows_and_persists_state(tmp_path):
    client = _fake_app_client()
    result, settings = _run_with(tmp_path, [_row()], client)

    assert result == {"fetched": 1, "complete": 1, "imported": 1, "pending": 0}
    client.create_absence.assert_called_once()
    assert client.create_absence.call_args.args[0]["external_ref"] == "1"  # makes a repeated import harmless (5.6)
    client.close.assert_called_once()

    assert json.loads(settings.pending_responses_path.read_text(encoding="utf-8")) == {}
    assert json.loads(settings.imported_ids_path.read_text(encoding="utf-8")) == {"imported_ids": ["1"]}


def test_run_skips_rows_without_a_submission_date(tmp_path):
    client = _fake_app_client()
    rows = [_row(row_id="1", submitdate="2026-03-05 10:00:00"), _row(row_id="2", submitdate="")]
    result, _ = _run_with(tmp_path, rows, client)

    assert result["fetched"] == 2
    assert result["complete"] == 1
    assert result["imported"] == 1
    client.create_absence.assert_called_once()


def test_run_with_zero_fetched_rows_does_not_crash(tmp_path):
    client = _fake_app_client()
    result, _ = _run_with(tmp_path, [], client)

    assert result == {"fetched": 0, "complete": 0, "imported": 0, "pending": 0}
    client.create_absence.assert_not_called()
    client.close.assert_called_once()


# --- per-row error handling ------------------------------------------------------


def test_run_leaves_row_pending_on_mapping_error(tmp_path):
    client = _fake_app_client()
    # Q01 references a teacher not present in TEACHERS -> MappingError inside map_response_to_absence.
    result, settings = _run_with(tmp_path, [_row(Q01="nobody")], client)

    assert result == {"fetched": 1, "complete": 1, "imported": 0, "pending": 1}
    client.create_absence.assert_not_called()
    pending = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
    assert "1" in pending


def test_run_leaves_row_pending_on_app_client_error(tmp_path):
    client = _fake_app_client(create_absence_side_effect=AppClientError("409 duplicate"))
    result, settings = _run_with(tmp_path, [_row()], client)

    assert result == {"fetched": 1, "complete": 1, "imported": 0, "pending": 1}
    pending = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
    assert "1" in pending


def test_run_continues_processing_remaining_rows_after_one_fails(tmp_path):
    def side_effect(payload):
        if payload["class_group"] == "FAILS":
            raise AppClientError("500 server error")
        return {"id": 1}

    client = _fake_app_client(create_absence_side_effect=side_effect)
    rows = [_row(row_id="1", Q04="FAILS"), _row(row_id="2", Q04="OK")]
    result, _ = _run_with(tmp_path, rows, client)

    assert result == {"fetched": 2, "complete": 2, "imported": 1, "pending": 1}
    assert client.create_absence.call_count == 2


def test_run_continues_after_a_row_with_a_missing_username(tmp_path):
    client = _fake_app_client()
    rows = [_row(row_id="1", Q01=None), _row(row_id="2")]
    result, settings = _run_with(tmp_path, rows, client)

    assert result == {"fetched": 2, "complete": 2, "imported": 1, "pending": 1}
    pending = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
    assert list(pending) == ["1"]


def test_run_continues_after_an_unexpected_error_on_one_row(tmp_path):
    def side_effect(payload):
        if payload["class_group"] == "BAD_RESPONSE":
            raise ValueError("the API answered with invalid JSON")
        return {"id": 1}

    client = _fake_app_client(create_absence_side_effect=side_effect)
    rows = [_row(row_id="1", Q04="BAD_RESPONSE"), _row(row_id="2", Q04="OK")]
    result, settings = _run_with(tmp_path, rows, client)

    assert result == {"fetched": 2, "complete": 2, "imported": 1, "pending": 1}
    client.close.assert_called_once()
    pending = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
    assert list(pending) == ["1"]
    imported = json.loads(settings.imported_ids_path.read_text(encoding="utf-8"))
    assert imported == {"imported_ids": ["2"]}


def test_run_stops_at_the_first_row_when_the_api_is_unreachable(tmp_path):
    """An outage is not the row's fault: trying every remaining row would only
    add one network timeout per row before reporting the same failure."""
    client = _fake_app_client(create_absence_side_effect=httpx.ConnectError("connection refused"))
    rows = [_row(row_id="1"), _row(row_id="2")]
    settings = _make_settings(tmp_path)
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=rows), \
         patch("educamadrid_sync.run.AppClient", return_value=client):
        with pytest.raises(httpx.ConnectError):
            run_module.run()

    assert client.create_absence.call_count == 1
    pending = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
    assert set(pending) == {"1", "2"}


def test_run_purges_text_fragment_saved_as_pending_by_an_earlier_version(tmp_path):
    """Such a fragment was persisted before the CSV parsing fix, and would stay
    in pending_responses.json forever because it never matches a real response."""
    settings = _make_settings(tmp_path)
    fragment_id = 'Muchas gracias"'
    fragment = {"id": fragment_id, "submitdate": "57.2", "Q01": None}
    settings.pending_responses_path.write_text(
        json.dumps({fragment_id: fragment, "7": _row(row_id="7")}), encoding="utf-8"
    )
    client = _fake_app_client()
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=[]), \
         patch("educamadrid_sync.run.AppClient", return_value=client):
        result = run_module.run()

    assert result == {"fetched": 0, "complete": 0, "imported": 1, "pending": 0}
    assert json.loads(settings.pending_responses_path.read_text(encoding="utf-8")) == {}
    imported = json.loads(settings.imported_ids_path.read_text(encoding="utf-8"))
    assert imported == {"imported_ids": ["7"]}


def test_run_pending_row_is_retried_on_a_later_call(tmp_path):
    """A row that failed to import must remain in pending_responses.json so the
    next scheduled run retries it, instead of silently being dropped."""
    settings = _make_settings(tmp_path)
    failing_client = _fake_app_client(create_absence_side_effect=AppClientError("503"))
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=[_row()]), \
         patch("educamadrid_sync.run.AppClient", return_value=failing_client):
        first_result = run_module.run()
    assert first_result["pending"] == 1

    succeeding_client = _fake_app_client()
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=[]), \
         patch("educamadrid_sync.run.AppClient", return_value=succeeding_client):
        second_result = run_module.run()
    # No new rows fetched this time, but the previously-pending one still gets retried.
    assert second_result == {"fetched": 0, "complete": 0, "imported": 1, "pending": 0}
    succeeding_client.create_absence.assert_called_once()


# --- persist-before-notify ordering -----------------------------------------------


def test_run_persists_pending_file_before_touching_the_app_api(tmp_path):
    settings = _make_settings(tmp_path)

    class OrderCheckingAppClient:
        def __init__(self, base_url, token):
            on_disk = json.loads(settings.pending_responses_path.read_text(encoding="utf-8"))
            assert "1" in on_disk, "pending_responses.json must be written before the app API client is constructed"

        def get_teachers(self):
            return TEACHERS

        def get_timeslots(self):
            return TIMESLOTS

        def create_absence(self, payload):
            return {"id": 1}

        def close(self):
            pass

    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=[_row()]), \
         patch("educamadrid_sync.run.AppClient", OrderCheckingAppClient):
        result = run_module.run()

    assert result["imported"] == 1


# --- volume: thousands of rows ----------------------------------------------------


def test_run_handles_thousands_of_rows(tmp_path):
    # NOTE: run() persists pending/imported state to disk on every single row
    # (see state_store.save_pending/save_imported_ids calls inside the loop in
    # run.py), so this is effectively O(n^2) I/O. 1000 rows already takes several
    # seconds; a truly production-sized batch (tens of thousands) would be a lot
    # slower than sync's ~90s HTTP timeout budget suggests it should be - see the
    # QA summary for details. Kept at 1000 to prove correctness at volume without
    # making the suite slow.
    ROW_COUNT = 1000
    client = _fake_app_client()
    rows = [_row(row_id=str(i), Q05=f"Room{i}") for i in range(1, ROW_COUNT + 1)]
    result, settings = _run_with(tmp_path, rows, client)

    assert result == {"fetched": ROW_COUNT, "complete": ROW_COUNT, "imported": ROW_COUNT, "pending": 0}
    assert client.create_absence.call_count == ROW_COUNT
    assert json.loads(settings.pending_responses_path.read_text(encoding="utf-8")) == {}
    imported_ids = json.loads(settings.imported_ids_path.read_text(encoding="utf-8"))["imported_ids"]
    assert len(imported_ids) == ROW_COUNT


# --- main() exit codes -------------------------------------------------------------


def test_main_exits_0_when_nothing_is_left_pending():
    with patch("educamadrid_sync.run.run", return_value={"fetched": 1, "complete": 1, "imported": 1, "pending": 0}):
        with pytest.raises(SystemExit) as exc_info:
            run_module.main()
    assert exc_info.value.code == 0


def test_main_exits_1_when_rows_are_left_pending():
    with patch("educamadrid_sync.run.run", return_value={"fetched": 1, "complete": 1, "imported": 0, "pending": 1}):
        with pytest.raises(SystemExit) as exc_info:
            run_module.main()
    assert exc_info.value.code == 1


def test_main_exits_2_when_run_raises_an_unhandled_exception():
    with patch("educamadrid_sync.run.run", side_effect=RuntimeError("browser crashed")):
        with pytest.raises(SystemExit) as exc_info:
            run_module.main()
    assert exc_info.value.code == 2


# --- the review list of the administrator (D-19) -----------------------------------


def test_run_keeps_why_each_response_stayed_pending_until_it_is_imported(tmp_path):
    def refuse(payload):
        if payload["external_ref"] == "1":
            raise AppClientError("409 x", 409, "COMMITMENT_REQUIRES_ADMIN", "Tiene una guardia", [31, 32])
        if payload["external_ref"] == "2":
            raise ValueError("invalid JSON")
        return {"id": 1}

    rows = [_row("1"), _row("2"), _row("3", Q01="nobody"), _row("4")]
    _, settings = _run_with(tmp_path, rows, _fake_app_client(create_absence_side_effect=refuse))
    reasons = json.loads(settings.pending_reasons_path.read_text(encoding="utf-8"))
    assert reasons["1"] == {"code": "COMMITMENT_REQUIRES_ADMIN", "detail": "Tiene una guardia", "assignment_ids": [31, 32]}
    assert (reasons["2"], reasons["3"]["code"], set(reasons)) == ({"code": "UNEXPECTED", "detail": None}, "MAPPING", {"1", "2", "3"})

    _run_with(tmp_path, [], _fake_app_client())
    assert list(json.loads(settings.pending_reasons_path.read_text(encoding="utf-8"))) == ["3"]


def test_an_answer_already_registered_as_an_identical_absence_is_done_with(tmp_path):
    """The same form sent twice. Were the second answer kept, it would come back by itself the
    day somebody cancels the absence of the first (D-29)."""
    refused = AppClientError("409", 409, "DUPLICATE_ABSENCE", "Ya existe")
    client = _fake_app_client(create_absence_side_effect=[{"id": 1}, refused])
    result, settings = _run_with(tmp_path, [_row("101"), _row("102")], client)
    assert (result["imported"], result["pending"]) == (2, 0)
    assert json.loads(settings.pending_responses_path.read_text(encoding="utf-8")) == {}
    assert json.loads(settings.imported_ids_path.read_text(encoding="utf-8")) == {"imported_ids": ["101", "102"]}


# --- 030, R2-05: the reasons survive an API that stops answering --------------------


def _run_until_it_fails(tmp_path, rows, client, error):
    settings = _make_settings(tmp_path)
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login", return_value={"cookies": []}), \
         patch("educamadrid_sync.run.limesurvey_export.fetch_responses", return_value=rows), \
         patch("educamadrid_sync.run.AppClient", return_value=client):
        with pytest.raises(error):
            run_module.run()
    return settings, json.loads(settings.pending_reasons_path.read_text(encoding="utf-8"))


def _refuse_then(error):
    def answer(payload):
        if payload["external_ref"] == "1":
            raise AppClientError("409 x", 409, "COMMITMENT_REQUIRES_ADMIN", "Tiene una guardia", [31])
        raise error
    return answer


def test_an_outage_halfway_keeps_the_reasons_already_known(tmp_path):
    client = _fake_app_client(_refuse_then(httpx.ConnectError("refused")))
    _, reasons = _run_until_it_fails(tmp_path, [_row(row_id=str(i)) for i in range(1, 5)], client, httpx.ConnectError)
    assert reasons == {"1": {"code": "COMMITMENT_REQUIRES_ADMIN", "detail": "Tiene una guardia", "assignment_ids": [31]}}
    client.close.assert_called_once()


def test_a_slow_answer_leaves_that_response_pending_and_goes_on(tmp_path):
    def answer(payload):
        if payload["external_ref"] == "1":
            raise httpx.ReadTimeout("slow")
        return {"id": 1}
    result, settings = _run_with(tmp_path, [_row(row_id="1"), _row(row_id="2")], _fake_app_client(answer))
    assert result == {"fetched": 2, "complete": 2, "imported": 1, "pending": 1}
    assert json.loads(settings.pending_reasons_path.read_text(encoding="utf-8")) == {"1": {"code": "NO_ANSWER", "detail": None}}


def test_it_does_not_insist_forever_on_an_api_that_never_answers(tmp_path):
    client = _fake_app_client(httpx.ReadTimeout("slow"))
    _, reasons = _run_until_it_fails(tmp_path, [_row(row_id=str(i)) for i in range(1, 7)], client, httpx.ReadTimeout)
    assert client.create_absence.call_count == run_module.MAX_UNANSWERED == len(reasons)


# --- 030, R2-09: one run at a time, whoever starts it --------------------------------


def test_a_run_started_elsewhere_stops_this_one_before_it_does_anything(tmp_path):
    settings = _make_settings(tmp_path)
    (settings.data_dir / "run.lock").touch()
    with patch("educamadrid_sync.run.get_settings", return_value=settings), \
         patch("educamadrid_sync.run.browser_login.login") as login:
        with pytest.raises(run_module.state_store.AlreadyRunning):
            run_module.run()
        with pytest.raises(SystemExit) as exc_info:
            run_module.main()
    login.assert_not_called()
    assert exc_info.value.code == 3 and (settings.data_dir / "run.lock").exists()  # the lock of the other one


def test_the_lock_is_released_after_a_run_and_after_a_failure(tmp_path):
    _, settings = _run_with(tmp_path, [_row()], _fake_app_client())
    assert not (settings.data_dir / "run.lock").exists()
    settings, _ = _run_until_it_fails(tmp_path, [_row(row_id="2")], _fake_app_client(httpx.ConnectError("x")), httpx.ConnectError)
    assert not (settings.data_dir / "run.lock").exists()


def test_of_two_that_find_a_stale_lock_only_one_goes_on(tmp_path):
    """The second one judged the lock before the first one replaced it."""
    lock, store = tmp_path / "run.lock", run_module.state_store
    lock.touch()
    os.utime(lock, (0, 0))
    real, first = os.rename, []

    def rename(source, target):
        if not first:
            first.append(store.only_run(lock))
            first[0].__enter__()
        real(source, target)

    with patch.object(store.os, "rename", side_effect=rename), pytest.raises(store.AlreadyRunning):
        with store.only_run(lock):
            pass
    assert lock.exists()
    first[0].__exit__(None, None, None)
    assert list(tmp_path.iterdir()) == []


def test_a_run_that_went_on_for_too_long_keeps_the_lock_of_the_next_one(tmp_path):
    lock, store = tmp_path / "run.lock", run_module.state_store
    with store.only_run(lock):
        os.utime(lock, (0, 0))
        following = store.only_run(lock)
        following.__enter__()
    assert lock.exists()
    following.__exit__(None, None, None)
    assert not lock.exists()


def test_the_lock_of_a_process_that_died_expires(tmp_path):
    lock = _make_settings(tmp_path).data_dir / "run.lock"
    lock.touch()
    old = time.time() - run_module.state_store.STALE_LOCK_SECONDS - 60
    os.utime(lock, (old, old))
    assert _run_with(tmp_path, [_row()], _fake_app_client())[0]["imported"] == 1
