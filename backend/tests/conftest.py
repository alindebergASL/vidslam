from __future__ import annotations

import io
import os
import zlib
from pathlib import Path

import pytest
from PIL import Image

_PG_MIGRATED = False


def pytest_collection_modifyitems(config, items) -> None:
    """TEST_SHARD="2/6" keeps the second of six parts of the suite (CI runs
    each on its own machine). A test's part depends only on its id, so every
    test is in exactly one part and all xdist workers agree."""
    shard = os.environ.get("TEST_SHARD")
    if not shard:
        return
    part, total = (int(n) for n in shard.split("/"))
    if not 1 <= part <= total:
        raise pytest.UsageError(f"TEST_SHARD={shard}: the part must be between 1 and {total}")
    mine, others = [], []
    for item in items:
        (mine if zlib.crc32(item.nodeid.encode()) % total == part - 1 else others).append(item)
    config.hook.pytest_deselected(items=others)
    items[:] = mine


def _worker_database(url: str) -> str:
    """Under pytest-xdist each worker uses its own Postgres database
    (avs_test_gw0, avs_test_gw1, ...), created on first use, so one worker's
    per-test TRUNCATE never waits on another's open transaction."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return url
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    base = make_url(url)
    name = f"{base.database}_{worker}"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


# The suite is written for a deployment with adult features (the default),
# and a test of a clean deployment makes it clean itself. The files below
# also hold when the whole run is a clean deployment (ADULT_FEATURES=false
# in the environment, as CI runs them a second time); every other file
# runs with adult features whatever the environment says.
_HOLDS_CLEAN_PREFIXES = ("test_sound_", "test_hotfix_")
_HOLDS_CLEAN_FILES = frozenset({"test_events.py", "test_adult_features_off.py", "test_audio_guard_markers.py"})


def holds_clean(filename: str) -> bool:
    if filename.startswith("test_sound_story_round"):
        return False
    return filename.startswith(_HOLDS_CLEAN_PREFIXES) or filename in _HOLDS_CLEAN_FILES


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch, tmp_path: Path, request) -> None:
    """Each test gets its own SQLite file + data dir, with full mock mode."""
    if not holds_clean(request.node.path.name):
        monkeypatch.delenv("ADULT_FEATURES", raising=False)
    db = tmp_path / "test.db"
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("MOCK_PROVIDERS", "true")
    monkeypatch.setenv("MVP_PASSWORD", "test-pw")
    monkeypatch.setenv("SESSION_SECRET", "test-secret-please-change")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://test.local")
    # Generous rate-limit defaults so ordinary tests never trip the limiter;
    # the dedicated rate-limit tests dial these down explicitly.
    monkeypatch.setenv("RATE_LIMIT_GENERATION_BURST", "10000")
    monkeypatch.setenv("RATE_LIMIT_GENERATION_PER_MINUTE", "10000")
    # Sogni's model list comes from the bundled snapshot (no network in tests).
    monkeypatch.setenv("SOGNI_TOOLS_MANIFEST_URL", "")
    from app.providers import sogni as _sogni

    _sogni._reset_listed()
    # Reset cached singletons (settings + mock video + rate limiter).
    from app import config as _c
    from app.providers import mock_video as _mv
    from app.services import ratelimit as _rl

    _c.get_settings.cache_clear()
    _mv._singleton = None
    _rl._limiter = None
    # Sign-in attempt counts and the session-list cache (api/auth.py).
    from app.api import auth as _auth

    _auth.reset_state()
    from app.services import alerts as _al

    _al.reset()
    # The safety check's in-process verdicts and the mock classifier's hooks.
    from app.providers import mock_chat as _mc
    from app.services import minor_check as _mcheck

    _mcheck.reset_cache()
    _mc.MINOR_REPLY = None
    _mc.MINOR_CALLS.clear()
    _mc.EXPLICIT_REPLY = None
    _mc.EXPLICIT_CALLS.clear()
    _mc.PICTURE_REPLY = None
    _mc.PICTURE_CALLS.clear()
    _mc.PICTURE_EXPLICIT_REPLY = None
    _mc.PICTURE_EXPLICIT_CALLS.clear()
    _mc.STORY_FACTS_REPLY = None
    _mc.STORY_FACTS_CALLS.clear()

    # Rebind the engine + SessionLocal to this test's own SQLite file so tests are
    # truly isolated (the engine is module-bound at import; without this every test
    # in a process would share the first-resolved DB).
    from app import db as _db

    pg = os.environ.get("TEST_DATABASE_URL")
    if pg:
        pg = _worker_database(pg)
        # Postgres mode (CI job / local check): schema comes from the real
        # Alembic migrations once per run; every table is emptied per test.
        monkeypatch.setenv("DATABASE_URL", pg)
        _c.get_settings.cache_clear()
        _db.reset_engine(pg)
        global _PG_MIGRATED
        if not _PG_MIGRATED:
            _db.migrate()
            _PG_MIGRATED = True
        from sqlalchemy import text

        with _db.engine.begin() as conn:
            names = ", ".join(t.name for t in _db.Base.metadata.sorted_tables)
            conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        return

    _db.reset_engine(f"sqlite:///{db}")


@pytest.fixture
def adult_features(monkeypatch) -> None:
    """A deployment with adult features (ADULT_FEATURES unset), whatever
    the suite runs with: for a test of adult-mode behaviour, so it holds
    when the whole suite runs as a clean deployment (ADULT_FEATURES=false)."""
    monkeypatch.delenv("ADULT_FEATURES", raising=False)
    from app import config
    from app.services import provider_keys

    config.get_settings.cache_clear()
    provider_keys.invalidate()


@pytest.fixture(autouse=True)
def _drain_side_jobs(_isolated_env):
    """Side jobs (clip checks) run on a background thread without Redis:
    finish them before this test's database goes away."""
    yield
    from app.workers.queue import wait_background

    wait_background(60)


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth_client(client):
    r = client.post("/api/auth/login", json={"password": "test-pw"})
    assert r.status_code == 200, r.text
    return client


def make_png_bytes(size=(64, 64), color=(200, 30, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()
