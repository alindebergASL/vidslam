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
from contextvars import ContextVar
from typing import Callable, Optional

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
        # The request itself, kept only with an in-flight-credit error: the
        # clip is sent once more later, exactly as asked (video_jobs).
        self.request: Optional[dict] = None
        # No answer came, but OpenRouter may have taken the request.
        self.unknown = False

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


_ECHO = frozenset({"prompt", "negative_prompt", "input", "inputs", "request", "messages", "script"})


def _texts(part: object) -> list[str]:
    """The text in a field: a string, or the strings in a list or dict
    (flattened, so a dict is never stored as its Python repr)."""
    if isinstance(part, dict):
        # Not what the request asked for, echoed back (a prompt may say
        # "nsfw" without anything having been refused).
        return [t for k, v in part.items() if k not in _ECHO for t in _texts(v)]
    if isinstance(part, (list, tuple)):
        return [t for x in part for t in _texts(x)]
    return [str(part)] if part not in (None, "", False) else []


def refusal_evidence(error: object, body: Optional[dict] = None) -> tuple[bool, str]:
    """Whether an error (a dict or a string, as a response body, a webhook
    or a poll gives it) says the request was refused for its content, and
    the text that says so. Moderation can put it in the message, the code,
    a detail, metadata (raw, reasons or another key) or a top-level code or
    message; a flagged_input or reasons list is itself a refusal. One rule
    for submit, poll and webhook."""
    body = body or {}
    err = error if isinstance(error, dict) else {}
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    texts: list[str] = []
    if isinstance(error, str):
        texts.append(error)
    for part in (err.get("message"), err.get("code"), err.get("detail"), meta):
        texts.extend(_texts(part))
    if isinstance(error, (dict, list, tuple)):
        texts.extend(t for t in _texts(error) if t not in texts)  # every other field counts too
    for key in ("code", "message", "detail"):
        if key in body and body.get(key) is not error:
            texts.extend(_texts(body.get(key)))
    flagged = bool(meta.get("flagged_input")) or bool(meta.get("reasons"))
    hit = next((t for t in texts if is_refusal_text(t)), "")
    if not hit and texts and is_refusal_text(" ".join(texts)[:1000]):
        hit = " ".join(texts)
    return (flagged or bool(hit)), (hit or next(iter(texts), ""))


def from_response(r: httpx.Response, what: str = "the clip") -> OpenRouterError:
    """The typed error for an HTTP error response. `what` names the request
    in the message ("the clip", "the talking-head clip")."""
    status = r.status_code
    body = _body_of(r)
    raw_error = body.get("error")
    err = _error_of(r)
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    reason = str(meta.get("reason") or "")
    source = str(meta.get("limit_source") or "")
    # A string error, or a top-level detail, is the message.
    message = str(err.get("message") or (raw_error if isinstance(raw_error, str) else "")
                  or body.get("detail") or "")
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
        refused, said = refusal_evidence(raw_error if raw_error is not None else {}, body)
        if not refused:
            # Anywhere else in the body (values only, never the keys or the raw text).
            values = " ".join(_texts(body)) if body else r.text
            if is_refusal_text(plain(values, 1000)):
                refused, said = True, next((t for t in _texts(body) if is_refusal_text(t)), "")
        if refused:
            return OpenRouterError(f"The video model refused {what} for its content: "
                                   f"{plain(said) or 'flagged by moderation'}",
                                   status_code=status, kind=REFUSED, reason=reason, what=what)
    if status == 400:
        detail = plain(message) or "a setting it doesn't take"
        return OpenRouterError(f"The video model didn't accept a setting for {what}: {detail}",
                               status_code=status, kind=PARAM, reason=reason, param=param, what=what)
    if status in (408, 425, 429) or status >= 500:
        if status in GATEWAY and what != "the job":
            return no_answer(f"answered HTTP {status}", what, status)
        return OpenRouterError(f"OpenRouter is busy or down (HTTP {status}); {what} can be tried again.",
                               status_code=status, kind=TRANSIENT, reason=reason, what=what)
    text = {401: "OpenRouter refused the API key. Check it in Settings.",
            403: "OpenRouter refused the request (HTTP 403).",
            404: f"OpenRouter doesn't know {what} (HTTP 404)."}.get(status, f"OpenRouter refused {what} (HTTP {status}).")
    return OpenRouterError(text, status_code=status, kind=OTHER, reason=reason, limit_source=source, what=what)


def from_transport(e: Exception, what: str = "the clip") -> OpenRouterError:
    """A timeout or a dropped connection: transient. Only a failed connect
    means nothing was sent; after that OpenRouter may have taken the job."""
    sent = not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
    if not sent:
        return OpenRouterError(f"OpenRouter couldn't be reached; {what} can be tried again.", status_code=0,
                               kind=TRANSIENT, what=what)
    return no_answer("didn't answer in time" if isinstance(e, httpx.TimeoutException) else "dropped the connection",
                     what)


# A gateway gave up on OpenRouter, which may have taken the request.
GATEWAY = frozenset({502, 504, 520, 522, 524})


def no_answer(how: str, what: str = "the clip", status: int = 0) -> OpenRouterError:
    """No usable answer to a request that did go out."""
    err = OpenRouterError(f"OpenRouter {how}; {what} may have started at OpenRouter, so check before trying again.",
                          status_code=status, kind=TRANSIENT, what=what)
    err.unknown = True
    return err


def accepted(r: httpx.Response, what: str = "the clip") -> dict:
    """The job OpenRouter says it took. One without an id can't be read, but
    was taken."""
    data = _body_of(r)
    if not data.get("id"):
        raise no_answer("took the request but its answer couldn't be read", what, r.status_code)
    return data


# Set while clips wait in line for credit (video_jobs.submit): a new request
# is made ready but not sent, so it can't take the credit they wait for.
hold: ContextVar[bool] = ContextVar("openrouter_hold", default=False)


# Called with a request just before it goes out (video_jobs.submit), for what
# has to be on record before OpenRouter can call back.
going_out: ContextVar[Optional[Callable[[dict], None]]] = ContextVar("openrouter_going_out", default=None)


def check_hold(body: dict, what: str = "the clip") -> None:
    """Every new clip's request passes here just before it is sent."""
    note = going_out.get()
    if note is not None:
        note(body)
    if hold.get():
        e = OpenRouterError(f"Other clips are waiting for OpenRouter credit; {what} waits behind them.",
                            status_code=402, kind=CREDIT, reason=IN_FLIGHT, what=what)
        e.request = dict(body)
        raise e


def job_failure(state: str, error: object) -> tuple[str, str]:
    """(kind, plain message) of a job OpenRouter reports as failed,
    cancelled or expired. Content refusals come back this way too."""
    refused, said = refusal_evidence(error)
    if refused:
        # Whatever the state says: a refusal is final (never redone elsewhere).
        return REFUSED, f"The video model refused the clip for its content: {plain(said) or 'flagged by moderation'}"
    if isinstance(error, dict):
        error = error.get("message") or error.get("code") or " ".join(_texts(error))
    elif isinstance(error, (list, tuple)):
        error = " ".join(_texts(error))  # never a list repr
    text = plain(str(error or ""))
    if state == "expired":
        return "expired", "OpenRouter expired the job before it finished" + (f" ({text})" if text else "") + "."
    if state == "cancelled":
        return "cancelled", "The job was cancelled at OpenRouter" + (f" ({text})" if text else "") + "."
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
