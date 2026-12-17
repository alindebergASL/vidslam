from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel

from ..config import get_settings
from ..services import mfa
from ..services.ratelimit import TokenBucketLimiter

router = APIRouter()
settings = get_settings()
_serializer = URLSafeTimedSerializer(settings.session_secret, salt="avs-session")
COOKIE_NAME = "avs_session"
SESSION_SECONDS = 60 * 60 * 12

# Server-side session list (app_settings "auth.sessions"): a cookie only works
# while its session id is listed, so signing out really ends it and
# "sign out everywhere" ends them all.
SESSIONS_KEY = "auth.sessions"
MAX_SESSIONS = 20
_CACHE_TTL = 2.0
_cache: dict = {"at": 0.0, "value": None}
_sessions_lock = threading.Lock()

# Sign-in attempts per client IP (successful ones count too): a burst of 10,
# then one every 3 minutes. In-process, so each of the 2 web workers keeps its
# own count.
LOGIN_BURST = 10
LOGIN_REFILL_PER_MINUTE = 1 / 3
_login_limiter = TokenBucketLimiter()


def reset_state() -> None:
    """Tests: forget sign-in attempt counts and the session cache."""
    _login_limiter.reset()
    _cache["at"] = 0.0
    _cache["value"] = None


def _secure_cookie() -> bool:
    """Send the session cookie over HTTPS only when the app is served over
    HTTPS (production). Plain-http dev on localhost still works."""
    return get_settings().public_base_url.lower().startswith("https://")


# ---- sessions ---------------------------------------------------------------

def _load_sessions(fresh: bool = False) -> dict:
    from ..services.model_registry import get_setting

    now = time.monotonic()
    if not fresh and _cache["value"] is not None and now - _cache["at"] < _CACHE_TTL:
        return _cache["value"]
    value = (get_setting(SESSIONS_KEY) or {}).get("sessions") or {}
    _cache["value"], _cache["at"] = value, now
    return value


def _update_sessions(fn) -> None:
    """Change the session list under a DB row lock (both web workers write it)."""
    from ..services.model_registry import update_setting

    def apply(cur):
        sessions = dict((cur or {}).get("sessions") or {})
        return {"sessions": fn(sessions)}

    with _sessions_lock:
        new = update_setting(SESSIONS_KEY, apply)
    _cache["value"], _cache["at"] = (new or {}).get("sessions") or {}, time.monotonic()


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _new_session(request: Request, mfa_passed: bool) -> str:
    sid = secrets.token_urlsafe(24)
    now = time.time()
    entry = {
        "created": now,
        "expires": now + SESSION_SECONDS,
        "mfa": mfa_passed,
        "ua": (request.headers.get("user-agent") or "")[:160],
        "ip": _client_ip(request),
    }

    def add(sessions: dict) -> dict:
        sessions = {k: v for k, v in sessions.items() if float(v.get("expires") or 0) > now}
        sessions[_sid_hash(sid)] = entry
        if len(sessions) > MAX_SESSIONS:
            oldest = sorted(sessions, key=lambda k: sessions[k]["created"])
            for k in oldest[: len(sessions) - MAX_SESSIONS]:
                sessions.pop(k, None)
        return sessions

    _update_sessions(add)
    return sid


def _end_session(sid: Optional[str]) -> None:
    if not sid:
        return
    h = _sid_hash(sid)
    _update_sessions(lambda sessions: {k: v for k, v in sessions.items() if k != h})


def _end_all_sessions() -> None:
    _update_sessions(lambda sessions: {})


def _token_payload(request: Request) -> Optional[dict]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        # The signature carries its issue time: tokens expire server-side
        # too, not only when the browser drops the cookie.
        payload = _serializer.loads(token, max_age=SESSION_SECONDS)
    except BadSignature:
        return None
    return payload if isinstance(payload, dict) else None


def _current_session(request: Request) -> Optional[dict]:
    payload = _token_payload(request)
    if not payload or not payload.get("ok") or not payload.get("sid"):
        return None
    h = _sid_hash(str(payload["sid"]))
    entry = _load_sessions().get(h)
    if entry is None:
        # Possibly made a moment ago by the other web worker: the cached
        # list can be up to 2 s old, so check the database before refusing.
        entry = _load_sessions(fresh=True).get(h)
    if not entry or float(entry.get("expires") or 0) < time.time():
        return None
    # A session from before two-step sign-in was turned on doesn't count.
    if not entry.get("mfa") and mfa.is_enabled():
        return None
    return {**entry, "sid": payload["sid"]}


