"""Asynchronous video jobs: submit, then get out of the way.

    submit()  → provider.submit(callback_url=…/webhooks/openrouter/videos/{token})
                VideoJob row (submitted); the worker is free immediately.
    webhook   → handle_webhook() verifies, dedupes, enqueues complete/fail.
    sweeper   → polls jobs whose next_check_at passed: every
                VIDEO_POLL_SECONDS without webhooks (local dev), every
                VIDEO_SAFETY_POLL_SECONDS as a safety net with them; fails
                jobs past their deadline.
    complete()/fail() claim the job atomically (a webhook and the sweeper can
    race), store the clip, then dispatch() advances whatever was waiting:
    storyboard compose, a shot regenerate's recompose, the next ambient chain
    segment, or a Studio result.

A clip OpenRouter won't take yet because the account's running jobs hold its
credit waits as its own row, request and all, with no worker held: the
sweeper's checks send it once more (see "waiting for credit").

Mock providers finish at submit time, so submit() checks once immediately
and the whole flow runs inline in dev/tests.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy import and_, update
from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from ..db import SessionLocal
from ..providers.base import SubmittedJob

log = logging.getLogger("avs.video_jobs")

# "sending": a waiting clip's one resend is on its way (_send_waiting).
ACTIVE = ("submitted", "running", "sending")
# Providers with no completion callbacks: their jobs are always polled.
NO_WEBHOOK_PROVIDERS = frozenset({"sogni", "runware"})
TERMINAL = ("completed", "failed")
# Hook-lab clips (services/hook_lab.py): an alternative opening's new shot 1
# and its lip-synced shots. ref_id is the hook variant, never a VideoShot.
HOOK_PURPOSES = ("hook_shot", "hook_avatar")
# A job is "completing" only while one worker downloads its clip. If that
# worker dies, nothing else moves the job on: past this age it is treated as
# stuck, no longer counts as being made, and the sweeper has it fetched again.
COMPLETING_STALE_SECONDS = 600
# A clip the provider finished is paid for. When it can't be downloaded or
# saved, it is asked for again (a fresh link each time), less and less often,
# for this long, before it is given up.
FETCH_FOR = timedelta(hours=6)
FETCH_AGAIN_SECONDS, FETCH_AGAIN_MAX = 15, 900
# OpenRouter's "in-flight budget" 402: the account's running jobs hold the
# credit. The clip waits in line until one of ours finishes, or this long at
# the front of the line, then is sent again. Refused for the same reason (which
# starts and costs nothing), it goes on waiting; after CREDIT_LINE_MAX in all,
# its next send is the last (never its first). Each clip accepted lets the next
# one try at once, until one is refused.
IN_FLIGHT_WAIT_SECONDS = 300
# The same, when nothing of ours is running: another app on the account holds
# the credit, and only trying again can tell when it's back.
OTHERS_WAIT_SECONDS = 60
IN_FLIGHT_POLL_SECONDS = 15
POLL_AT_ONCE = 10
CREDIT_LINE_MAX = timedelta(minutes=45)
# Without webhooks, a resend a dead worker left unanswered is given up after
# this; with them, OpenRouter may still report the clip until its deadline.
SENDING_STALE = timedelta(minutes=10)
WAITING_FOR_CREDIT = ("Waiting for OpenRouter credit held by clips still being made. It's sent when one finishes "
                      f"(tried about every {IN_FLIGHT_WAIT_SECONDS // 60} minutes, for up to "
                      f"{int(CREDIT_LINE_MAX.total_seconds() // 60)}).")
WAITING_FOR_ANSWER = ("OpenRouter didn't answer when this clip was sent, so it may be making it. Waiting to hear; "
                      "it isn't sent again.")
FETCHING_AGAIN = "This clip is made and paid for, but downloading it hasn't worked yet. Trying again; it costs nothing more."
GONE = ("The clip was made and paid for, but the provider no longer has it, so it couldn't be downloaded. "
        "Making it again is paid for again.")
_NOTES = (WAITING_FOR_CREDIT, WAITING_FOR_ANSWER, FETCHING_AGAIN)
_WAIT, _REQUEST, _SENDING = "credit_wait", "request", "sending_since"  # keys in context_json
_FETCH = "fetch_again"  # another: {"since", "tries"} of a finished clip that didn't reach us
# An OpenRouter job past our deadline may still finish, and bill, at
# OpenRouter: it is failed for the render, then read again every
# LATE_CHECK_MINUTES for LATE_CHECK_HOURS, so a cost it reports is recorded
# (and its clip kept), and a job that expired unbilled says so.
LATE_CHECK_MINUTES = 10
LATE_CHECK_HOURS = 6


def _now() -> datetime:
    return datetime.utcnow()


# ---------- configuration ----------


def webhooks_enabled() -> bool:
    s = get_settings()
    mode = (s.video_webhooks or "auto").lower()
    if mode == "off":
        return False
    https = s.public_base_url.lower().startswith("https://")
    if mode == "on":
        return https  # OpenRouter rejects non-HTTPS callback URLs
    return https and not s.mock_providers


def callback_url(token: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/api/webhooks/openrouter/videos/{token}"


def _poll_interval(job: models.VideoJob) -> int:
    s = get_settings()
    return s.video_safety_poll_seconds if job.uses_webhook else s.video_poll_seconds


# ---------- submit ----------


def submit(
    db: Session,
    *,
    purpose: str,
    ref_id: int,
    project_id: Optional[int],
    render_id: Optional[int] = None,
    context: Optional[dict] = None,
    start: Callable[[Optional[str]], SubmittedJob],
    provider_label: str = "",
    webhooks: bool = True,
    model: str = "",
) -> models.VideoJob:
    """Create the job row, call `start(callback_url)` to submit to the
    provider, and return without waiting. `start` gets the webhook URL (or
    None when webhooks are off) and returns the provider's SubmittedJob.
    `webhooks=False` for providers without callbacks (Sogni): no URL is
    handed out and the job is polled at the VIDEO_POLL_SECONDS cadence.

    `model` is kept on a job whose submit failed (so failures count per
    model). On OpenRouter's in-flight-credit 402, or behind clips already
    waiting for that credit, the job is returned waiting (check() sends it).
    When OpenRouter took the request but its answer was lost, the job is
    returned "sending". For a provider that calls back, the row is saved as
    "sending" before the request goes out: its webhook always finds it, and
    a worker that dies in between leaves it to be settled (check), never to
    be sent again. A failed submit keeps a plain message and the typed
    fields, never the provider's body."""
    s = get_settings()
    job = models.VideoJob(
        purpose=purpose, ref_id=ref_id, project_id=project_id, render_id=render_id,
        context_json=context or {}, status="submitted",
        deadline_at=_now() + timedelta(minutes=s.video_job_timeout_minutes),
    )
    use_hook = webhooks and webhooks_enabled()
    job.uses_webhook = use_hook
    db.add(job)
    if webhooks:
        now = _now()
        job.status, job.model = "sending", model
        job.context_json = {**job.context_json, _SENDING: now.isoformat()}
        job.next_check_at = job.deadline_at if use_hook else now + SENDING_STALE
        db.commit()
    else:
        db.flush()  # assigns callback_token default
    from ..providers.openrouter_errors import OpenRouterError, going_out, hold

    def note_length(body: dict) -> None:
        # The length actually asked for prices the clip when no cost comes
        # back, and its webhook can be quicker than the answer.
        if body.get("duration"):
            job.context_json = {**(job.context_json or {}), "duration": body["duration"]}
            db.commit()
        out["sent"] = not hold.get()

    out = {"sent": False}  # whether the request has gone out
    held, noting = hold.set(bool(_line(db))), going_out.set(note_length)
    try:
        submitted = start(callback_url(job.callback_token) if use_hook else None)
    except OpenRouterError as e:
        if e.in_flight and e.request:
            return _wait_for_credit(db, job, e.request, model, tried=not hold.get())
        if e.unknown or _told_by_webhook(db, job):
            job.provider, job.model = "openrouter", model
            db.commit()
            return _wait_for_answer(db, job)
        if _drop_cancelled(db, job):
            return job
        _submit_failed(db, job, e, provider_label, model)
        raise
    except Exception as e:
        if out["sent"]:
            # Not an answer (the worker's time limit, say): OpenRouter may
            # have the clip, or have finished it already.
            log.exception("video job %s: stopped while it was being sent", job.id)
            db.rollback()
            job.provider, job.model = "openrouter", model
            db.commit()
            return _wait_for_answer(db, job)
        _submit_failed(db, job, e, provider_label, model)
        raise
    finally:
        hold.reset(held)
        going_out.reset(noting)
    if webhooks:
        db.refresh(job)  # its webhook may have been quicker than the answer
    job.context_json = {k: v for k, v in (job.context_json or {}).items() if k != _SENDING}
    job.provider = provider_label or submitted.provider
    if job.provider in NO_WEBHOOK_PROVIDERS:
        job.uses_webhook = False  # nothing will call back: poll at the normal cadence
    job.model = submitted.model or ""
    sent = (submitted.raw or {}).get("duration") if isinstance(submitted.raw, dict) else None
    if sent:
        # The length actually requested (providers snap it to one they take):
        # poll() and the spend estimate use it when no cost is reported.
        job.context_json = {**(job.context_json or {}), "duration": sent}
    job.provider_job_id = submitted.job_id
    job.polling_url = submitted.polling_url or ""
    if job.error == CANCELLED_SENDING:
        job.error = ""  # taken all the same, so it is made and kept
    db.commit()
    # Only while it is still ours: the webhook may have settled it already.
    db.execute(update(models.VideoJob)
               .where(models.VideoJob.id == job.id, models.VideoJob.status.in_(("sending", "submitted")))
               .values(status="submitted", next_check_at=_now() + timedelta(seconds=_poll_interval(job)),
                       updated_at=_now()))
    db.commit()
    db.refresh(job)
    if job.provider == "mock":
        # Mock jobs are done at submit time: complete now so dev/tests flow inline.
        check(db, job.id)
        db.refresh(job)
    return job


