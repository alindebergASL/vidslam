"""Story videos: a finished Sound Studio story as a video to publish.

Pictures the person already has, one per chapter (or one for the whole
story), held still under the story's finished render and dissolving at the
chapters (services/story_compose.py). Nothing is paid for: no picture, voice
or sound is made here.

The video is an ordinary project (mode "story_video", one per story) with
ordinary renders, so sharing, downloading, publishing and Results work as
for any other video. It outlives its story, and each version keeps what it
was made from in composition_json.

Blocked while the story's render is missing or out of date, while the story
is busy, and on a clean deployment while any of its clips wasn't checked
there (audio_mix.clean_ok): asked again when the job runs, because the story
may change while it waits.
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models
from . import audio_mix, disk, events, render_files, sound_studio, storage, story_compose

log = logging.getLogger("avs.story_video")

MODE = "story_video"
ASPECT = "16:9"
IDLE = ("draft", "planned", "completed", "failed", "cancelled")
_DONE = ("completed", "failed", "cancelled", "expired")

# Where people fall asleep: their videos go dark after a while, unless the
# person says otherwise.
DARK_STYLES = ("sleep", "whisper", "meditation", "asmr")
DARK_AFTER_MINUTES = 10

RENDER_FIRST = "Render the story first, then make its video."
OUT_OF_DATE = "The story changed since it was rendered. Render it again, then make its video."
BUSY = "This story is busy; wait or cancel first."
FILE_GONE = "The story's rendered file is gone. Render it again, then make its video."
ALREADY = "This video is already being made."
NO_PICTURE = "Choose at least one picture."
PICTURE_GONE = "A picture you chose isn't there any more. Choose another one."
STORY_GONE = "The story was deleted before its video was made."

# Pictures fitted for a request that never ran are deleted after this long.
LEFT_BEHIND_SECONDS = 3600.0

# Room for one: the video (measured: 0.1-0.15 MB a second with grainy dark
# pictures), its pieces and its sound, twice over while it is put together.
BYTES_PER_SECOND = 400_000
BYTES_FIXED = 200_000_000


class Refused(ValueError):
    """Can't be made now; the message is for the person."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


# ---------- who it is for ----------


_GROUP = re.compile(r"[\[(*]([^\[\]()*\n]{1,80})[\])*]")


def audience(story: models.SoundStory, doc) -> dict:  # noqa: ANN001 — a StoryDoc
    """{adult, child}: whether the story is written for adults (a romance
    style, or an adult voice direction in it) and whether a child is in it.
    Only for what the publish form says and asks; nothing is refused by it."""
    from . import story_script

    adult = sound_studio.style_of(story) in sound_studio.ADULT_STYLES or any(
        story_script._exact_adult_group(m.group(1)) for m in _GROUP.finditer(story.script_text or ""))
    child = sound_studio.has_child(doc, title=story.title or "", premise=story.premise or "")
    return {"adult": bool(adult), "child": bool(child)}


# ---------- pictures ----------


def _picture_file(db: Session, kind: str, ref_id: int) -> Optional[Path]:
    if kind == "studio":
        job = db.get(models.AssetGenerationJob, ref_id)
        ok = job is not None and job.output_kind == "image" and job.status in ("completed", "saved")
        path = job.result_path if ok else ""
    else:
        asset = db.get(models.Asset, ref_id)
        ok = asset is not None and (asset.mime_type or "").startswith("image/")
        path = asset.file_path if ok else ""
    return Path(path) if path and Path(path).is_file() else None


def _picture_url(db: Session, kind: str, ref_id: int) -> str:
    """Where the page shows it, "" once it is gone."""
    if _picture_file(db, kind, ref_id) is None:
        return ""
    if kind == "studio":
        return f"/api/studio/jobs/{ref_id}/preview"
    return f"/api/public-assets/{db.get(models.Asset, ref_id).public_token}"


