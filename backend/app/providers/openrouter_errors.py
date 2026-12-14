"""Typed OpenRouter errors for the video and avatar job flow (D3).

An OpenRouter error body looks like
    {"error": {"code": 402, "message": "...",
               "metadata": {"reason": "...", "limit_source": "...", "remedy_hint": "..."}}}
and its message and hints can carry account links and the key's name, so
the raw body is never shown or stored: an OpenRouterError carries the typed
fields and a plain message written here.

Classes ("kind"):
  credit     402 (out of credit, a request too big for it, or credit held
             by in-flight jobs) and 403 (the key's own limit)
  param      a 400 about the request (a setting the model doesn't take)
  refused    a 400 from a content check (the prompt was refused)
  transient  429, 5xx and network errors: worth trying again later
  other      anything else (a 401, a 404)
Keyed off metadata.reason / limit_source, never the message text, except
to tell a moderation 400 from a parameter 400 (OpenRouter sends both as a
plain 400): that uses refusals.is_refusal_text, the app's one rule for
"refused for its content". A refused error has `refused` set and a message
that rule still reads as a refusal (fallbacks to another model are never
tried for one); no other message here does.
"""
from __future__ import annotations

import re
from typing import Optional

import httpx

from .base import ProviderHTTPError
from .refusals import is_refusal_text

CREDIT = "credit"
PARAM = "param"
REFUSED = "refused"
TRANSIENT = "transient"
OTHER = "other"

# metadata.reason of the one credit error that clears by itself: the
# account's running jobs have reserved the credit.
IN_FLIGHT = "in_flight_budget_exhausted"
TOO_BIG = "weight_exceeds_budget"
KEY_LIMIT = "openrouter_key_limit"

_URL = re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE)