def _told_by_webhook(db: Session, job: models.VideoJob) -> bool:
    """OpenRouter has called back about this job, whatever its answer said."""
    db.refresh(job)
    return bool(job.provider_job_id)


def _submit_failed(db: Session, job: models.VideoJob, e: Exception, provider_label: str, model: str) -> None:
    """Never leave a "submitted" row without a provider job: the sweeper
    would poll nothing until the deadline and block recomposes."""
    from ..providers.openrouter_errors import OpenRouterError

    job.status = "failed"
    job.error = f"submit failed: {e}"[:1000]
    job.provider = provider_label or ("openrouter" if isinstance(e, OpenRouterError) else "")
    job.model = model
    if isinstance(e, OpenRouterError):
        job.context_json = {**(job.context_json or {}), "error": e.fields()}
    job.completed_at = _now()
    job.next_check_at = job.completed_at  # parked, as fail() leaves it (late_due)
    db.commit()


# ---------- waiting for credit ----------
#
# The row is the whole state, so nothing is held in a worker and a restart
# loses nothing: status "submitted" with no provider job, and in context_json
# the request as it was sent (_REQUEST) and what the wait has seen (_WAIT).
# The sweeper checks it every IN_FLIGHT_POLL_SECONDS (check → _wait_step).
#
# Each send is claimed first (submitted → "sending"), so two workers can't
# both send it. Only the same refusal, which starts nothing, puts it back in
# line. Without an answer (a timeout, a dropped connection, a worker that
# died) it stays "sending" and is never sent again: OpenRouter may have taken
# it. Its webhook still completes it.
#
# Several clips wait in line, oldest first, and a new clip joins the end
# unsent. Only the first in line watches for freed credit; once it is taken,
# the next one tries, until one is refused.


def _waiting():
    """SQL filter: rows waiting for credit (an OpenRouter clip not sent yet)."""
    J = models.VideoJob
    return and_(J.status == "submitted", J.provider == "openrouter", J.provider_job_id == "")


def is_waiting(job: models.VideoJob) -> bool:
    return job.status == "submitted" and not job.provider_job_id and _WAIT in (job.context_json or {})


def _line(db: Session) -> list[models.VideoJob]:
    """The clips waiting for credit, first in line first."""
    return [j for j in db.query(models.VideoJob).filter(_waiting()).order_by(models.VideoJob.id) if is_waiting(j)]


def keep_waiting_time(job: models.VideoJob, wait: dict) -> None:
    """`job` stands in for a clip that had waited since wait["since"]."""
    if is_waiting(job) and wait.get("since"):
        job.context_json = {**job.context_json, _WAIT: {**job.context_json[_WAIT], "since": wait["since"]}}


def _wait_for_credit(db: Session, job: models.VideoJob, request: dict, model: str, *,
                     tried: bool) -> models.VideoJob:
    log.info("video job %s: OpenRouter credit held by in-flight jobs; waiting, then sending once more", job.id)
    now, J = _now(), models.VideoJob
    ctx = {k: v for k, v in (job.context_json or {}).items() if k != _SENDING}
    line = _line(db)
    if line:  # joins others: what they have seen counts here too
        seen = {k: line[-1].context_json[_WAIT].get(k) or [] for k in ("running", "known")}
    else:
        done, running = _finished_at_openrouter(db)
        seen = {"running": sorted(running), "known": sorted(done)}
    ctx.update({"waited_for_credit": True, _REQUEST: request,
                _WAIT: {"since": now.isoformat(), "tried": tried, **seen}})
    # Refused, so not on its way any more. In one step with the check for a
    # Cancel: one a moment later finds it waiting, and drops it itself.
    queued = db.execute(update(J).where(J.id == job.id, J.status.in_(("sending", "submitted")),
                                        J.error != CANCELLED_SENDING).values(
        status="submitted", provider="openrouter", model=str(request.get("model") or model), context_json=ctx,
        next_check_at=now + timedelta(seconds=IN_FLIGHT_POLL_SECONDS), updated_at=now))
    db.commit()
    db.refresh(job)
    if queued.rowcount != 1:
        _drop_cancelled(db, job)
        return job
    _show_wait(db, job, WAITING_FOR_CREDIT)
    return job


