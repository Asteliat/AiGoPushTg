"""Exercise accounting transactions without a server or a real provider."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.services import budgets
from app.storage.db import Base


@pytest.fixture
def metering_db(monkeypatch):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def install_function(connection, _):
        # SQLite runs these synchronous statements sequentially in this fixture.
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: 1)

    Base.metadata.create_all(engine)

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as db:
            methods = {name: AsyncMock(wraps=getattr(db, name)) for name in (
                "scalar", "scalars", "execute", "get", "commit", "flush"
            )}
            yield SimpleNamespace(add=db.add, **methods)

    monkeypatch.setattr(budgets, "SessionFactory", factory)
    yield factory
    engine.dispose()