def _is_authed(request: Request) -> bool:
    return _current_session(request) is not None


def require_auth(request: Request) -> None:
    if not _is_authed(request):
        raise HTTPException(status_code=401, detail="login required")


def _set_cookie(response: Response, sid: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        _serializer.dumps({"ok": True, "sid": sid}),
        httponly=True,
        samesite="lax",
        max_age=SESSION_SECONDS,
        secure=_secure_cookie(),
    )


def _client_ip(request: Request) -> str:
    # Production: the backend listens on loopback only, behind host nginx,
    # which overwrites X-Real-IP with the real peer address.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


def _password_ok(given: str) -> bool:
    expected = get_settings().mvp_password
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


# ---- routes -----------------------------------------------------------------

class LoginIn(BaseModel):
    password: str
    code: Optional[str] = None


@router.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    allowed, retry_after = _login_limiter.check(
        f"login:{_client_ip(request)}",
        capacity=LOGIN_BURST,
        refill_per_minute=LOGIN_REFILL_PER_MINUTE,
    )
    if not allowed:
        raise HTTPException(
            429,
            detail=f"Too many sign-in attempts — try again in about {max(1, retry_after // 60)} min.",
            headers={"Retry-After": str(retry_after)},
        )
    if not _password_ok(body.password):
        raise HTTPException(status_code=401, detail="invalid password")
    mfa_on = mfa.is_enabled()
    if mfa_on:
        if not (body.code or "").strip():
            # Password was right; the sign-in form now asks for the code.
            return {"ok": False, "mfa_required": True}
        if not mfa.verify(body.code or ""):
            raise HTTPException(status_code=401, detail="invalid code")
    _set_cookie(response, _new_session(request, mfa_passed=mfa_on))
    return {"ok": True}


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    payload = _token_payload(request)
    if payload:
        _end_session(payload.get("sid"))
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="lax", secure=_secure_cookie())
    return {"ok": True}


@router.post("/auth/logout-all", dependencies=[Depends(require_auth)])
def logout_all(response: Response) -> dict:
    _end_all_sessions()
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="lax", secure=_secure_cookie())
    return {"ok": True}


@router.get("/auth/status")
def auth_status(request: Request) -> dict:
    return {"authenticated": _is_authed(request)}


# ---- two-step sign-in (Settings → Security) ---------------------------------

class CodeIn(BaseModel):
    code: str


class DisableIn(BaseModel):
    password: str
    code: str


@router.get("/auth/mfa", dependencies=[Depends(require_auth)])
def mfa_status() -> dict:
    sessions = _load_sessions(fresh=True)
    now = time.time()
    return {
        **mfa.status(),
        "session_hours": SESSION_SECONDS // 3600,
        "active_sessions": sum(1 for v in sessions.values() if float(v.get("expires") or 0) > now),
    }


@router.post("/auth/mfa/setup", dependencies=[Depends(require_auth)])
def mfa_setup() -> dict:
    if mfa.is_enabled():
        raise HTTPException(409, detail="Two-step sign-in is already on — turn it off first.")
    return mfa.start_enrollment()


@router.post("/auth/mfa/enable", dependencies=[Depends(require_auth)])
def mfa_enable(body: CodeIn, request: Request, response: Response) -> dict:
    if mfa.is_enabled():
        raise HTTPException(409, detail="Two-step sign-in is already on.")
    codes = mfa.finish_enrollment(body.code)
    if codes is None:
        raise HTTPException(400, detail="That code didn't match — check the phone's clock and try the next code.")
    # Every other session (made without a code) ends; this browser gets a
    # fresh session that counts as two-step.
    _end_all_sessions()
    _set_cookie(response, _new_session(request, mfa_passed=True))
    return {"ok": True, "backup_codes": codes}


@router.post("/auth/mfa/backup-codes", dependencies=[Depends(require_auth)])
def mfa_backup_codes(body: CodeIn) -> dict:
    if not mfa.is_enabled():
        raise HTTPException(409, detail="Two-step sign-in is off.")
    if not mfa.verify(body.code):
        raise HTTPException(400, detail="invalid code")
    return {"ok": True, "backup_codes": mfa.regenerate_backup_codes()}


@router.post("/auth/mfa/disable", dependencies=[Depends(require_auth)])
def mfa_disable(body: DisableIn) -> dict:
    if not mfa.is_enabled():
        return {"ok": True}
    if not _password_ok(body.password) or not mfa.verify(body.code):
        raise HTTPException(400, detail="Password or code is wrong.")
    mfa.disable()
    return {"ok": True}