def _wait_for_answer(db: Session, job: models.VideoJob) -> models.VideoJob:
    """The request went out and no answer came back: OpenRouter may be making
    the clip. Its webhook or the deadline settles it (check)."""
    db.refresh(job)
    if job.provider_job_id:  # the webhook has said already
        return job
    if job.status == "sending":
        log.warning("video job %s: OpenRouter didn't answer the send; not sending it again", job.id)
        _show_wait(db, job, WAITING_FOR_ANSWER)
    return job


def _show_wait(db: Session, job: models.VideoJob, text: str) -> None:
    """The note on what the clip is for: `text`, or "" to take it down."""
    if job.purpose in HOOK_PURPOSES:
        row, before = db.get(models.HookVariant, job.ref_id), ""
    elif job.purpose == "studio":
        row, before = db.get(models.AssetGenerationJob, job.ref_id), ""
        if text not in (FETCHING_AGAIN, "") or row is None or row.status != "polling":
            return  # cancelled, deleted, or a wait the Studio doesn't show
    else:
        row, before = db.get(models.VideoShot, job.ref_id), str((job.context_json or {}).get("note") or "")
    if row is None:
        return
    db.refresh(row)
    if text:
        row.error = text
    elif row.error in _NOTES:
        row.error = before
    db.commit()


