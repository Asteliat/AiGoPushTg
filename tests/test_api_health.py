"""Liveness and readiness endpoints."""

import httpx

from app.api.main import app, get_session


class FakeSession:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.statements: list[object] = []

    async def execute(self, statement):
        self.statements.append(statement)
        if self.error is not None:
            raise self.error
        return None


async def _get(path: str, session: FakeSession | None = None):
    if session is not None:

        async def override():
            yield session

        app.dependency_overrides[get_session] = override
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)
    finally:
        app.dependency_overrides.clear()


async def test_health_needs_no_database() -> None:
    response = await _get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_ready_reports_a_working_database() -> None:
    session = FakeSession()

    response = await _get("/ready", session)

    assert response.status_code == 200
    assert session.statements


async def test_ready_reports_an_unavailable_database() -> None:
    response = await _get("/ready", FakeSession(error=ConnectionError("no database")))

    assert response.status_code == 503


async def test_protected_endpoint_still_requires_a_key() -> None:
    response = await _get("/v1/accounts")

    assert response.status_code in {401, 503}