def _prepare_pictures(db: Session, wanted: list[dict], folder: Path) -> list[dict]:
    """The chosen pictures fitted to the video in `folder`; `wanted` with
    each one's file name. Copies: deleting one from the library later, or
    while the job waits, changes nothing."""
    folder.mkdir(parents=True, exist_ok=True)
    names: dict[tuple[str, int], str] = {}
    out = []
    for w in wanted:
        ref = (w["kind"], int(w["id"]))
        if ref not in names:
            src = _picture_file(db, *ref)
            if src is None:
                raise Refused(PICTURE_GONE)
            raw = src.read_bytes()
            name = hashlib.sha256(raw).hexdigest()[:16] + ".png"
            if not (folder / name).exists():
                (folder / name).write_bytes(story_compose.fit_picture(raw))
            names[ref] = name
        out.append({**w, "file": names[ref]})
    return out


def _by_chapter(chapters: list[dict], pictures: list[dict]) -> list[tuple[float, str]]:
    """(start, picture) of every chapter: one without its own keeps the
    picture before it, and the first ones the first picture chosen."""
    own = {p["chapter"]: p["file"] for p in pictures}
    showing = next(own[c["index"]] for c in chapters if c["index"] in own)
    out = []
    for c in chapters:
        showing = own.get(c["index"], showing)
        out.append((float(c["start"]), showing))
    return out


# ---------- the story's render ----------


def _finished_render(db: Session, story: models.SoundStory) -> Optional[models.SoundRender]:
    R = models.SoundRender
    return (db.query(R).filter(R.story_id == story.id, R.status == "completed")
            .order_by(R.created_at.desc(), R.id.desc()).first())


def _source(db: Session, story: models.SoundStory) -> tuple[models.SoundRender, Path, dict]:
    """(the story's render, its M4A, facts recorded with the video), or
    Refused: only a finished render of the story as it is now."""
    if story.status in sound_studio.BUSY:
        raise Refused(BUSY)
    r = _finished_render(db, story)
    if r is None:
        raise Refused(RENDER_FIRST)
    doc, clips, rows, bad = audio_mix.plan_render(db, story)
    style = sound_studio.style_of(story)
    key = audio_mix.mix_key(audio_mix.render_timeline(doc, clips, rows, style), style,
                            audio_mix.render_title(story)) if clips else None
    if bad or key is None or key != (r.files_json or {}).get("mix_key"):
        raise Refused(OUT_OF_DATE)
    if not audio_mix.clean_ok(story, clips):
        raise Refused(audio_mix.CLEAN_FIRST)
    found = audio_mix.file_for(story.id, r, "m4a")
    if found is None or not r.chapters_json:
        raise Refused(FILE_GONE)
    flagged = sum(1 for c in clips if c.key in rows and rows[c.key].status == "flagged")
    facts = {"mix_key": key, "style": style, "story_kind": story.kind or "story", "flagged": flagged,
             "audience": audience(story, doc)}
    return r, found[0], facts


# ---------- what the page shows ----------


def project_of(db: Session, story_id: int) -> Optional[models.VideoProject]:
    return db.query(models.VideoProject).filter(models.VideoProject.story_id == story_id).one_or_none()


def _newest(db: Session, project_id: int, *status: str) -> Optional[models.Render]:
    R = models.Render
    q = db.query(R).filter(R.project_id == project_id)
    return (q.filter(R.status.in_(status)) if status else q).order_by(R.id.desc()).first()


