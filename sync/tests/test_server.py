"""Tests for the internal FastAPI trigger service (server.py): the health
check, and every branch of the token gate + error handling around /run."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from educamadrid_sync.server import app
from educamadrid_sync.state_store import AlreadyRunning

client = TestClient(app)


def test_health_returns_ok():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_run_returns_500_when_token_not_configured(monkeypatch):
    monkeypatch.delenv("SYNC_TRIGGER_TOKEN", raising=False)
    response = client.post("/run", headers={"X-Sync-Token": "anything"})
    assert response.status_code == 500
    assert "not configured" in response.json()["detail"]


def test_run_returns_500_when_token_configured_as_only_whitespace(monkeypatch):
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "   ")
    response = client.post("/run", headers={"X-Sync-Token": "anything"})
    assert response.status_code == 500


@pytest.mark.parametrize("header", [{}, {"X-Sync-Token": "wrong"}, {"X-Sync-Token": ""}, {"X-Sync-Token": "correct-token "}])
def test_run_returns_403_for_missing_or_wrong_token(monkeypatch, header):
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    response = client.post("/run", headers=header)
    assert response.status_code == 403


def test_run_returns_500_when_the_sync_itself_fails(monkeypatch):
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    with patch("educamadrid_sync.server.run", side_effect=RuntimeError("EducaMadrid login form changed")):
        response = client.post("/run", headers={"X-Sync-Token": "correct-token"})
    assert response.status_code == 500
    assert "login form changed" not in response.text  # the cause stays in the log
    # and the next run is not blocked by the failed one
    with patch("educamadrid_sync.server.run", return_value={}):
        assert client.post("/run", headers={"X-Sync-Token": "correct-token"}).status_code == 200


def test_run_returns_the_sync_result_on_success(monkeypatch):
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    fake_result = {"fetched": 3, "complete": 2, "imported": 2, "pending": 0}
    with patch("educamadrid_sync.server.run", return_value=fake_result):
        response = client.post("/run", headers={"X-Sync-Token": "correct-token"})
    assert response.status_code == 200
    assert response.json() == fake_result


def test_i09_a_second_simultaneous_run_is_refused(monkeypatch):
    """The button and the scheduled task at once: only one works on the files of data/."""
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    entered, release, results, calls = threading.Event(), threading.Event(), {}, []

    def slow_run():
        calls.append(1)
        entered.set()
        assert release.wait(20)
        return {"fetched": 0}

    def post(name):
        results[name] = client.post("/run", headers={"X-Sync-Token": "correct-token"}).status_code

    with patch("educamadrid_sync.server.run", side_effect=slow_run):
        first = threading.Thread(target=post, args=("first",), daemon=True)
        first.start()
        assert entered.wait(20)
        post("second")
        release.set()
        first.join(20)
    assert results == {"first": 200, "second": 409} and len(calls) == 1


def test_pending_needs_the_token_and_lists_the_reasons(monkeypatch, tmp_path):
    mapping_path = tmp_path / "field_mapping.json"
    mapping_path.write_text(json.dumps({"response_id_column": "id", "columns": {"username": "U", "task_left": "T"}}), encoding="utf-8")
    (tmp_path / "pending.json").write_text(json.dumps({"7": {"U": "ana", "T": "private task"}}), encoding="utf-8")
    settings = SimpleNamespace(field_mapping_path=mapping_path, pending_responses_path=tmp_path / "pending.json",
                               pending_reasons_path=tmp_path / "missing.json")
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    with patch("educamadrid_sync.server.get_files", return_value=settings):
        assert client.get("/pending").status_code == 403
        response = client.get("/pending", headers={"X-Sync-Token": "correct-token"})
    assert response.status_code == 200 and "private" not in response.text
    assert [(item["response_id"], item["username"], item["code"]) for item in response.json()] == [("7", "ana", "NOT_TRIED")]


def test_run_returns_409_when_a_run_was_started_outside_the_service(monkeypatch):
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    with patch("educamadrid_sync.server.run", side_effect=AlreadyRunning("x")):
        assert client.post("/run", headers={"X-Sync-Token": "correct-token"}).status_code == 409


def test_pending_answers_without_an_educamadrid_account(monkeypatch, tmp_path):
    """The dashboard asks for the list on every visit: a school that does not use EducaMadrid has an
    empty one, not an error (regression of Phase 1C.3)."""
    monkeypatch.setenv("SYNC_TRIGGER_TOKEN", "correct-token")
    for name in ("EDUCAMADRID_USERNAME", "EDUCAMADRID_PASSWORD", "EDUCAMADRID_SURVEY_URL", "EDUCAMADRID_SURVEY_ID"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr("educamadrid_sync.settings.DATA_DIR", tmp_path)
    monkeypatch.setattr("educamadrid_sync.settings.CONFIG_DIR", tmp_path)
    response = client.get("/pending", headers={"X-Sync-Token": "correct-token"})
    assert (response.status_code, response.json()) == (200, [])
