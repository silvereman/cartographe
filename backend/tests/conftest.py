"""Test fixtures: a FastAPI TestClient bound to the cartographe_test database."""

import os

import pytest

# Point the app at the test DB before importing it.
os.environ["CARTOGRAPHE_DATABASE_URL"] = "postgresql+psycopg://localhost/cartographe_test"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_schema():
    """Each test runs against a clean schema."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def db_session() -> Session:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
