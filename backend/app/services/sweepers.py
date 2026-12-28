"""Background repair, about once a minute from the video-job sweeper loop:
Studio jobs, renders and Sound Studio stories that would otherwise stay
"running" forever (a lost queue entry, a killed worker, a completion
handler that raised), and event retention once a day. Every step is a few cheap indexed queries, and
every change is a conditional UPDATE, so two web processes sweeping at
once never double-act."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from sqlalchemy import and_, func, or_, update
from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import events

log = logging.getLogger("avs.sweepers")

STUDIO_REQUEUE_AFTER = timedelta(minutes=10)
STUDIO_FAIL_PENDING_AFTER = timedelta(minutes=30)
STUDIO_POLLING_ORPHAN_AFTER = timedelta(minutes=10)
# A finished clip the normal handler should have applied by now.
STUDIO_APPLY_GRACE = timedelta(minutes=1)
RENDER_GRACE = timedelta(minutes=10)
COMPOSE_GRACE = timedelta(minutes=2)
STUCK_RENDER = ("pending", "planning", "generating_audio", "rendering")
DONE_RENDER = ("completed", "failed", "cancelled", "expired")
STOPPED = "Stopped unexpectedly; Retry continues from where it stopped"

_last_prune: float = 0.0


def _now() -> datetime:
    return datetime.utcnow()


# ---------- Studio ----------


def _fail_studio(db: Session, job_id: int, from_status: str, error: str) -> bool:
    res = db.execute(update(models.AssetGenerationJob)
                     .where(models.AssetGenerationJob.id == job_id,
                            models.AssetGenerationJob.status == from_status)
                     .values(status="failed", error=error, updated_at=_now()))
    if res.rowcount == 1:
        job = db.get(models.AssetGenerationJob, job_id)
        db.refresh(job)
        events.studio_event(db, job, "failed", error=error)
    db.commit()
    return res.rowcount == 1


def sweep_studio(db: Session, *, now: Optional[datetime] = None) -> dict:
    """Studio jobs stuck in pending / submitted / polling."""
    from ..workers.jobs import generate_asset_job
    from ..workers.queue import enqueue, queue_entry_state
    from . import pipeline, video_jobs

    now = now or _now()
    Job = models.AssetGenerationJob
    out = {"requeued": 0, "failed": 0, "applied": 0}

    # pending: the queue entry was lost (or never made it). Re-enqueue once
    # (the worker's claim is atomic, so a duplicate entry is a no-op); give
    # up after 30 minutes. A job whose entry is still queued (one worker
    # busy with a training run or a long render) is only waiting: left
    # alone, and so is everything while Redis doesn't answer.
    for job in (db.query(Job).filter(Job.status == "pending", Job.created_at <= now - STUDIO_REQUEUE_AFTER)
                .order_by(Job.id).limit(50).all()):
        if queue_entry_state(job.queue_job_id or "") != "gone":
            continue
        if job.created_at <= now - STUDIO_FAIL_PENDING_AFTER:
            if _fail_studio(db, job.id, "pending", "Couldn't start this job; try again"):
                out["failed"] += 1
            continue
        touched = job.updated_at is not None and job.updated_at > job.created_at + timedelta(seconds=30)
        if touched:
            continue  # already re-enqueued once
        res = db.execute(update(Job).where(Job.id == job.id, Job.status == "pending",
                                           Job.updated_at == job.updated_at)
                         .values(updated_at=now))
        db.commit()
        if res.rowcount == 1:
            try:
                qid = enqueue(generate_asset_job, job.id)
                db.execute(update(Job).where(Job.id == job.id, Job.status == "pending")
                           .values(queue_job_id=str(qid)[:80], updated_at=now))
                db.commit()
                out["requeued"] += 1
            except Exception:  # noqa: BLE001 — failed for good at 30 minutes
                log.exception("re-enqueueing studio job %s failed", job.id)

    # submitted: the worker died mid-generation (a timeout inside it is
    # caught and recorded, so only a hard kill leaves this).
    limit = timedelta(seconds=get_settings().queue_job_timeout_seconds) + timedelta(minutes=5)
    for (jid,) in (db.query(Job.id).filter(Job.status == "submitted", Job.updated_at <= now - limit)
                   .order_by(Job.id).limit(50).all()):
        if _fail_studio(db, jid, "submitted", "Stopped unexpectedly"):
            out["failed"] += 1

    # A join (made here by ffmpeg, time-limited) a worker claimed and still
    # running past its longest run: orphaned by a killed worker. Failed now
    # rather than after the general limit, as it no longer holds a join
    # place (join_busy). A join still queued is left to the pending rule
    # above: it may wait behind long renders, and keeps its place.
    from . import video_ops

    for (jid,) in (db.query(Job.id)
                   .filter(Job.operation == video_ops.JOIN_OP, Job.status == "submitted",
                           func.coalesce(Job.updated_at, Job.created_at) <= now - video_ops.join_stale_after())
                   .order_by(Job.id).limit(50).all()):
        if _fail_studio(db, jid, "submitted", "Stopped unexpectedly"):
            out["failed"] += 1

    # polling: a clip at the provider. Its video job finishes it, unless the
    # worker died before the video job existed, or the completion handler
    # raised (disk full, storage error).
    V = models.VideoJob
    for job in (db.query(Job).filter(Job.status == "polling", Job.updated_at <= now - STUDIO_APPLY_GRACE)
                .order_by(Job.id).limit(50).all()):
        vjob = (db.query(V).filter(V.purpose == "studio", V.ref_id == job.id)
                .order_by(V.id.desc()).first())
        if vjob is None:
            if job.updated_at <= now - STUDIO_POLLING_ORPHAN_AFTER:
                if _fail_studio(db, job.id, "polling", "Stopped unexpectedly"):
                    out["failed"] += 1
            continue
        if vjob.status in video_jobs.ACTIVE or vjob.status == "completing":
            continue  # still being made (a stuck download is failed by video_jobs)
        if vjob.completed_at and vjob.completed_at > now - STUDIO_APPLY_GRACE:
            continue  # its own handler may still be running
        if vjob.status == "completed" and vjob.result_path and Path(vjob.result_path).is_file():
            try:
                pipeline.on_studio_clip_ready(db, vjob)  # retry applying it, once
                out["applied"] += 1
                continue
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("studio job %s: applying the finished clip failed again", job.id)
            if _fail_studio(db, job.id, "polling", "The clip was made but couldn't be saved; try again"):
                out["failed"] += 1
            continue
        if vjob.status == "failed":
            try:
                pipeline.on_studio_clip_failed(db, vjob)
                out["failed"] += 1
                continue
            except Exception:  # noqa: BLE001
                db.rollback()
        if _fail_studio(db, job.id, "polling", (vjob.error or "The clip couldn't be made")[:500]):
            out["failed"] += 1
    return out


# ---------- renders ----------


def _drop_scratch(render: models.Render) -> None:
    """A compose killed mid-way leaves its tmp_<render id>/ (full-size
    intermediate video) behind: remove it with the failed render."""
    from . import render_files, storage

    try:
        render_files.drop_scratch(storage.render_subdir(render.project_id), render.id)
    except Exception:  # noqa: BLE001
        log.exception("removing the scratch dir of render %s failed", render.id)


def sweep_hook_lab(db: Session, *, now: Optional[datetime] = None) -> dict:
    """Other openings stuck between their clips and their compose."""
    from . import hook_lab

    return hook_lab.sweep(db, grace_seconds=COMPOSE_GRACE.total_seconds(), now=now or _now())


def _fail_stuck_render(db: Session, render: models.Render) -> bool:
    res = db.execute(update(models.Render)
                     .where(models.Render.id == render.id, models.Render.status == render.status,
                            models.Render.updated_at == render.updated_at)
                     .values(status="failed", error=STOPPED, updated_at=_now()))
    if res.rowcount != 1:
        db.rollback()
        return False
    db.refresh(render)
    _drop_scratch(render)
    project = db.get(models.VideoProject, render.project_id)
    from .pipeline import hook_claim_previous

    if project is not None and render.hook_variant_id is not None and hook_claim_previous(project.claim_token):
        pass  # held by the hook lab: sweep_renders gives it back once its job is gone
    elif project is not None and project.status not in ("draft", "planned", "completed", "failed", "cancelled"):
        project.status = "failed"  # so Retry works
    events.render_event(db, render, project, "failed", error=STOPPED)
    db.commit()
    return True


def sweep_renders(db: Session, *, now: Optional[datetime] = None) -> dict:
    """Renders (and plans) a dead worker left running, and renders whose
    clips are all back but whose compose was never queued."""
    from ..workers.queue import queue_entry_state
    from . import pipeline, video_jobs

    now = now or _now()
    out = {"failed": 0, "composed": 0, "projects": 0}
    limit = timedelta(seconds=get_settings().queue_job_timeout_seconds) + RENDER_GRACE
    R = models.Render
    for render in (db.query(R).filter(R.status.in_(STUCK_RENDER), R.updated_at <= now - limit)
                   .order_by(R.id).limit(50).all()):
        if _fail_stuck_render(db, render):
            out["failed"] += 1

    # generating_shots: every clip is back (or failed) but nothing composed.
    for render in (db.query(R).filter(R.status == "generating_shots", R.updated_at <= now - COMPOSE_GRACE)
                   .order_by(R.id).limit(50).all()):
        project = db.get(models.VideoProject, render.project_id)
        if project is None or project.mode == "ambient_loop":
            continue
        body = [s for s in project.shots if s.shot_type not in ("end_card", "ambient_segment")]
        if not body or any(s.status not in ("completed", "failed") for s in body):
            continue
        if video_jobs.pending_for(db, project_id=project.id) > 0:
            continue
        try:
            pipeline.maybe_compose(db, render.id)
            db.refresh(render)
            if render.status != "generating_shots":
                out["composed"] += 1
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("composing stuck render %s failed", render.id)

    # Re-rolls whose clips are all back with nothing left to recompose them
    # (a worker that died between the two; "submitting": one that died while
    # sending them, so only past the longest run). A render still going
    # settles the project itself when it ends.
    P = models.VideoProject
    for project in (db.query(P).filter(or_(
            and_(P.status == "regenerating", P.updated_at <= now - COMPOSE_GRACE),
            and_(P.status == "submitting", P.updated_at <= now - limit)))
            .order_by(P.id).limit(50).all()):
        running = db.query(R.id).filter(R.project_id == project.id, R.status.notin_(DONE_RENDER),
                                        R.hook_variant_id.is_(None)).first()
        if running is not None or video_jobs.pending_for(db, project_id=project.id) > 0:
            continue
        try:
            if project.status == "submitting":
                db.execute(update(P).where(P.id == project.id, P.status == "submitting")
                           .values(status="regenerating"))
                db.commit()
            pipeline.maybe_recompose(db, project.id)
            out["projects"] += 1
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("recomposing re-rolled project %s failed", project.id)

    # Projects claimed (planning / generating) whose job never ran or died
    # before it made a render row.
    for project in (db.query(P).filter(P.status.in_(("planning", "generating")), P.updated_at <= now - limit)
                    .order_by(P.id).limit(50).all()):
        running = db.query(R.id).filter(R.project_id == project.id, R.status.notin_(DONE_RENDER)).first()
        if running is not None or video_jobs.pending_for(
                db, project_id=project.id, purposes=("shot", "avatar", "ambient_segment")) > 0:
            continue
        if queue_entry_state(project.queue_job_id or "") != "gone":
            continue  # still waiting in a busy queue (or Redis didn't answer)
        was = project.status
        previous = pipeline.hook_claim_previous(project.claim_token)
        if previous is not None and was == "generating":
            # The hook lab's "Make videos" job is gone: the project goes back
            # to what it was (its finished video is untouched), and openings
            # the job never reached go back to drafts (nothing was paid).
            res = db.execute(update(P).where(P.id == project.id, P.status == was,
                                             P.claim_token == project.claim_token,
                                             P.updated_at == project.updated_at)
                             .values(status=previous, claim_token="", updated_at=_now()))
            if res.rowcount != 1:
                db.rollback()
                continue
            (db.query(models.HookVariant)
             .filter(models.HookVariant.project_id == project.id, models.HookVariant.status == "making",
                     models.HookVariant.render_id.is_(None))
             .update({"status": "draft"}, synchronize_session=False))
            db.commit()
            out["projects"] += 1
            continue
        res = db.execute(update(P).where(P.id == project.id, P.status == was,
                                         P.updated_at == project.updated_at)
                         .values(status="failed", claim_token="", updated_at=_now()))
        if res.rowcount != 1:
            db.rollback()
            continue
        db.refresh(project)
        if was == "planning":
            events.plan_event(db, project, "failed", error="Stopped unexpectedly; try again")
        elif project.mode == "ambient_loop":
            from . import ambient as _ambient

            _ambient.fail_unmade_clips(db, project)
            events.ambient_loop_event(db, project, "failed", error="Stopped unexpectedly; try again")
        else:
            events.emit(db, "render", "project", project.id, "failed",
                        f"Render failed: {STOPPED}", url=events.project_url(project), project_id=project.id)
        db.commit()
        out["projects"] += 1
    return out


# ---------- Sound Studio ----------

# A story job beats its heartbeat after every chapter: one that hasn't for
# this long, with its queue entry gone, was left behind by a dead worker.
SOUND_HEARTBEAT = timedelta(minutes=15)


def sweep_sound(db: Session, *, now: Optional[datetime] = None) -> dict:
    """Sound Studio stories a dead worker left 'scripting' (past the queue
    time limit, or without a heartbeat for SOUND_HEARTBEAT, with the queue
    entry gone): failed, and Resume continues where they stopped."""
    from . import sound_studio

    limit = timedelta(seconds=get_settings().queue_job_timeout_seconds) + RENDER_GRACE
    return sound_studio.sweep(db, now=now or _now(), limit=limit, heartbeat=SOUND_HEARTBEAT)


# ---------- the once-a-minute step ----------


def run_once(*, now: Optional[datetime] = None) -> dict:
    """Studio and render repair, plus event retention once a day. Never raises."""
    from ..db import SessionLocal
    from . import story_video

    global _last_prune
    result: dict = {}
    db = SessionLocal()
    try:
        for name, step in (("studio", sweep_studio), ("renders", sweep_renders), ("hook_lab", sweep_hook_lab),
                           ("sound", sweep_sound), ("story_videos", story_video.sweep)):
            try:
                result[name] = step(db, now=now)
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("%s sweep failed", name)
        try:
            from . import cast_bin

            result["deleted_cast_gone"] = cast_bin.purge(db, now)
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("emptying the recently deleted cast failed")
        if time.monotonic() - _last_prune > 24 * 3600 or not _last_prune:
            try:
                result["pruned_events"] = events.prune(db)
                _last_prune = time.monotonic()
                from . import storage

                result["pruned_reference_copies"] = storage.prune_reference_cache()
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("event retention failed")
            try:  # apart: neither one's trouble holds the other up
                from ..api.studio import purge_bin

                result["emptied_from_bin"] = purge_bin(db)
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("emptying Studio's bin failed")
    finally:
        db.close()
    return result