def _finished_at_openrouter(db: Session, known: frozenset = frozenset()) -> tuple[set, set]:
    """(finished, running): ids of our running OpenRouter jobs (not in
    `known`) that OpenRouter reports finished, and the others. Asked of
    OpenRouter itself, since our row may not have heard yet: POLL_AT_ONCE of
    them a time, in turn. One not asked about counts as running: wrong now
    and then, which costs only an early try."""
    q = (db.query(models.VideoJob)
         .filter(models.VideoJob.provider == "openrouter", models.VideoJob.status.in_(ACTIVE),
                 models.VideoJob.provider_job_id != ""))
    if known:
        q = q.filter(models.VideoJob.id.notin_(list(known)))
    jobs = q.order_by(models.VideoJob.id).all()
    done, running = set(), {j.id for j in jobs}
    turn = int(_now().timestamp() // IN_FLIGHT_POLL_SECONDS) * POLL_AT_ONCE % max(len(jobs), 1)
    for job in (jobs[turn:] + jobs[:turn])[:POLL_AT_ONCE]:
        try:
            state = provider_for(job).poll(_submitted(job)).state
        except Exception as e:  # noqa: BLE001 — can't tell: keep waiting
            log.info("video job %s: status while waiting for credit: %s", job.id, e)
            continue
        if state in ("succeeded", "failed"):
            running.discard(job.id)
            done.add(job.id)
    return done, running


def _freed(db: Session, wait: dict) -> tuple[bool, dict]:
    """(whether a job has given its credit back since the wait began, the
    wait as seen now). Only a job seen running counts: one that had already
    finished freed nothing for this 402."""
    seen, known = set(wait.get("running") or []), set(wait.get("known") or [])
    # Settled here already. (One failed at our own deadline may still be
    # running, and holding its credit, at OpenRouter.)
    done = {j.id for j in db.query(models.VideoJob).filter(models.VideoJob.id.in_(list(seen)))
            if j.status not in ACTIVE and "late_until" not in (j.context_json or {})}
    if not done:
        finished, running = _finished_at_openrouter(db, frozenset(known))
        done = finished & seen
        known |= finished - seen  # first seen already finished: never counts
        seen = (seen | running) - done
    return bool(done), {**wait, "running": sorted(seen - done), "known": sorted(known)}


def _wait_step(db: Session, job: models.VideoJob) -> str:
    """One look at a waiting clip: drop it, keep it waiting, or send it. Sent,
    the next in line tries at once, until one isn't taken: a refusal costs
    nothing, and there may be room for several."""
    out = _wait_once(db, job)
    sent = out
    while sent == "sent":
        line = _line(db)
        if not line:
            break
        sent = _wait_once(db, line[0], now=True)
    return out


def _wait_once(db: Session, job: models.VideoJob, *, now: bool = False) -> str:
    if not _still_wanted(db, job):
        return drop_waiting(db, job)
    wait = dict((job.context_json or {})[_WAIT])
    if job.purpose in ("shot", "avatar"):
        from . import pipeline

        if pipeline.waiting_clip_outdated(db, job):
            # Its shot was edited: what it asks for would be bought for nothing.
            if drop_waiting(db, job, "The shot was changed while it waited; asked for again.", tell=False) == "dropped":
                pipeline.make_waiting_clip_again(db, job, wait)
            return "replaced"
    at = _now()
    over = at >= datetime.fromisoformat(wait["since"]) + CREDIT_LINE_MAX
    due = now or over
    line = _line(db)
    if line and line[0].id == job.id and not due:
        wait.setdefault("first_since", at.isoformat())
        freed, wait = _freed(db, wait)
        every = IN_FLIGHT_WAIT_SECONDS if wait["running"] else OTHERS_WAIT_SECONDS
        due = freed or at >= datetime.fromisoformat(wait["first_since"]) + timedelta(seconds=every)
    if not due:
        job.context_json = {**(job.context_json or {}), _WAIT: wait}
        job.next_check_at = at + timedelta(seconds=IN_FLIGHT_POLL_SECONDS)
        db.commit()
        return "waiting"
    return _send_waiting(db, job, last=over and bool(wait.get("tried")))


def _send_waiting(db: Session, job: models.VideoJob, *, last: bool = False) -> str:
    """Send a waiting clip. Refused for the same held credit, it goes back in
    line, unless this was its `last` try."""
    J = models.VideoJob
    job_id, now = job.id, _now()
    ctx = {k: v for k, v in (job.context_json or {}).items() if k not in (_WAIT, _REQUEST)}
    ctx[_SENDING] = now.isoformat()
    request, since = (job.context_json or {})[_REQUEST], job.context_json[_WAIT]["since"]
    # The clip gets its whole time from when it is actually sent.
    deadline = now + timedelta(minutes=get_settings().video_job_timeout_minutes)
    claimed = db.execute(update(J).where(J.id == job_id, _waiting()).values(
        status="sending", updated_at=now, deadline_at=deadline, context_json=ctx,
        next_check_at=deadline if job.uses_webhook else now + SENDING_STALE))
    db.commit()
    if claimed.rowcount != 1:
        return "duplicate"
    from ..providers.openrouter_errors import CREDIT, TOO_BIG, OpenRouterError, going_out
    from ..providers.openrouter_video import OpenRouterVideoProvider
    from . import provider_keys

    out = {"sent": False}
    noting = going_out.set(lambda body: out.update(sent=True))
    try:
        with provider_keys.continuing():  # checked when it was asked for
            sent = OpenRouterVideoProvider(model=job.model or None).send_body(request)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        db.refresh(job)
        typed = isinstance(e, OpenRouterError)
        if job.provider_job_id or job.status != "sending" or (e.unknown if typed else out["sent"]):
            _wait_for_answer(db, job)  # OpenRouter has it, or may
            return "sending"
        if typed and e.in_flight and not last:
            done, running = _finished_at_openrouter(db)
            queued = db.execute(update(J).where(J.id == job_id, J.status == "sending",
                                                J.error != CANCELLED_SENDING).values(
                status="submitted", updated_at=_now(), next_check_at=_now() + timedelta(seconds=IN_FLIGHT_POLL_SECONDS),
                context_json={**{k: v for k, v in ctx.items() if k != _SENDING}, _REQUEST: request,
                              _WAIT: {"since": since, "tried": True, "running": sorted(running), "known": sorted(done)}}))
            db.commit()
            db.refresh(job)
            if queued.rowcount == 1:
                return "waiting"
        if _drop_cancelled(db, job):
            return "dropped"
        _show_wait(db, job, "")
        if typed:
            job.context_json = {**(job.context_json or {}), "error": e.fields()}
            db.commit()
        result = fail(db, job_id, f"submit failed: {e}")
        if typed and e.kind == CREDIT and not e.in_flight and e.reason != TOO_BIG:
            _fail_line(db, e)
        return result
    finally:
        going_out.reset(noting)
    db.refresh(job)
    job.provider_job_id, job.polling_url = sent.job_id, sent.polling_url or ""
    if job.error == CANCELLED_SENDING:
        job.error = ""  # taken all the same, so it is made and kept
    if (sent.raw or {}).get("duration"):
        job.context_json = {**(job.context_json or {}), "duration": sent.raw["duration"]}
    db.commit()
    # Its webhook may have finished it already: then the status is not ours.
    db.execute(update(J).where(J.id == job_id, J.status == "sending").values(
        status="submitted", next_check_at=_now() + timedelta(seconds=_poll_interval(job)), updated_at=_now()))
    db.commit()
    # The clips behind it now wait on this one too.
    for other in _line(db):
        w = dict(other.context_json[_WAIT])
        w["running"] = sorted({*(w.get("running") or []), job_id})
        other.context_json = {**other.context_json, _WAIT: w}
    db.commit()
    db.refresh(job)
    _show_wait(db, job, "")
    return "sent"


def _fail_line(db: Session, e: Exception) -> None:
    """The credit has really run out (or the key's limit): every clip in line
    would only be refused the same, minutes apart. All fail now."""
    for job in _line(db):
        taken = db.execute(update(models.VideoJob).where(models.VideoJob.id == job.id, _waiting())
                           .values(status="running", updated_at=_now()))  # ours, for fail(): not one being sent
        db.commit()
        if taken.rowcount != 1:
            continue
        db.refresh(job)
        _show_wait(db, job, "")
        job.context_json = {**{k: v for k, v in job.context_json.items() if k not in (_WAIT, _REQUEST)},
                            "error": e.fields()}
        db.commit()
        fail(db, job.id, f"submit failed: {e}")


def _still_wanted(db: Session, job: models.VideoJob) -> bool:
    """Whether a waiting clip should still be sent: what it is for wasn't
    cancelled, deleted or made again meanwhile."""
    from . import pipeline

    if job.purpose in HOOK_PURPOSES:
        from . import hook_lab

        return hook_lab._job_variant(db, job) is not None
    if job.purpose == "studio":
        return pipeline._studio_wanted(job.ref_id)
    return pipeline._clip_wanted(job)


def drop_waiting(db: Session, job: models.VideoJob,
                 why: str = "Cancelled while waiting for OpenRouter credit; nothing was sent.", *,
                 tell: bool = True, refused: bool = False) -> str:
    """Take a clip out of the line: nothing is sent or paid for, and nothing
    else is made in its place. `tell`: settle its shot too. `refused`: one
    whose send was refused, before it is in line again."""
    job_id, J = job.id, models.VideoJob
    unsent = and_(J.status == "sending", J.provider_job_id == "") if refused else _waiting()
    res = db.execute(update(J).where(J.id == job_id, unsent).values(
        status="failed", error=why,
        completed_at=_now(), next_check_at=_now(), updated_at=_now()))
    db.commit()
    if res.rowcount != 1:
        return "duplicate"
    db.refresh(job)
    job.next_check_at = job.completed_at  # parked (late_due)
    job.context_json = {k: v for k, v in (job.context_json or {}).items() if k not in (_WAIT, _REQUEST)}
    db.commit()
    if tell and job.purpose in ("shot", "avatar"):
        from . import pipeline

        pipeline.on_waiting_clip_dropped(db, job)
    return "dropped"


# In `error` while a clip is being sent: a Cancel came meanwhile. It can't
# take the request back, but a clip OpenRouter then refuses isn't sent again.
# (Its own column, so writing it never meets a write of context_json.)
CANCELLED_SENDING = "Cancelled while it was being sent."


def cancel_sending(db: Session, job: models.VideoJob) -> bool:
    """Mark a clip that is being sent as cancelled. False: it isn't, any more."""
    J = models.VideoJob
    res = db.execute(update(J).where(J.id == job.id, J.status == "sending", J.provider_job_id == "")
                     .values(error=CANCELLED_SENDING))
    db.commit()
    db.refresh(job)
    return res.rowcount == 1


def _drop_cancelled(db: Session, job: models.VideoJob) -> bool:
    """OpenRouter refused the clip: drop it if it was cancelled while it was
    being sent. True when dropped."""
    db.refresh(job)
    if job.error != CANCELLED_SENDING:
        return False
    if job.purpose in ("shot", "avatar"):
        from . import pipeline

        pipeline.on_cancelled_reroll_refused(db, job)
    return drop_waiting(db, job, "Cancelled while it was being sent; OpenRouter didn't take it, so nothing was "
                                 "paid for.", refused=True) == "dropped"


def provider_for(job: models.VideoJob):
    """The provider that *submitted* this job — not whatever video model is
    active now (Avatar IV jobs, or jobs submitted before a model switch)."""
    if job.provider == "mock":
        from ..providers.mock_video import get_singleton

        return get_singleton()
    if job.provider == "sogni":
        from ..providers.sogni import SogniVideoProvider

        return SogniVideoProvider(model=job.model or None)
    if job.provider == "runware":
        from ..providers.runware import RunwareVideoProvider

        return RunwareVideoProvider(model=job.model or None)
    from ..providers.openrouter_video import OpenRouterVideoProvider

    return OpenRouterVideoProvider(model=job.model or None)


def _submitted(job: models.VideoJob) -> SubmittedJob:
    return SubmittedJob(provider=job.provider, model=job.model, job_id=job.provider_job_id,
                        polling_url=job.polling_url,
                        raw={"duration": (job.context_json or {}).get("duration")})


# ---------- check / complete / fail ----------


def check(db: Session, job_id: int) -> str:
    """Poll the provider once. Returns the job's status afterwards."""
    job = db.get(models.VideoJob, job_id)
    if job is None or job.status not in ACTIVE:
        return job.status if job else "missing"
    if is_waiting(job):
        return _wait_step(db, job)
    if job.status == "sending" and job.provider_job_id:
        job.status = "submitted"  # OpenRouter has told us it took it: read it like any other
        db.commit()
    if job.status == "sending":
        started = datetime.fromisoformat((job.context_json or {})[_SENDING])
        until = job.deadline_at if job.uses_webhook else started + SENDING_STALE
        if _now() < until:
            job.next_check_at = until
            db.commit()
            return "sending"
        job.context_json = {**(job.context_json or {}), "error": {"kind": "unknown"}}
        job.provider = job.provider or "openrouter"
        db.commit()
        return fail(db, job_id, "OpenRouter never said whether it took this clip, so it may have made it, and "
                                "billed it. It wasn't sent again.")
    from ..providers.openrouter_errors import OpenRouterError

    job.checks += 1
    fetching = made(job)
    try:
        st = provider_for(job).poll(_submitted(job))
    except OpenRouterError as e:
        if fetching and e.status_code == 404:
            return fail(db, job_id, GONE)
        if not e.transient and not fetching:
            # A refusal of the poll itself (the job is unknown, the key or
            # its credit is gone): asking again until the deadline won't help.
            job.context_json = {**(job.context_json or {}), "error": e.fields()}
            db.commit()
            if job.provider == "openrouter" and e.status_code != 404:
                # The job itself may still finish, and bill: read it later.
                return _fail_then_check_later(db, job_id, f"poll failed: {e} It is checked again later; "
                                                          "a cost it reports is recorded.")
            return fail(db, job_id, f"poll failed: {e}")
        log.warning("video job %s poll error: %s", job_id, e)
        st = None
    except Exception as e:  # noqa: BLE001 — transient; try again next sweep
        if fetching and getattr(e, "status", None) == 404:
            return fail(db, job_id, GONE)
        log.warning("video job %s poll error: %s", job_id, e)
        st = None
    if st is not None and st.state == "succeeded":
        db.commit()
        return complete(db, job_id, cost=st.cost, result_url=st.result_url)
    if fetching and st is not None and st.state == "failed":
        return fail(db, job_id, GONE)  # expired or deleted there: asking again won't bring it back
    if fetching:
        # It was finished before: no link this time. The deadline is for
        # making a clip, not for fetching one.
        db.commit()
        mark = _claim_download(db, job_id)
        if mark is None:
            return "duplicate"
        return _fetch_again(db, job_id, mark, "no link to it" if st is not None else "no answer")
    if st is not None and st.state == "failed":
        return fail_reported(db, job_id, st.error or "provider reported failure", cost=st.cost, kind=st.kind)
    if _now() > job.deadline_at:
        db.commit()
        if job.provider == "openrouter":
            # It may still finish, and bill, at OpenRouter: failed for the
            # render now, read again later (late_check).
            minutes = get_settings().video_job_timeout_minutes
            return _fail_then_check_later(db, job_id, f"timed out after {minutes} min: OpenRouter hadn't "
                                                      "finished it. It is checked again later; a cost it "
                                                      "reports is recorded.")
        if job.provider == "runware":
            # Accepted by Runware, which may still finish (and bill) it after
            # we stop asking: count the estimate (ledger and monthly cap).
            try:
                _record_spend(db, job)
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("video job %s: couldn't record the spend of a timed-out job", job_id)
        return fail(db, job_id, f"timed out after {get_settings().video_job_timeout_minutes} min")
    if st is not None and st.state == "running":
        job.status = "running"
    job.next_check_at = _now() + timedelta(seconds=_poll_interval(job))
    db.commit()
    return job.status


def fail_reported(db: Session, job_id: int, error: str, *, cost: Optional[float] = None,
                  kind: Optional[str] = None) -> str:
    """A job the provider reports failed (poll or webhook): keep its typed
    kind, record what it was billed, then fail it."""
    job = db.get(models.VideoJob, job_id)
    if job is None or job.status not in ACTIVE:
        return job.status if job else "missing"
    if kind:
        job.context_json = {**(job.context_json or {}), "error": {"kind": kind}}
    if cost:
        # What ran was billed (OpenRouter charges a failed job only that).
        job.cost_usd = cost
        db.commit()
        _record_spend(db, job)
    db.commit()
    return fail(db, job_id, error)


def _fail_then_check_later(db: Session, job_id: int, error: str) -> str:
    """Fail the job for its render now, and arm a late check (late_check)
    of what OpenRouter finally does with it, and bills."""
    job = db.get(models.VideoJob, job_id)
    job.context_json = {**(job.context_json or {}),
                        "late_until": (_now() + timedelta(hours=LATE_CHECK_HOURS)).isoformat()}
    db.commit()
    result = fail(db, job_id, error)
    job = db.get(models.VideoJob, job_id)
    job.next_check_at = _now() + timedelta(minutes=LATE_CHECK_MINUTES)
    db.commit()
    return result


def late_check(db: Session, job_id: int) -> str:
    """Read again an OpenRouter job failed at our deadline (check()). It
    finished: its reported cost is recorded and its clip kept on the job.
    It expired or failed: nothing is recorded unless it reports a cost, and
    the job's error says which. Still running past LATE_CHECK_HOURS: given
    up, with nothing recorded. Returns what happened."""
    job = db.get(models.VideoJob, job_id)
    ctx = dict(job.context_json or {}) if job is not None else {}
    if job is None or job.status != "failed" or "late_until" not in ctx:
        return "not late"
    until = datetime.fromisoformat(ctx["late_until"])

    def settle(note: str, outcome: str) -> str:
        ctx.pop("late_until", None)
        ctx["late"] = outcome
        job.context_json = ctx
        job.next_check_at = job.completed_at  # parked again
        job.error = f"{job.error} {note}"[:800]
        db.commit()
        return outcome

    try:
        st = provider_for(job).poll(_submitted(job))
        ctx["late_read_at"] = _now().isoformat()  # when its state was last read
    except Exception as e:  # noqa: BLE001
        log.warning("video job %s late check: %s", job_id, e)
        from ..providers.openrouter_errors import plain

        ctx["late_error"] = plain(str(e), 200)
        st = None
    if st is not None and st.state == "succeeded":
        job.cost_usd = st.cost
        db.commit()
        _record_spend(db, job)  # its reported cost, else the rate-card estimate (as complete() does)
        try:
            from . import storage

            data = provider_for(job).download(_submitted(job), result_url=st.result_url)
            out_dir = storage.render_subdir(job.project_id) if job.project_id else \
                (get_settings().data_path / "studio" / "clips")
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"vjob_{job.id}.mp4"
            _save(path, data)
            job.result_path = str(path)
            kept = "; its clip is kept"
        except Exception as e:  # noqa: BLE001
            log.warning("video job %s late check: download failed: %s", job_id, e)
            if _now() <= until:  # paid for: try again at the next late check
                ctx["late_made"] = True
                job.context_json = ctx
                job.next_check_at = _now() + timedelta(minutes=LATE_CHECK_MINUTES)
                db.commit()
                return "waiting"
            kept = "; its clip couldn't be downloaded"
        billed = (f"billed ${st.cost:.2f} (recorded)" if st.cost is not None
                  else "reported no cost (the rate-card estimate is recorded)")
        return settle(f"OpenRouter finished it later and {billed}{kept}.", "finished")
    if ctx.get("late_made") and ((st is not None and st.state == "failed") or _now() > until):
        return settle("OpenRouter finished it later and billed it (recorded), but its clip couldn't be downloaded "
                      "before it was gone.", "finished")
    if st is not None and st.state == "failed":
        if st.cost:
            job.cost_usd = st.cost
            db.commit()
            _record_spend(db, job)
            return settle(f"OpenRouter then stopped it ({st.kind or 'failed'}) and billed ${st.cost:.2f} (recorded).",
                          "billed")
        what = "expired it" if st.kind == "expired" else "failed it"
        return settle(f"OpenRouter then {what} without billing; nothing was recorded.", st.kind or "failed")
    if _now() > until:
        last = ctx.get("late_read_at")
        if not last or _now() - datetime.fromisoformat(last) > timedelta(minutes=LATE_CHECK_MINUTES * 3):
            # Not read lately: it may have finished, and been billed, unseen.
            since = f"after {last[:16].replace('T', ' ')} UTC" if last else f"for {LATE_CHECK_HOURS} h"
            return settle(f"It couldn't be read again {since} "
                          f"({ctx.get('late_error') or 'no answer'}); nothing was recorded, "
                          "though OpenRouter may have billed it.", "unread")
        return settle(f"OpenRouter still hadn't finished it {LATE_CHECK_HOURS} h later; nothing was recorded.",
                      "gave up")
    job.context_json = ctx
    job.next_check_at = _now() + timedelta(minutes=LATE_CHECK_MINUTES)
    db.commit()
    return "waiting"


def late_due(db: Session, limit: int = 20) -> list[int]:
    """Failed OpenRouter jobs waiting for a late check that are due."""
    now = _now()
    rows = (db.query(models.VideoJob)
            .filter(models.VideoJob.status == "failed", models.VideoJob.provider == "openrouter",
                    models.VideoJob.next_check_at <= now,
                    # Only jobs a late check armed (fail() parks the rest at
                    # completed_at), so old failures can't crowd them out.
                    models.VideoJob.next_check_at > models.VideoJob.completed_at,
                    models.VideoJob.completed_at >= now - timedelta(hours=LATE_CHECK_HOURS + 1))
            .order_by(models.VideoJob.next_check_at).limit(limit * 5).all())
    return [j.id for j in rows if "late_until" in (j.context_json or {})][:limit]


def _claim(db: Session, job_id: int, to: str) -> bool:
    """Move an active job to `to` exactly once (webhook vs sweeper races)."""
    res = db.execute(
        update(models.VideoJob)
        .where(models.VideoJob.id == job_id, models.VideoJob.status.in_(ACTIVE))
        .values(status=to, updated_at=_now())
    )
    db.commit()
    return res.rowcount == 1


def _claim_download(db: Session, job_id: int) -> Optional[datetime]:
    """Claim an active job to download its clip. The mark of this claim (the
    `updated_at` it wrote), or None when another worker has it. A download
    slower than COMPLETING_STALE_SECONDS is started a second time while the
    first may still be going: only the mark's owner may say it failed, and
    whichever arrives first completes the job (complete())."""
    mark = _now()
    J = models.VideoJob
    res = db.execute(update(J).where(J.id == job_id, J.status.in_(ACTIVE))
                     .values(status="completing", updated_at=mark))
    db.commit()
    return mark if res.rowcount == 1 else None


def _write_part(path: Path, data: bytes) -> Path:
    """`data` in a file of this attempt's own next to `path`, to be moved
    there whole (a full disk or a killed worker leaves no half clip)."""
    if not data:
        raise RuntimeError("provider returned an empty video")
    part = path.with_name(f"{path.stem}.{secrets.token_hex(4)}.part.mp4")
    try:
        part.write_bytes(data)
    except OSError:
        part.unlink(missing_ok=True)
        raise
    return part


def _save(path: Path, data: bytes) -> None:
    os.replace(_write_part(path, data), path)


def made(job: models.VideoJob) -> bool:
    """The provider finished (and billed) this clip, but it hasn't reached us."""
    return _FETCH in (job.context_json or {})


def _fetch_again(db: Session, job_id: int, mark: datetime, why: str, *, cost: Optional[float] = None) -> str:
    """A job claimed for download (`mark`: _claim_download) whose clip is made
    and paid for but didn't reach us: its spend is recorded, once, and check()
    fetches it again later. Failed only after FETCH_FOR, or when its shot has
    a newer clip. "duplicate" when the claim is no longer this worker's."""
    from ..providers.openrouter_errors import plain

    why = plain(why, 200)  # no links: they can open the clip
    job = db.get(models.VideoJob, job_id)
    db.refresh(job)
    now = _now()
    was = (job.context_json or {}).get(_FETCH) or {}
    since, tries = was.get("since") or now.isoformat(), int(was.get("tries") or 0) + 1
    log.warning("video job %s: the finished clip didn't reach us (try %s): %s", job_id, tries, why)
    # The try right after a failure comes soon: most are a dropped connection.
    wait = min(FETCH_AGAIN_MAX, FETCH_AGAIN_SECONDS * 2 ** min(tries - 1, 10))
    J = models.VideoJob
    res = db.execute(
        update(J).where(J.id == job_id, J.status == "completing", J.updated_at == mark)
        .values(status="running", updated_at=now, next_check_at=now + timedelta(seconds=wait),
                cost_usd=cost if cost is not None else job.cost_usd,
                context_json={**(job.context_json or {}), _FETCH: {"since": since, "tries": tries}})
        .execution_options(synchronize_session=False))
    db.commit()
    if res.rowcount != 1:
        return "duplicate"  # another worker took it on, or finished it
    db.refresh(job)
    try:
        _record_spend(db, job)  # now, or the ledger and the monthly cap don't see it meanwhile
    except Exception:  # noqa: BLE001 — never in the way of the clip
        db.rollback()
        log.exception("video job %s: couldn't record the spend of a clip not downloaded yet", job_id)
    if job.purpose in ("shot", "avatar"):
        from .pipeline import _newer_job

        if _newer_job(db, job):
            return fail(db, job_id, "The clip was made, but downloading it was interrupted; a newer one is used.")
    if now - datetime.fromisoformat(since) >= FETCH_FOR:
        hours = int(FETCH_FOR.total_seconds() // 3600)
        return fail(db, job_id, f"The clip was made and paid for, but it couldn't be downloaded for {hours} hours "
                                f"({why}). Making it again is paid for again.")
    _show_wait(db, job, FETCHING_AGAIN)
    return "fetching again"


def complete(db: Session, job_id: int, *, cost: Optional[float] = None,
             result_url: Optional[str] = None) -> str:
    from . import storage

    mark = _claim_download(db, job_id)
    if mark is None:
        return "duplicate"
    job, part = db.get(models.VideoJob, job_id), None
    try:
        data = provider_for(job).download(_submitted(job), result_url=result_url)
        out_dir = storage.render_subdir(job.project_id) if job.project_id else \
            (get_settings().data_path / "studio" / "clips")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"vjob_{job.id}.mp4"
        part = _write_part(path, data)
        if (job.context_json or {}).get("audio") is False:
            _strip_unasked_audio(part, job)
        # Exactly one download completes the job, whichever worker's it is:
        # the handler below may submit the next paid clip. The file is moved
        # inside the same transaction, so it is there when the job says so.
        J, now = models.VideoJob, _now()
        won = db.execute(
            update(J).where(J.id == job_id, J.status.in_((*ACTIVE, "completing")))
            .values(status="completed", result_path=str(path), completed_at=now, updated_at=now,
                    cost_usd=cost if cost is not None else job.cost_usd)
            .execution_options(synchronize_session=False)).rowcount == 1
        if won:
            os.replace(part, path)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        if part is not None:
            part.unlink(missing_ok=True)
        return _fetch_again(db, job_id, mark, str(e) or type(e).__name__, cost=cost)
    if not won:
        part.unlink(missing_ok=True)
        log.info("video job %s: a second download of the same clip arrived; dropped", job_id)
        return "duplicate"
    db.refresh(job)
    _record_spend(db, job)
    if made(job):
        _show_wait(db, job, "")
    try:
        dispatch_completed(db, job)
    except Exception:  # noqa: BLE001
        log.exception("video job %s: completion handler failed", job_id)
    return "completed"


def _strip_unasked_audio(path: Path, job: models.VideoJob) -> None:
    """Remux a clip asked for without sound to its picture only (a stream
    copy: fast, lossless), when the model sent a sound track anyway.
    OpenRouter's Wan 3.0 ignores generate_audio false; its track runs past
    the picture (20-80 ms), which pushed the container's length past the last
    frame. The file keeps its path; on any trouble the original is kept."""
    import json
    import subprocess

    def streams(p: Path) -> dict[str, float]:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration",
                              "-of", "json", str(p)], capture_output=True, text=True, timeout=60)
        found: dict[str, float] = {}
        for st in json.loads(out.stdout or "{}").get("streams", []):
            kind = st.get("codec_type")
            if kind in ("video", "audio") and kind not in found:
                try:
                    found[kind] = float(st.get("duration") or 0.0)
                except (TypeError, ValueError):
                    found[kind] = 0.0
        return found

    try:
        before = streams(path)
        if "audio" not in before or "video" not in before:
            return
        tmp = path.with_name(f"{path.stem}.picture.mp4")
        rc = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-map", "0:v:0", "-c", "copy",
                             "-an", str(tmp)], capture_output=True, timeout=300).returncode
        if rc != 0 or "audio" in streams(tmp):
            tmp.unlink(missing_ok=True)
            log.warning("video job %s: couldn't strip the unasked-for sound; kept as downloaded", job.id)
            return
        os.replace(tmp, path)
        log.info("video job %s (%s): stripped a sound track the request didn't ask for (%+d ms past the picture)",
                 job.id, job.model or job.provider, round((before["audio"] - before["video"]) * 1000))
    except Exception:  # noqa: BLE001 — the clip as downloaded is still usable
        log.warning("video job %s: couldn't check the clip's sound; kept as downloaded", job.id, exc_info=True)


