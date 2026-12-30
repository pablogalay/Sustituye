from educamadrid_sync.state_store import (
    drop_malformed_rows,
    load_imported_ids,
    load_pending,
    mark_imported,
    merge_new_rows,
    review_list,
    save_imported_ids,
    save_pending,
)


def test_merge_new_rows_adds_new_and_skips_already_imported():
    rows = [{"id": "1", "x": "a"}, {"id": "2", "x": "b"}, {"id": "3", "x": "c"}]
    pending = merge_new_rows(rows, "id", pending={}, imported_ids={"2"})
    assert set(pending) == {"1", "3"}
    assert pending["1"] == {"id": "1", "x": "a"}


def test_merge_new_rows_is_idempotent_for_rows_already_pending():
    rows = [{"id": "1", "x": "a"}]
    first = merge_new_rows(rows, "id", pending={}, imported_ids=set())
    second = merge_new_rows(rows, "id", pending=first, imported_ids=set())
    assert second == {"1": {"id": "1", "x": "a"}}


def test_merge_new_rows_skips_rows_without_id():
    rows = [{"id": "", "x": "a"}, {"x": "b"}]
    pending = merge_new_rows(rows, "id", pending={}, imported_ids=set())
    assert pending == {}


def test_drop_malformed_rows_removes_only_ids_that_are_not_response_numbers():
    pending = {
        "228": {"x": "valid"},
        'Muchas gracias"': {"x": "text fragment"},
        '2. Hacer la ficha"': {"x": "fragment starting with a number"},
        "": {"x": "blank id"},
    }
    cleaned = drop_malformed_rows(pending)
    assert cleaned == {"228": {"x": "valid"}}
    # input is not mutated
    assert len(pending) == 4


def test_mark_imported_removes_from_pending_and_adds_to_ledger():
    pending = {"1": {"x": "a"}, "2": {"x": "b"}}
    imported_ids = {"9"}
    new_pending, new_imported_ids = mark_imported("1", pending, imported_ids)
    assert new_pending == {"2": {"x": "b"}}
    assert new_imported_ids == {"9", "1"}
    # inputs are not mutated
    assert pending == {"1": {"x": "a"}, "2": {"x": "b"}}
    assert imported_ids == {"9"}


def test_pending_roundtrip(tmp_path):
    path = tmp_path / "pending_responses.json"
    save_pending(path, {"1": {"x": "a"}})
    assert load_pending(path) == {"1": {"x": "a"}}


def test_pending_load_missing_file_returns_empty(tmp_path):
    assert load_pending(tmp_path / "missing.json") == {}


def test_imported_ids_roundtrip(tmp_path):
    path = tmp_path / "imported_ids.json"
    save_imported_ids(path, {"3", "1", "2"})
    assert load_imported_ids(path) == {"1", "2", "3"}


def test_imported_ids_load_missing_file_returns_empty_set(tmp_path):
    assert load_imported_ids(tmp_path / "missing.json") == set()


def test_review_list_has_what_identifies_a_response_and_not_its_task():
    columns = {"username": "Q1", "date": "Q2", "period": "Q3", "class_group": "Q4", "task_left": "Q5", "observations": "Q6"}
    row = {"Q1": "ana", "Q2": "2026-03-05", "Q3": "8:25-9:20", "Q4": None, "Q5": "private task", "Q6": "private note"}
    listed = review_list({"10": row, "9": row}, {"9": {"code": "MAPPING", "detail": "why"}}, columns)
    assert [item["response_id"] for item in listed] == ["9", "10"]
    assert listed[0] == {"response_id": "9", "username": "ana", "date": "2026-03-05", "period": "8:25-9:20", "class_group": None,
                         "code": "MAPPING", "detail": "why", "assignment_ids": []}
    assert listed[1]["code"] == "NOT_TRIED" and "private" not in str(listed)


def test_an_interrupted_write_keeps_the_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "pending.json"
    save_pending(path, {"1": {}})
    monkeypatch.setattr("educamadrid_sync.state_store.os.replace", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    try:
        save_pending(path, {"2": {}})
    except OSError:
        pass
    assert load_pending(path) == {"1": {}}