class OpenRouterError(ProviderHTTPError):
    """An OpenRouter refusal, typed. `str()` is the plain message; `body`
    is always empty (the raw body is not kept)."""

    def __init__(self, message: str, *, status_code: int, kind: str, reason: str = "",
                 limit_source: str = "", param: str = "", what: str = "") -> None:
        super().__init__(message, status_code=status_code, body="", provider="openrouter")
        self.kind = kind
        self.reason = reason
        self.limit_source = limit_source
        self.param = param
        self.what = what
        self.refused = kind == REFUSED

    @property
    def transient(self) -> bool:
        return self.kind == TRANSIENT

    @property
    def in_flight(self) -> bool:
        return self.kind == CREDIT and self.reason == IN_FLIGHT

    def fields(self) -> dict:
        """What is stored with a failed job (no provider text)."""
        out = {"kind": self.kind, "status": self.status_code}
        for k in ("reason", "limit_source", "param"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out


def plain(text: str, limit: int = 300) -> str:
    """Provider text with any link taken out, cut to `limit`."""
    return _URL.sub("[link]", " ".join(str(text or "").split()))[:limit]


def _body_of(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_of(r: httpx.Response) -> dict:
    err = _body_of(r).get("error")
    return err if isinstance(err, dict) else {}


def _refusal_evidence(r: httpx.Response, err: dict, meta: dict) -> tuple[bool, str]:
    """Whether the body says the request was refused for its content, and
    the text that says so. Moderation can put it in the message, the code
    (also a top-level one with no error object), metadata.raw or
    metadata.reasons; a flagged_input or reasons list is itself a refusal."""
    body = _body_of(r)
    parts = [err.get("message"), err.get("code"), body.get("code"), body.get("message") if not err else None,
             meta.get("raw"), meta.get("reasons")]
    texts = []
    for part in parts:
        if isinstance(part, (list, tuple)):
            texts.extend(str(x) for x in part if x)
        elif isinstance(part, dict):
            texts.append(" ".join(f"{k} {v}" for k, v in part.items()))
        elif part:
            texts.append(str(part))
    flagged = bool(meta.get("flagged_input")) or bool(meta.get("reasons"))
    hit = next((t for t in texts if is_refusal_text(t)), "")
    return (flagged or bool(hit)), (hit or next(iter(texts), ""))


def from_response(r: httpx.Response, what: str = "the clip") -> OpenRouterError:
    """The typed error for an HTTP error response. `what` names the request
    in the message ("the clip", "the talking-head clip")."""
    status = r.status_code
    err = _error_of(r)
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    reason = str(meta.get("reason") or "")
    source = str(meta.get("limit_source") or "")
    message = str(err.get("message") or "")
    param = str(meta.get("param") or err.get("param") or "")
    if status == 402 or (status == 403 and ("limit" in source or "key limit" in message.lower())):
        if reason == IN_FLIGHT:
            text = ("OpenRouter credit is held by jobs still running on the account; "
                    f"{what} can be sent once they finish.")
        elif reason == TOO_BIG:
            text = (f"The most {what} could cost is more than the OpenRouter credit left. "
                    "Add credit, or ask for a shorter or lower-resolution clip.")
        elif status == 403:
            text = "The OpenRouter key's spending limit is reached. Raise the key's limit to keep generating."
        else:
            text = "OpenRouter credit has run out. Add credit to keep generating."
        return OpenRouterError(text, status_code=status, kind=CREDIT, reason=reason, limit_source=source,
                               what=what)
    if not (status in (408, 425, 429) or status >= 500):
        # A refusal is final whatever status carries it (400, 403, 422 ...).
        refused, said = _refusal_evidence(r, err, meta)
        if refused:
            return OpenRouterError(f"The video model refused {what} for its content: "
                                   f"{plain(said) or 'flagged by moderation'}",
                                   status_code=status, kind=REFUSED, reason=reason, what=what)
    if status == 400:
        detail = plain(message) or "a setting it doesn't take"
        return OpenRouterError(f"The video model didn't accept a setting for {what}: {detail}",
                               status_code=status, kind=PARAM, reason=reason, param=param, what=what)
    if status in (408, 425, 429) or status >= 500:
        return OpenRouterError(f"OpenRouter is busy or down (HTTP {status}); {what} can be tried again.",
                               status_code=status, kind=TRANSIENT, reason=reason, what=what)
    text = {401: "OpenRouter refused the API key. Check it in Settings.",
            403: "OpenRouter refused the request (HTTP 403).",
            404: f"OpenRouter doesn't know {what} (HTTP 404)."}.get(status, f"OpenRouter refused {what} (HTTP {status}).")
    return OpenRouterError(text, status_code=status, kind=OTHER, reason=reason, limit_source=source, what=what)


def from_transport(e: Exception, what: str = "the clip") -> OpenRouterError:
    """A timeout or a dropped connection: transient. Only a failed connect
    means nothing was sent; after that OpenRouter may have taken the job."""
    if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        text = f"OpenRouter couldn't be reached; {what} can be tried again."
    else:
        how = "didn't answer in time" if isinstance(e, httpx.TimeoutException) else "dropped the connection"
        text = f"OpenRouter {how}; {what} may have started at OpenRouter, so check before trying again."
    return OpenRouterError(text, status_code=0, kind=TRANSIENT, what=what)


def job_failure(state: str, error: object) -> tuple[str, str]:
    """(kind, plain message) of a job OpenRouter reports as failed,
    cancelled or expired. Content refusals come back this way too."""
    if isinstance(error, dict):
        error = error.get("message") or error.get("code") or ""
    text = plain(str(error or ""))
    if state == "expired":
        return "expired", "OpenRouter expired the job before it finished" + (f" ({text})" if text else "") + "."
    if state == "cancelled":
        return "cancelled", "The job was cancelled at OpenRouter."
    if text and is_refusal_text(text):
        return REFUSED, f"The video model refused the clip for its content: {text}"
    return "failed", f"The video model failed to make the clip{': ' + text if text else '.'}"


def kind_of(e: BaseException) -> Optional[str]:
    """The kind of `e` (or what it was raised from), None if it isn't typed."""
    seen = 0
    while e is not None and seen < 5:
        if isinstance(e, OpenRouterError):
            return e.kind
        e = e.__cause__ or e.__context__
        seen += 1
    return None