def fail(db: Session, job_id: int, error: str) -> str:
    if not _claim(db, job_id, "failed"):
        return "duplicate"
    job = db.get(models.VideoJob, job_id)
    job.error = (error or "failed")[:800]
    job.completed_at = _now()
    # Parked: a failed job is checked again only when a late check pushes
    # this past completed_at (late_due filters on that).
    job.next_check_at = job.completed_at
    db.commit()
    try:
        dispatch_failed(db, job)
    except Exception:  # noqa: BLE001
        log.exception("video job %s: failure handler failed", job_id)
    return "failed"


def _record_spend(db: Session, job: models.VideoJob) -> None:
    from . import spend

    spend.record_video_job(db, job)


# ---------- dispatch ----------


def dispatch_completed(db: Session, job: models.VideoJob) -> None:
    from . import provider_keys, spend

    # Follow-on paid work (next ambient segment, music, fallback clips) is
    # attributed to the same project / render, and finishes even if its
    # provider was switched off meanwhile (the run was already paid for).
    with spend.scope(project_id=job.project_id, render_id=job.render_id), provider_keys.continuing():
        _dispatch_completed(db, job)


def _dispatch_completed(db: Session, job: models.VideoJob) -> None:
    if job.purpose in ("shot", "avatar"):
        from . import pipeline

        pipeline.on_shot_clip_ready(db, job)
    elif job.purpose == "ambient_segment":
        from . import ambient

        ambient.on_segment_ready(db, job)
    elif job.purpose == "studio":
        from . import pipeline

        pipeline.on_studio_clip_ready(db, job)
    elif job.purpose in HOOK_PURPOSES:
        from . import hook_lab

        hook_lab.on_clip_ready(db, job)


