"""OpenRouter credit headroom before a batch of clip submits (D3).

A storyboard render or an Ambient loop sends several paid clips. Each
submit reserves its maximum cost at OpenRouter and is refused (402/403,
never billed) when the credit or the key's limit can't cover it, so a batch
that can't be paid for fails clip by clip. This reads the account's credit
left (GET /credits) and the key's limit left (GET /key) once, before the
batch, and stops it with a plain message when the estimate is more than
either.

A reading that fails (a timeout, an error, an endpoint the key may not
read) doesn't stop the batch: it is logged, and the submits still fail
cleanly with a typed credit error if credit really is short (the owner's
choice). Not a spend cap: the monthly budget (spend.py) is that.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import httpx
from fastapi import HTTPException

from ..config import get_settings
from . import provider_keys

log = logging.getLogger("avs.openrouter.credit")

TIMEOUT_SECONDS = 8.0
# One reading serves a burst of requests (two tabs, a double click).
CACHE_SECONDS = 30.0
_cache: tuple[float, dict] | None = None


def _reset_cache() -> None:
    global _cache
    _cache = None


def _get(client: httpx.Client, base: str, path: str, key: str) -> Optional[dict]:
    try:
        r = client.get(f"{base}{path}", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        log.warning("OpenRouter %s couldn't be read: %s", path, type(e).__name__)
        return None
    if r.status_code >= 400:
        log.warning("OpenRouter %s couldn't be read (HTTP %s)", path, r.status_code)
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else None


def _num(v: object) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def headroom() -> dict:
    """{"credit_left": USD or None, "key_left": USD or None}: None where it
    couldn't be read, or (key_left) the key has no limit."""
    global _cache
    now = time.monotonic()
    if _cache and now - _cache[0] < CACHE_SECONDS:
        return dict(_cache[1])
    key = provider_keys.resolve("openrouter")
    out: dict = {"credit_left": None, "key_left": None}
    if not key:
        return out
    base = get_settings().openrouter_base_url.rstrip("/")
    with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
        credits = _get(client, base, "/credits", key)
        info = _get(client, base, "/key", key)
    if credits is not None:
        total, used = _num(credits.get("total_credits")), _num(credits.get("total_usage"))
        if total is not None and used is not None:
            out["credit_left"] = round(total - used, 4)
    if info is not None and info.get("limit") is not None:
        out["key_left"] = _num(info.get("limit_remaining"))
    _cache = (now, out)
    return dict(out)


def _mocked() -> bool:
    return bool(get_settings().mock_providers)


def shortfall(estimate: float, what: str) -> Optional[str]:
    """A plain message when `estimate` (USD) is more than the credit or the
    key's limit left, else None (also when neither could be read)."""
    if estimate <= 0 or _mocked():
        return None
    try:
        room = headroom()
    except Exception as e:  # noqa: BLE001 — never block a batch on the reading itself
        log.warning("OpenRouter headroom check failed: %s", e)
        return None
    credit, key = room.get("credit_left"), room.get("key_left")
    if credit is None and key is None:
        log.info("OpenRouter headroom unknown before %s (estimate $%.2f); going ahead", what, estimate)
        return None
    if credit is not None and estimate > credit:
        return (f"{what[0].upper()}{what[1:]} would cost about ${estimate:.2f}, and only ${max(credit, 0):.2f} of "
                "OpenRouter credit is left. Add credit, then try again.")
    if key is not None and estimate > key:
        return (f"{what[0].upper()}{what[1:]} would cost about ${estimate:.2f}, and the OpenRouter key's "
                f"spending limit has only ${max(key, 0):.2f} left. Raise the key's limit, then try again.")
    return None


def require_headroom(estimate: float, what: str) -> None:
    """402 with shortfall()'s message when the batch can't be paid for."""
    msg = shortfall(float(estimate or 0.0), what)
    if msg:
        # "Add credit, then try again": the next try reads the balance afresh.
        _reset_cache()
        raise HTTPException(status_code=402, detail=msg)


def video_billed(db, model: str = "") -> bool:
    """Whether a clip on video `model` (a shot's override, else the active
    model) is made, and billed, by OpenRouter."""
    from ..providers.registry import provider_label
    from . import model_registry as reg
    from .pipeline import _resolve_model

    return provider_label("video", _resolve_model(db, model or reg.active_model("video"))) == "openrouter"


def avatar_billed() -> bool:
    """Whether a lip-sync clip is made, and billed, by OpenRouter."""
    from . import model_registry as reg

    return reg.provider_for("lipsync", reg.active_model("lipsync")) not in ("mock", "off", "unavailable")
