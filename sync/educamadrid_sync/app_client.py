import httpx


class AppClientError(RuntimeError):
    """The API answered and refused. ``status`` and ``code`` classify it; the message is the
    one the API wrote for people."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None, detail: str | None = None,
                 assignment_ids: list[int] | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail
        self.assignment_ids = assignment_ids or []  # the duties that prevent it (D-19)


class AppClient:
    """Thin client for the Teacher Substitution Manager API (backend/app/main.py).
    Uses the sync service's own credential (D-17), which only reads teachers and sessions and
    registers absences, and the same workflow (POST /absences) the frontend uses, so
    substitute assignment and email notification logic is not duplicated here."""

    def __init__(self, base_url: str, token: str, timeout: float = 15.0) -> None:
        self._client = httpx.Client(base_url=base_url, timeout=timeout, headers={"Authorization": f"Bearer {token}"})

    def get_teachers(self) -> list[dict]:
        response = self._client.get("/teachers")
        response.raise_for_status()
        return response.json()

    def get_timeslots(self) -> list[dict]:
        response = self._client.get("/timeslots")
        response.raise_for_status()
        return response.json()

    def create_absence(self, payload: dict) -> dict:
        """201: registered. 200: it already was, by an earlier attempt with the same
        ``external_ref`` (maybe cancelled since: it is not registered again, D-29)."""
        response = self._client.post("/absences", json=payload)
        if response.status_code not in (200, 201):
            try:
                body = response.json()
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            detail = body.get("detail") if isinstance(body.get("detail"), str) else None
            raise AppClientError(f"Could not create absence: {response.status_code} {detail or ''}".rstrip(),
                                 response.status_code, body.get("code"), detail, body.get("assignment_ids"))
        return response.json()

    def close(self) -> None:
        self._client.close()