def dispatch_failed(db: Session, job: models.VideoJob) -> None:
    from . import provider_keys, spend

    with spend.scope(project_id=job.project_id, render_id=job.render_id), provider_keys.continuing():
        _dispatch_failed(db, job)


def _dispatch_failed(db: Session, job: models.VideoJob) -> None:
    if job.purpose in ("shot", "avatar"):
        from . import pipeline

        pipeline.on_shot_clip_failed(db, job)
    elif job.purpose == "ambient_segment":
        from . import ambient

        ambient.on_segment_failed(db, job)
    elif job.purpose == "studio":
        from . import pipeline

        pipeline.on_studio_clip_failed(db, job)
    elif job.purpose in HOOK_PURPOSES:
        from . import hook_lab

        hook_lab.on_clip_failed(db, job)


def still_in_progress():
    """SQL filter for jobs that can still finish: submitted / running, or
    being downloaded by a worker that claimed them recently. A "completing"
    job whose worker died never finishes, so it stops counting."""
    from sqlalchemy import or_

    cutoff = _now() - timedelta(seconds=COMPLETING_STALE_SECONDS)
    return or_(models.VideoJob.status.in_(ACTIVE),
               and_(models.VideoJob.status == "completing", models.VideoJob.updated_at >= cutoff))


def pending_for(db: Session, *, project_id: int,
                purposes: tuple[str, ...] = ("shot", "avatar")) -> int:
    """Clips of the project still being made: storyboard shots by default.
    Hook-lab clips (HOOK_PURPOSES) only when asked for: they never feed a
    storyboard compose or recompose, so waiting on them there would leave
    a re-roll's recompose waiting with nothing to wake it."""
    return len(pending(db, project_id=project_id, purposes=purposes))