def state(db: Session, story: models.SoundStory) -> dict:
    """Everything the story page needs: whether a video can be made now, the
    chapters with the picture each had last time, and the newest video."""
    blocked, facts = "", {}
    try:
        source, _, facts = _source(db, story)
    except Refused as e:
        blocked, source = str(e), _finished_render(db, story)
    project = project_of(db, story.id)
    cfg = (project.story_config_json or {}) if project is not None else {}
    had = {p.get("chapter"): p for p in cfg.get("pictures") or [] if isinstance(p, dict)}
    chapters = []
    for c in (source.chapters_json or []) if source is not None else []:
        p, picture = had.get(c["index"]), None
        if p is not None:
            url = _picture_url(db, str(p["kind"]), int(p["id"]))
            picture = {"kind": p["kind"], "id": int(p["id"]), "url": url} if url else None
        chapters.append({"index": c["index"], "title": c["title"], "start": c["start"], "end": c["end"],
                         "picture": picture})
    busy = project is not None and project.status not in IDLE
    last = _newest(db, project.id) if project is not None else None
    done = _newest(db, project.id, "completed") if project is not None else None
    dark = cfg["dark_after_minutes"] if "dark_after_minutes" in cfg else (
        DARK_AFTER_MINUTES if sound_studio.style_of(story) in DARK_STYLES else None)
    return {
        "project_id": project.id if project is not None else None,
        "blocked": blocked, "busy": busy, "chapters": chapters,
        "duration": source.duration_seconds if source is not None else None,
        "dark_after_minutes": dark, "flagged": int(facts.get("flagged") or 0),
        "error": (last.error or "It stopped unexpectedly; make it again.")
        if not busy and last is not None and last.status == "failed" else "",
        "video": {"render_id": done.id, "created_at": done.created_at,
                  "outdated": bool(blocked) or (done.composition_json or {}).get("mix_key") != facts.get("mix_key")}
        if done is not None else None,
    }


# ---------- asking for one ----------


def _require_room(folder: Path, seconds: float) -> None:
    need, free = int(BYTES_FIXED + seconds * BYTES_PER_SECOND), disk.free_bytes(folder)
    if free < need:
        raise Refused(disk.message(need, free, "Delete old videos you don't need, then try again."))


def _project_for(db: Session, story: models.SoundStory) -> models.VideoProject:
    project = project_of(db, story.id)
    if project is not None:
        return project
    project = models.VideoProject(title=story.title or "Story", mode=MODE, aspect_ratio=ASPECT, story_id=story.id,
                                  include_disclosure=False, voiceover_source="silent", status="draft")
    db.add(project)
    try:
        db.commit()
    except IntegrityError:  # another tab made it first
        db.rollback()
        project = project_of(db, story.id)
        if project is None:
            raise
    return project


def start(db: Session, story: models.SoundStory, pictures: list[dict],
          dark_after_minutes: Optional[int] = None) -> dict:
    """Queue the video of `story` with `pictures` ([{chapter, kind, id}]).
    Raises Refused; nothing is left behind then."""
    from ..workers.jobs import render_story_video_job
    from ..workers.queue import enqueue

    source, _, facts = _source(db, story)
    if not pictures:
        raise Refused(NO_PICTURE, 422)
    known = [c["index"] for c in source.chapters_json]
    if len({p["chapter"] for p in pictures}) != len(pictures) or any(p["chapter"] not in known for p in pictures):
        raise Refused("The chapters changed. Reload the page and choose the pictures again.")
    _require_room(storage.settings.data_path / "renders", float(source.duration_seconds or 0))
    project = _project_for(db, story)
    if project.status not in IDLE:
        raise Refused(ALREADY)
    pid, previous = project.id, project.status
    token = secrets.token_hex(12)
    folder = storage.render_subdir(pid) / f"{render_files.SCRATCH_PREFIX}pictures_{token}"
    P = models.VideoProject
    try:
        ready = _prepare_pictures(db, pictures, folder)
        cfg = {"pictures": ready, "dark_after_minutes": dark_after_minutes, "folder": folder.name,
               "sound_render_id": source.id, "mix_key": facts["mix_key"]}
        claimed = (db.query(P).filter(P.id == pid, P.status.in_(IDLE))
                   .update({"status": "generating", "claim_token": token, "queue_job_id": "",
                            "title": (story.title or "Story")[:200], "story_config_json": cfg,
                            "target_duration_seconds": round(float(source.duration_seconds or 0))},
                           synchronize_session=False))
        db.commit()
        if claimed != 1:
            raise Refused(ALREADY)
    except story_compose.PictureProblem as e:
        shutil.rmtree(folder, ignore_errors=True)
        raise Refused(str(e), 422) from e
    except Exception:
        db.rollback()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    try:
        job_id = enqueue(render_story_video_job, pid, claim_token=token)
    except Exception:
        db.query(P).filter(P.id == pid, P.status == "generating", P.claim_token == token).update(
            {"status": previous, "claim_token": ""}, synchronize_session=False)
        db.commit()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    # So Cancel and the sweeper can tell it is still waiting its turn.
    db.query(P).filter(P.id == pid, P.status == "generating").update(
        {"queue_job_id": str(job_id or "")[:80]}, synchronize_session=False)
    db.commit()
    return {"project_id": pid, "job_id": job_id, "status": "enqueued"}


