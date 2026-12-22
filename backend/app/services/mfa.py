"""Two-step sign-in: a 6-digit code from an authenticator app (TOTP, RFC 6238).

State lives in ``app_settings``:

* ``auth.mfa``         {"enabled": True, "secret": <sealed>, "backup": [sha256...],
                        "last_step": int, "enabled_at": iso}
* ``auth.mfa_pending`` {"secret": <sealed>, "created_at": iso} while enrolling

The TOTP secret is sealed with ``secret_box`` (keyed by SESSION_SECRET).
Rotating SESSION_SECRET therefore makes the secret unreadable: sign-in then
fails closed and the owner resets MFA from the server shell:

    docker compose exec backend python -m app.services.mfa reset

Backup codes are stored only as SHA-256 hashes (they're 50 random bits each,
so a plain hash is enough) and each works once.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import secrets
import struct
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from . import secret_box

KEY = "auth.mfa"
PENDING_KEY = "auth.mfa_pending"
ISSUER = "AvatarVideoStudio"
STEP_SECONDS = 30
DIGITS = 6
# Accept the previous and next 30 s step too, for phone clock drift.
DRIFT_STEPS = 1
BACKUP_CODE_COUNT = 10
PENDING_MAX_AGE_SECONDS = 15 * 60

_lock = threading.Lock()


# ---- storage --------------------------------------------------------------

def _get(key: str) -> Optional[dict]:
    from .model_registry import get_setting

    return get_setting(key)


def _put(key: str, value: Optional[dict]) -> None:
    from .model_registry import put_setting

    put_setting(key, value)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def state() -> Optional[dict]:
    st = _get(KEY)
    return st if st and st.get("enabled") else None


def is_enabled() -> bool:
    return state() is not None


def status() -> dict:
    st = state()
    if not st:
        return {"enabled": False, "backup_codes_left": 0}
    return {
        "enabled": True,
        "backup_codes_left": len(st.get("backup") or []),
        "enabled_at": st.get("enabled_at"),
    }


# ---- TOTP -----------------------------------------------------------------

def new_secret() -> str:
    # 160-bit secret, base32 without padding (what authenticator apps expect).
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _b32decode(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp_at(secret: str, step: int) -> str:
    digest = hmac.new(_b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def _current_step(now: Optional[float] = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def match_step(secret: str, code: str, now: Optional[float] = None) -> Optional[int]:
    """Return the time step ``code`` is valid for (within drift), else None."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != DIGITS:
        return None
    cur = _current_step(now)
    found = None
    for step in range(cur - DRIFT_STEPS, cur + DRIFT_STEPS + 1):
        # Check every step (no early exit) so timing doesn't reveal which matched.
        if hmac.compare_digest(totp_at(secret, step), code):
            found = step
    return found


def otpauth_uri(secret: str, account: str = "owner") -> str:
    label = quote(f"{ISSUER}:{account}")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
    )


def qr_svg(data: str) -> str:
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


# ---- backup codes -----------------------------------------------------------

def _hash_code(code: str) -> str:
    norm = "".join(ch for ch in code.lower() if ch.isalnum())
    return hashlib.sha256(("avs-mfa-backup:" + norm).encode()).hexdigest()


def _new_backup_codes() -> list[str]:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o/1/l/i look-alikes
    codes = []
    for _ in range(BACKUP_CODE_COUNT):
        raw = "".join(secrets.choice(alphabet) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


# ---- flows ------------------------------------------------------------------

def start_enrollment() -> dict:
    secret = new_secret()
    _put(PENDING_KEY, {"secret": secret_box.seal(secret), "created_at": time.time()})
    uri = otpauth_uri(secret)
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


def finish_enrollment(code: str) -> Optional[list[str]]:
    """Turn MFA on if ``code`` matches the pending secret. Returns the new
    backup codes (shown once), or None when the code or enrollment is bad."""
    with _lock:
        pending = _get(PENDING_KEY)
        if not pending:
            return None
        if time.time() - float(pending.get("created_at") or 0) > PENDING_MAX_AGE_SECONDS:
            _put(PENDING_KEY, None)
            return None
        secret = secret_box.open_(pending.get("secret") or "")
        if not secret:
            return None
        step = match_step(secret, code)
        if step is None:
            return None
        codes = _new_backup_codes()
        _put(KEY, {
            "enabled": True,
            "secret": secret_box.seal(secret),
            "backup": [_hash_code(c) for c in codes],
            "last_step": step,
            "enabled_at": _now_iso(),
        })
        _put(PENDING_KEY, None)
        return codes


def _update(fn) -> Optional[dict]:
    from .model_registry import update_setting

    return update_setting(KEY, fn)


def verify(code: str) -> bool:
    """Check a sign-in code: a current authenticator code (each one usable
    once) or an unused backup code (consumed). Fails closed when MFA is on
    but its secret can't be read. The check and the "used" mark happen under
    a DB row lock, so two web workers can't both accept the same code."""
    if not code or not is_enabled():
        return False
    ok = {"v": False}

    def check(st):
        ok["v"] = False
        if not st or not st.get("enabled"):
            return st
        digits = "".join(ch for ch in code if ch.isdigit())
        if len(digits) == DIGITS and len(code.strip()) <= DIGITS + 2:
            secret = secret_box.open_(st.get("secret") or "")
            if not secret:
                return st
            step = match_step(secret, digits)
            # Replay guard: a code (or an older one) that already signed in is refused.
            if step is None or step <= int(st.get("last_step") or -1):
                return st
            ok["v"] = True
            return {**st, "last_step": step}
        h = _hash_code(code)
        backups = list(st.get("backup") or [])
        hit = None
        for stored in backups:
            if hmac.compare_digest(stored, h):
                hit = stored
        if hit is None:
            return st
        backups.remove(hit)
        ok["v"] = True
        return {**st, "backup": backups}

    with _lock:
        _update(check)
    return ok["v"]


def regenerate_backup_codes() -> Optional[list[str]]:
    if not is_enabled():
        return None
    codes = _new_backup_codes()

    def regen(st):
        if not st or not st.get("enabled"):
            return st
        return {**st, "backup": [_hash_code(c) for c in codes]}

    with _lock:
        st = _update(regen)
    return codes if st and st.get("enabled") else None


def disable() -> None:
    with _lock:
        _put(KEY, None)
        _put(PENDING_KEY, None)


def _cli(argv: list[str]) -> int:
    if argv[:1] == ["reset"]:
        disable()
        print("Two-step sign-in is OFF. Sign in with the password, then set it up again "
              "in Settings → Security.")
        return 0
    if argv[:1] == ["status"]:
        print(status())
        return 0
    print("usage: python -m app.services.mfa [status|reset]")
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