def pending(db: Session, *, project_id: int,
            purposes: tuple[str, ...] = ("shot", "avatar")) -> list[models.VideoJob]:
    """The clips pending_for counts."""
    return (db.query(models.VideoJob)
            .filter(models.VideoJob.project_id == project_id,
                    models.VideoJob.purpose.in_(purposes),
                    still_in_progress())
            .all())


def waiting_for(db: Session, *, project_id: int,
                purposes: tuple[str, ...] = ("shot", "avatar")) -> list[models.VideoJob]:
    """Of pending_for, the clips not sent yet (waiting for credit): nothing
    is billed for one that is cancelled."""
    return [j for j in _line(db) if j.project_id == project_id and j.purpose in purposes]


def fail_stuck_completing(db: Session, limit: int = 50) -> int:
    """Jobs left in "completing" by a worker that died mid-download (deploy,
    out of memory, restart): the clip is made and paid for, so it is fetched
    again (_fetch_again). Returns how many were failed instead: given up, or
    their shot has a newer clip."""
    cutoff = _now() - timedelta(seconds=COMPLETING_STALE_SECONDS)
    stuck = [j.id for j in db.query(models.VideoJob.id)
             .filter(models.VideoJob.status == "completing", models.VideoJob.updated_at <= cutoff)
             .order_by(models.VideoJob.id).limit(limit)]
    failed = 0
    for jid in stuck:
        # Claimed by touching it, so only one sweeper takes it on, and a
        # worker still at it can no longer say it failed.
        mark = _now()
        res = db.execute(
            update(models.VideoJob)
            .where(models.VideoJob.id == jid, models.VideoJob.status == "completing",
                   models.VideoJob.updated_at <= cutoff)
            .values(updated_at=mark)
        )
        db.commit()
        if res.rowcount == 1 and _fetch_again(db, jid, mark, "downloading it was interrupted") == "failed":
            failed += 1
    return failed


