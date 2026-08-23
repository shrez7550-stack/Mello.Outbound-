"""Shared pytest fixtures: an isolated in-memory DB, a session, and a seeded world per test."""
from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.config import settings
from tests.factory import build_world, make_memory_engine


@pytest.fixture(autouse=True)
def no_live_whatsapp(monkeypatch):
    """Never let the suite talk to the real WhatsApp API.

    ``outbox.send_confirmation`` sends via Meta whenever WHATSAPP_PROVIDER=meta and a token are
    present — and tests load the developer's real ``.env``. Any test that reaches a positive
    disposition would therefore fire live messages at whatever numbers the fixtures invented. Today
    that only fails noisily (expired token); with a working token it would message real people.
    Forcing the stub branch keeps the outbox logic under test without the network.
    """
    monkeypatch.setattr(settings, "whatsapp_provider", "stub", raising=False)


@pytest.fixture
def engine():
    eng = make_memory_engine()
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


@pytest.fixture
def session(session_factory):
    s = session_factory()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def world(session):
    return build_world(session)