# ---------- making it ----------


def _drop_old_pictures(folder: Path, keep: str) -> None:
    """Fitted pictures of requests cancelled before their job ran. Only old
    ones: another request may be putting its own together right now."""
    for p in folder.glob(f"{render_files.SCRATCH_PREFIX}pictures_*"):
        try:
            if p.name != keep and time.time() - p.stat().st_mtime > LEFT_BEHIND_SECONDS:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            continue


def render(db: Session, project_id: int) -> Optional[models.Render]:
    """The claimed job: compose the video, publish it as the project's
    newest version, or say why not. A failure is recorded, not raised
    again, unless it is a fault."""
    from . import alerts
    from .pipeline import RenderCancelled, _check_cancel
    from .renderer import RenderStopped

    project = db.get(models.VideoProject, project_id)
    if project is None or project.mode != MODE:
        raise ValueError(f"story video {project_id} not found")
    cfg = dict(project.story_config_json or {})
    r = models.Render(project_id=project.id, status="rendering", estimated_cost=0.0)
    db.add(r)
    db.flush()
    events.render_event(db, r, project, "started")
    db.commit()
    rid, pid = r.id, project.id
    home = storage.render_subdir(pid)
    given = home / Path(str(cfg.get("folder") or "none")).name
    _drop_old_pictures(home, given.name)

    def stopped() -> bool:
        from ..db import SessionLocal

        probe = SessionLocal()
        try:
            row = probe.get(models.Render, rid)
            return row is None or row.status == "cancelled"
        finally:
            probe.close()

    def failed(message: str) -> None:
        db.rollback()
        done = (db.query(models.Render).filter(models.Render.id == rid, models.Render.status == "rendering")
                .update({"status": "failed", "error": message[:800]}, synchronize_session=False))
        if done == 1:
            db.query(models.VideoProject).filter(
                models.VideoProject.id == pid, models.VideoProject.status == "generating").update(
                {"status": "failed"}, synchronize_session=False)
            db.expire_all()
            events.render_event(db, db.get(models.Render, rid), db.get(models.VideoProject, pid), "failed",
                                error=message)
        db.commit()

    try:
        _check_cancel(db, r)
        story = db.get(models.SoundStory, project.story_id) if project.story_id else None
        if story is None:
            raise Refused(STORY_GONE)
        source, audio, facts = _source(db, story)
        if source.id != cfg.get("sound_render_id"):
            raise Refused("The story was rendered again while this waited. Make its video again.")
        pictures = {p["file"]: given / p["file"] for p in cfg.get("pictures") or []}
        if not pictures or not all(p.is_file() for p in pictures.values()):
            raise Refused(PICTURE_GONE)
        total = story_compose.audio_seconds(audio)
        if total <= 0:
            raise Refused(FILE_GONE)
        _require_room(home, total)
        chapters = [{k: c[k] for k in ("index", "title", "start", "end")} for c in source.chapters_json]
        dark = cfg.get("dark_after_minutes")
        states = story_compose.plan_states(total, _by_chapter(chapters, cfg["pictures"]),
                                           dark_after=float(dark) * 60 if dark else None)
        scratch = render_files.scratch_dir(home, rid)
        db.commit()  # no transaction is held open over the work
        final, said = story_compose.compose(audio=audio, total=total, states=states, pictures=pictures,
                                            scratch=scratch, should_stop=stopped)
        thumb = story_compose.thumbnail(pictures[states[0].image], scratch / "thumb.jpg")
        _check_cancel(db, r)
        r.composition_json = {
            **facts, "kind": MODE, "story_title": story.title or "", "sound_render_id": source.id,
            "script_version": source.script_version, "chapters": chapters, "duration": round(total, 3),
            "dark_after_minutes": dark,
            "pictures": [{k: p[k] for k in ("chapter", "kind", "id")} for p in cfg["pictures"]]}
        render_files.finalize(db, r, final, thumb)
        r.render_log = "\n".join(said)
        db.commit()
        done = (db.query(models.Render).filter(models.Render.id == rid, models.Render.status == "rendering")
                .update({"status": "completed"}, synchronize_session=False))
        if done != 1:  # cancelled in the last moment
            db.rollback()
            raise RenderCancelled()
        db.query(models.VideoProject).filter(
            models.VideoProject.id == pid, models.VideoProject.status == "generating").update(
            {"status": "completed"}, synchronize_session=False)
        db.expire_all()
        r, project = db.get(models.Render, rid), db.get(models.VideoProject, pid)
        events.render_event(db, r, project, "completed")
        db.commit()
        render_files.prune(db, pid)
    except (RenderCancelled, RenderStopped):
        # Cancel wrote the statuses; the project may be claimed again by now.
        db.rollback()
        for name in (f"render_{rid}.mp4", f"render_{rid}.jpg"):
            (home / name).unlink(missing_ok=True)
        log.info("story video %s was cancelled", rid)
    except Refused as e:
        failed(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("story video failed")
        failed(str(e))
        alerts.render_failed("story video", pid, project_title(db, pid), str(e))
        raise
    finally:
        render_files.drop_scratch(home, rid)
        shutil.rmtree(given, ignore_errors=True)
    return db.get(models.Render, rid)


def project_title(db: Session, project_id: int) -> str:
    p = db.get(models.VideoProject, project_id)
    return p.title if p is not None else ""


# ---------- the publish form's text ----------


# YouTube makes chapters of a list that starts at 0:00, has at least three
# and none shorter than ten seconds.
MIN_CHAPTERS, MIN_CHAPTER_SECONDS = 3, 10
CHAPTERS_MAX_BYTES = 4000


def _stamp(seconds: int, hours: bool) -> str:
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if hours else f"{h * 60 + m}:{s:02d}"


def youtube_chapters(chapters: list[dict], total: float) -> list[str]:
    """The lines YouTube reads as chapters, or none when it wouldn't. A
    chapter too short for it goes with the one before."""
    marks: list[tuple[int, str]] = []
    for i, c in enumerate(chapters):
        at = 0 if i == 0 else int(float(c["start"]))
        if marks and at - marks[-1][0] < MIN_CHAPTER_SECONDS:
            continue
        marks.append((at, " ".join(str(c.get("title") or f"Chapter {i + 1}").split())))
    if len(marks) > 1 and total - marks[-1][0] < MIN_CHAPTER_SECONDS:
        marks.pop()
    if len(marks) < MIN_CHAPTERS:
        return []
    for width in (100, 40):
        lines = [f"{_stamp(at, total >= 3600)} {title[:width].rstrip()}" for at, title in marks]
        if len("\n".join(lines).encode("utf-8")) <= CHAPTERS_MAX_BYTES:
            return lines
    return []