# ---------- webhook ----------


class WebhookRejected(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def verify_signature(raw: bytes, header: Optional[str], secret: str, *, now: Optional[float] = None) -> None:
    """OpenRouter: X-OpenRouter-Signature: t=<unix>,v1=<hex HMAC-SHA256 of
    "{t},{raw body}">. Rejects bad/missing signatures and stale timestamps."""
    if not header:
        raise WebhookRejected(401, "missing X-OpenRouter-Signature")
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, v1 = parts.get("t"), parts.get("v1")
    if not t or not v1 or not t.isdigit():
        raise WebhookRejected(401, "malformed signature header")
    if abs((now or time.time()) - int(t)) > 300:
        raise WebhookRejected(401, "stale signature timestamp")
    expected = hmac.new(secret.encode(), f"{t},".encode() + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, v1):
        raise WebhookRejected(401, "signature mismatch")


def handle_webhook(db: Session, token: str, raw: bytes, signature: Optional[str]) -> str:
    import json

    from ..workers.jobs import complete_video_job, fail_video_job
    from ..workers.queue import enqueue

    secret = get_settings().openrouter_webhook_secret
    if secret:
        verify_signature(raw, signature, secret)
    job = db.query(models.VideoJob).filter(models.VideoJob.callback_token == token).first()
    if job is None:
        raise WebhookRejected(404, "unknown job")
    try:
        payload = json.loads(raw or b"{}")
    except ValueError as e:
        raise WebhookRejected(400, "invalid JSON") from e
    data = payload.get("data") or {}
    if data.get("id") and job.provider_job_id and str(data["id"]) != job.provider_job_id:
        raise WebhookRejected(400, "job id mismatch")
    if job.status not in ACTIVE:
        return "already-handled"  # retries / duplicates are no-ops
    if data.get("id") and job.status == "sending" and not job.provider_job_id:
        job.provider_job_id = str(data["id"])  # the worker that sent it hasn't said (or died)
        job.provider = job.provider or "openrouter"
        db.commit()
    kind = (payload.get("type") or "").rsplit(".", 1)[-1] or (data.get("status") or "")
    if kind == "completed":
        urls = data.get("unsigned_urls") or []
        cost = (data.get("usage") or {}).get("cost")
        enqueue(complete_video_job, job.id, float(cost) if cost is not None else None, urls[0] if urls else None)
        return "completing"
    if kind in ("failed", "cancelled", "expired"):
        if job.provider == "openrouter":
            # As a poll reads it: the typed reason, a plain message (no raw
            # provider text, no links) and what it was billed.
            from ..providers.openrouter_errors import job_failure

            why, msg = job_failure(kind, data.get("error"))
            cost = (data.get("usage") or {}).get("cost")
            enqueue(fail_video_job, job.id, msg, float(cost) if cost else None, why)
        else:
            enqueue(fail_video_job, job.id, str(data.get("error") or f"video job {kind}"))
        return kind
    return "ignored"


# ---------- sweeper ----------


def sweep(limit: int = 50) -> int:
    """Check every due active job once. Each job is claimed by bumping its
    next_check_at, so several sweepers (web workers) never double-poll."""
    from ..workers.jobs import check_video_job
    from ..workers.queue import enqueue

    db = SessionLocal()
    try:
        now = _now()
        due = [j.id for j in db.query(models.VideoJob.id)
               .filter(models.VideoJob.status.in_(ACTIVE), models.VideoJob.next_check_at <= now)
               .order_by(models.VideoJob.next_check_at).limit(limit)]
        claimed = 0
        for jid in due:
            res = db.execute(
                update(models.VideoJob)
                .where(models.VideoJob.id == jid, models.VideoJob.next_check_at <= now)
                .values(next_check_at=now + timedelta(seconds=60))
            )
            db.commit()
            if res.rowcount == 1:
                enqueue(check_video_job, jid)
                claimed += 1
        try:
            fail_stuck_completing(db)
        except Exception:  # noqa: BLE001 — never stop polling the other jobs
            db.rollback()
            log.exception("failing stuck video jobs failed")
        try:
            from ..workers.jobs import late_check_video_job

            for jid in late_due(db):
                res = db.execute(
                    update(models.VideoJob)
                    .where(models.VideoJob.id == jid, models.VideoJob.next_check_at <= now)
                    .values(next_check_at=now + timedelta(minutes=LATE_CHECK_MINUTES))
                )
                db.commit()
                if res.rowcount == 1:
                    enqueue(late_check_video_job, jid)
        except Exception:  # noqa: BLE001 — never stop polling the other jobs
            db.rollback()
            log.exception("late checks of timed-out video jobs failed")
        return claimed
    finally:
        db.close()


_stop = threading.Event()
_thread: Optional[threading.Thread] = None


def start_sweeper(interval: float = 5.0) -> bool:
    global _thread
    if _thread and _thread.is_alive():
        return False
    _stop.clear()

    def loop() -> None:
        ticks = 0
        while not _stop.wait(interval):
            ticks += 1
            try:
                sweep()
            except Exception:  # noqa: BLE001
                log.exception("video job sweep failed")
            if ticks % max(int(60 / interval), 1) == 0:
                # About once a minute: Studio jobs and renders a dead worker
                # left running, and event retention (once a day).
                try:
                    from . import sweepers

                    sweepers.run_once()
                except Exception:  # noqa: BLE001
                    log.exception("studio/render sweep failed")
                # Settle TTS costs OpenRouter reports late.
                try:
                    from . import spend

                    spend.reconcile_pending()
                except Exception:  # noqa: BLE001
                    log.exception("spend reconcile failed")
                # Small copies of pictures and clips for Studio's tiles: a
                # few seconds' worth, on their own thread (one at a time).
                try:
                    from . import thumbs

                    thumbs.start_filling()
                except Exception:  # noqa: BLE001
                    log.exception("small copies failed")
                # YouTube numbers for the results page: about every 6 hours,
                # on its own thread (one at a time) so a slow YouTube never
                # stalls job polling; never raises, no-op without YouTube.
                try:
                    from . import video_stats

                    video_stats.start_periodic()
                except Exception:  # noqa: BLE001
                    log.exception("YouTube numbers refresh failed")

    _thread = threading.Thread(target=loop, name="video-jobs", daemon=True)
    _thread.start()
    return True


def stop_sweeper() -> None:
    _stop.set()


def result_path(job: models.VideoJob) -> Path:
    return Path(job.result_path)
