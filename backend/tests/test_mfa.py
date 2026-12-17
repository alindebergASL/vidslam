"""Two-step sign-in (authenticator codes), sign-in limits and server-side sessions."""
from __future__ import annotations

import time

import pytest

# Imported per test (below), never at collection: importing the app before
# conftest's _isolated_env has set DATA_DIR and the database makes modules
# that read the settings on import (storage, pipeline, db) keep the defaults,
# which breaks every later test in the same worker.
auth = mfa = None


@pytest.fixture(autouse=True)
def _app_modules():
    global auth, mfa
    from app.api import auth as _auth
    from app.services import mfa as _mfa

    auth, mfa = _auth, _mfa


def _login(client, password="test-pw", code=None):
    body = {"password": password}
    if code is not None:
        body["code"] = code
    return client.post("/api/auth/login", json=body)


def _enable(client) -> tuple[str, list[str]]:
    setup = client.post("/api/auth/mfa/setup")
    assert setup.status_code == 200, setup.text
    data = setup.json()
    assert data["otpauth_uri"].startswith("otpauth://totp/")
    assert "<svg" in data["qr_svg"]
    secret = data["secret"]
    code = mfa.totp_at(secret, mfa._current_step())
    r = client.post("/api/auth/mfa/enable", json={"code": code})
    assert r.status_code == 200, r.text
    return secret, r.json()["backup_codes"]


def _next_code(secret: str) -> str:
    # The code for the next step is inside the drift window and newer than
    # the one already used (replay guard).
    return mfa.totp_at(secret, mfa._current_step() + 1)


def test_totp_matches_rfc6238_vector():
    # RFC 6238 appendix B, SHA-1, T=59 -> 94287082 (8 digits); 6-digit tail.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32("12345678901234567890")
    assert mfa.totp_at(secret, 59 // 30) == "287082"


def test_login_without_mfa_still_works(client):
    assert _login(client).json() == {"ok": True}
    assert client.get("/api/avatars").status_code == 200


def test_wrong_password_rejected(client):
    assert _login(client, password="nope").status_code == 401


def test_enable_then_login_needs_code(client):
    _login(client)
    secret, backups = _enable(client)
    assert len(backups) == 10
    # The browser that turned it on stays signed in.
    assert client.get("/api/avatars").status_code == 200

    client.cookies.clear()
    r = _login(client)
    assert r.status_code == 200 and r.json() == {"ok": False, "mfa_required": True}
    assert client.get("/api/avatars").status_code == 401
    assert _login(client, code="000000").status_code == 401
    assert _login(client, code=_next_code(secret)).json() == {"ok": True}
    assert client.get("/api/avatars").status_code == 200


def test_code_cannot_be_replayed(client):
    _login(client)
    secret, _ = _enable(client)
    code = _next_code(secret)
    client.cookies.clear()
    assert _login(client, code=code).status_code == 200
    client.cookies.clear()
    assert _login(client, code=code).status_code == 401


def test_backup_code_works_once(client):
    _login(client)
    _, backups = _enable(client)
    client.cookies.clear()
    assert _login(client, code=backups[0].upper()).status_code == 200
    client.cookies.clear()
    assert _login(client, code=backups[0]).status_code == 401
    assert mfa.status()["backup_codes_left"] == 9


def test_enabling_ends_other_sessions(client):
    from fastapi.testclient import TestClient

    from app.main import app

    other = TestClient(app)
    assert _login(other).status_code == 200
    _login(client)
    _enable(client)
    auth.reset_state()  # drop the 2 s cache as another worker would
    assert other.get("/api/avatars").status_code == 401
    assert client.get("/api/avatars").status_code == 200


def test_disable_needs_password_and_code(client):
    _login(client)
    secret, _ = _enable(client)
    bad = client.post("/api/auth/mfa/disable", json={"password": "nope", "code": _next_code(secret)})
    assert bad.status_code == 400
    ok = client.post("/api/auth/mfa/disable", json={"password": "test-pw", "code": _next_code(secret)})
    assert ok.status_code == 200
    assert not mfa.is_enabled()
    client.cookies.clear()
    assert _login(client).json() == {"ok": True}


def test_wrong_enroll_code_rejected(client):
    _login(client)
    client.post("/api/auth/mfa/setup")
    assert client.post("/api/auth/mfa/enable", json={"code": "123456"}).status_code in (400,)
    assert not mfa.is_enabled()


def test_logout_ends_session_server_side(client):
    _login(client)
    stolen = client.cookies.get(auth.COOKIE_NAME)
    client.post("/api/auth/logout")
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, stolen)
    assert client.get("/api/avatars").status_code == 401


def test_logout_all(client):
    from fastapi.testclient import TestClient

    from app.main import app

    other = TestClient(app)
    _login(other)
    _login(client)
    assert client.post("/api/auth/logout-all").status_code == 200
    auth.reset_state()
    assert other.get("/api/avatars").status_code == 401


def test_old_style_cookie_rejected(client):
    client.cookies.set(auth.COOKIE_NAME, auth._serializer.dumps({"ok": True}))
    assert client.get("/api/avatars").status_code == 401


def test_session_lasts_12_hours():
    assert auth.SESSION_SECONDS == 12 * 3600


def test_login_attempts_limited(client):
    for _ in range(auth.LOGIN_BURST):
        assert _login(client, password="nope").status_code == 401
    r = _login(client, password="nope")
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    # Another IP isn't affected.
    assert client.post(
        "/api/auth/login", json={"password": "test-pw"}, headers={"X-Real-IP": "203.0.113.9"}
    ).status_code == 200


def test_unreadable_secret_fails_closed(client, monkeypatch):
    _login(client)
    secret, _ = _enable(client)
    monkeypatch.setattr(mfa.secret_box, "open_", lambda token: None)
    client.cookies.clear()
    assert _login(client, code=_next_code(secret)).status_code == 401


def test_cli_reset(client, capsys):
    _login(client)
    _enable(client)
    assert mfa._cli(["reset"]) == 0
    assert not mfa.is_enabled()


def test_pending_enrollment_expires(client, monkeypatch):
    _login(client)
    secret = client.post("/api/auth/mfa/setup").json()["secret"]
    real = time.time
    monkeypatch.setattr(mfa.time, "time", lambda: real() + mfa.PENDING_MAX_AGE_SECONDS + 5)
    code = mfa.totp_at(secret, mfa._current_step())
    assert client.post("/api/auth/mfa/enable", json={"code": code}).status_code == 400
