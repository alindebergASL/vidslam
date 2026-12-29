"""Sound Studio stories: the checks on save, the writer job, Enhance, the
claims and Cancel / Resume (api/sound.py).

A story is written chapter by chapter in a job on RQ that holds a claim
(status 'scripting', a random claim_token the job consumes before it
starts, as ambient's loop job does). Every finished chapter is committed at
once, so a Cancel (checked between chapters) or a killed worker keeps the
chapters already paid for, and Resume continues at the next missing
chapter (progress_json["writer"]). Enhance on a selection up to
prompting.AUDIO_SCRIPT_MAX characters runs in the request; a chapter or the
whole story is a job under the same claim, and its result is kept as a
proposal (progress_json["enhance"]) the editor shows as before/after.

Every script that is saved, every written chapter and every Enhance output
is checked (check_script_text / check_part): the spoken words with the
markup removed (safety.validate_script and check_script), what no voice
reads but is kept or sent to models (notes, headings, dropped markup,
overridden cast lines: check_unvoiced, as prose with the cast), then the whole
story check of PR1 (story_script.check_story: the minors check of every
window with the cast header in front and, on a clean deployment, the
explicit-content check). A premise alone is checked by check_premise. Spend
is recorded with ref "sound_story:<id>" and no project.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import uuid
from collections import OrderedDict
from datetime import datetime
from typing import Callable, Optional

from sqlalchemy import case, update
from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import events, story_script
from .sound_estimate import MINUTES_PER_CHAPTER_CALL
from .story_script import StoryDoc

log = logging.getLogger("avs.sound_studio")

# A story a job is working on: no edit, no second job.
BUSY = ("scripting", "generating", "rendering")
# The statuses a claim holds: the writer and Enhance ('scripting'), the
# clips (services/sound_clips.py: 'generating'), the render
# (services/audio_mix.py: 'rendering').
CLAIMED = ("scripting", "generating", "rendering")
STYLES = tuple(story_script.WPM_BY_STYLE)
# Styles left out on a clean deployment (romance-type presets).
ADULT_STYLES = ("romance",)
SFX_DENSITIES = ("none", "low", "medium", "high")
ENHANCE_ACTIONS = ("tighten", "lengthen", "asmr", "sfx", "sleep", "reduce_sfx", "slower", "adult")
ADULT_ACTION = "adult"  # adult mode only (adult_rewrite_blocked)
WRITER_KEY = "writer"
ENHANCE_KEY = "enhance"
TASK_KEY = "task"
# Sound Studio PR3 (services/sound_clips.py): the clips job, and the
# synchronous regenerate / preview under the same per-story lock.
CLIPS_KEY = "clips"
REGEN_KEY = "regenerate"
PREVIEW_KEY = "preview"
# Sound Studio PR4a (services/audio_mix.py): the render job. Not resumable:
# a Cancel, a failure or the sweeper gives the story back as it was, and
# rendering again is free.
RENDER_KEY = "render"
# Tasks Cancel or a stopped worker leave 'cancelled' / 'failed' with a Resume.
RESUMABLE_TASKS = (WRITER_KEY, CLIPS_KEY)
# progress_json: the task and previous status a regenerate or preview lock
# found (sweep puts them back if the request dies holding it).
HELD_FROM_KEY = "held_from"

# A job that took its claim over keeps it as RUNNING + token (its
# generation). Cancel keeps it (the call in flight is paid for, so its
# result is still saved) but stops the job before its next call; a newer
# claim replaces it, and every write the job makes is filtered on it, so a
# job whose story was claimed again changes nothing.
RUNNING = "run:"

STOPPED = "Stopped unexpectedly; Resume continues where it left off"
CANCELLED = "Cancelled; Resume continues where it left off"


class EmptyRewrite(ValueError):
    """Enhance came back with nothing (or only the chapter heading)."""


class _Superseded(Exception):
    """The job's claim was cancelled or replaced: it stops, writing nothing."""


class WriterRefused(ValueError):
    """The writer (or Enhance) model would not write it: `reason` "minor"
    or "declined" (prompting.refusal), or the reply couldn't be read."""

    def __init__(self, message: str, reason: str = "declined") -> None:
        super().__init__(message)
        self.reason = reason


def ref(story_id: int) -> str:
    return f"sound_story:{story_id}"


def story_url(story_id: int) -> str:
    return f"/sound/stories/{story_id}"


def style_of(story: models.SoundStory) -> str:
    return str((story.settings_json or {}).get("style") or "")


def parse_story(story: models.SoundStory, text: Optional[str] = None) -> StoryDoc:
    return story_script.parse(story.script_text if text is None else text, style=style_of(story))


def chapter_count(minutes: int) -> int:
    return max(1, math.ceil(max(1, int(minutes or 1)) / MINUTES_PER_CHAPTER_CALL))


def max_minutes() -> int:
    return int(get_settings().sound_story_max_minutes)


# ---------- checks ----------


def check_premise(title: str, premise: str) -> None:
    """A premise (and title) before anything is written: the script word
    check (minors and sexual content: every mode), the minors check of the
    story path (minor_check.check_long, kind "story", fails closed) and, on a
    clean deployment, the explicit-content check. Raises UnsafeScriptError
    (UnsafePromptError / ExplicitContentError): a 422."""
    from . import explicit_check, minor_check
    from .safety import check_script

    text = "\n".join(x.strip() for x in (title or "", premise or "") if x and x.strip())
    if not text:
        return
    check_script(text)
    minor_check.check_long(text, kind="story")
    explicit_check.check(text)


def _spoken(doc: StoryDoc) -> str:
    """The words read aloud, every tag and cue removed."""
    return "\n".join(i.spoken_text for i in doc.speech() if i.spoken_text.strip())


_CAST_DECL_RE = re.compile(r"^@cast\s+([^\[:]+?)\s*((?:\[[^\]]*\]\s*)*):\s*(.*)$", re.I)


def _raw_lines(text: str) -> list[str]:
    """The script's lines as story_script.parse numbers them (from 1)."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _cast_decls(text: str) -> list[tuple[int, str, Optional[str], str]]:
    """Every well-formed @cast line as the parser reads it (after the sound
    cues it skips, story_script.line_text): (line number, NAME, its
    placement, its description, spaces folded)."""
    out = []
    for n, ln in enumerate(_raw_lines(text), start=1):
        s = story_script.line_text(ln)
        if not s.lower().startswith("@cast"):
            continue
        m = _CAST_DECL_RE.match(s)
        if m:
            name = " ".join(m.group(1).split()).upper()
            member = story_script.parse(s, max_minutes=0).cast.get(name)
            if member is not None:
                out.append((n, name, member.pan, member.description))
    return out


def check_cast_once(text: str) -> None:
    """Refuse a script that declares a cast name more than once (counting
    @cast lines behind skipped cues): the last declaration wins in the
    parser, so a later one could change who a character is after the
    lines about them. Raises UnsafeScriptError."""
    from .safety import UnsafeScriptError

    seen: set[str] = set()
    for _, name, _pan, _desc in _cast_decls(text):
        if name in seen:
            raise UnsafeScriptError("A character is declared more than once; declare each character once.")
        seen.add(name)


def unvoiced_text(text: str, doc: StoryDoc) -> str:
    """The text of `text` (parsed as `doc`) that no voice reads and
    check_story never judges, one piece per line: notes (// lines), chapter
    headings (an empty chapter's too), a @cast declaration a later one
    overrides, and the raw line of every line that isn't only voiced words:
    a line the parser warned about (it may have dropped part of it), a line
    with a sound cue, a pause or a bed (the parser keeps only what it
    understands of those, sometimes without a warning: "@bed stop <text>"),
    and a line it kept nothing of. It is still saved, shown and sent to
    models as context, so it is checked too (check_unvoiced)."""
    lines = _raw_lines(text)
    picked: dict[int, str] = {}
    kinds: dict[int, set[str]] = {}
    for i in doc.items:
        kinds.setdefault(i.line, set()).add(i.kind)
        if i.kind == "comment" and i.text.strip():
            picked[i.line] = i.text
    headings = {ch.line for ch in doc.chapters if ch.line}
    for ch in doc.chapters:
        if ch.line and ch.title.strip():
            picked[ch.line] = ch.title
    warned = {w.line for w in doc.warnings if w.line}
    decls = _cast_decls(text)
    cast_lines = {n for n, *_ in decls}
    for n, raw in enumerate(lines, start=1):
        s = raw.strip()
        if not s:
            continue
        here = kinds.get(n, set())
        if n in warned or here - {"speech", "comment"}:
            picked[n] = s
        elif not here and n not in headings and n not in cast_lines:
            picked[n] = s
    for n, name, pan, description in decls:
        final = doc.cast.get(name)
        if final is None or description != final.description or pan != final.pan:
            picked[n] = lines[n - 1].strip()
    return "\n".join(picked[k] for k in sorted(picked))


def check_prose(text: str, doc: StoryDoc) -> None:
    """Text that isn't read aloud but is kept or sent to models (notes,
    headings, the outline's chapter plan), checked as prose with the cast
    in front: the script word check, the minors check of the story path
    (minor_check.check_long, kind "story") and, on a clean deployment, the
    explicit-content check. Raises UnsafeScriptError."""
    from . import explicit_check, minor_check
    from .safety import check_script

    if not (text or "").strip():
        return
    check_script(text)
    minor_check.check_long(text, kind="story", context=story_script.cast_header(doc))
    explicit_check.check(story_script.normalize(text, dashes=False))


def check_unvoiced(text: str, doc: StoryDoc) -> None:
    check_prose(unvoiced_text(text, doc), doc)


def context_tail(text: str, *, style: str = "", size: int = 1500) -> str:
    """The end of a script as the writer is shown it (the end of the
    previous chapter): only what the parser took from it, written back as
    markup (story_script.serialize_item): its voiced lines and cues, never
    a note, a heading or a raw line (the parser may have dropped part of
    one)."""
    doc = story_script.parse(text, style=style, max_minutes=0)
    out = "\n".join(story_script.serialize_item(i, doc.cast) for i in doc.items
                    if i.kind in ("speech", "sfx", "pause", "bed"))
    return out[-size:]


def music_prompts(settings: Optional[dict]) -> tuple[str, ...]:
    m = str((settings or {}).get("music_prompt") or "").strip()
    return (m,) if m else ()


def check_doc(doc: StoryDoc, *, title: str = "", premise: str = "", settings: Optional[dict] = None,
              text: Optional[str] = None) -> str:
    """The checks a script gets wherever it comes from (a save, a written
    chapter, an Enhance rewrite): the spoken words without markup
    (safety.validate_script and check_script), with `text` (the script
    `doc` was parsed from) what no voice reads (check_unvoiced), then
    story_script.check_story (minors in every mode, explicit content on a
    clean deployment). Returns the story context. Raises UnsafeScriptError."""
    from .safety import check_script, validate_script

    spoken = _spoken(doc)
    if spoken.strip():
        validate_script(spoken)
        check_script(spoken)
    if text is not None:
        check_unvoiced(text, doc)
    return str(story_script.check_story(doc, title=title, premise=premise,
                                        music_prompts=music_prompts(settings)))


def check_script_text(text: str, *, style: str = "", title: str = "", premise: str = "",
                      settings: Optional[dict] = None) -> Optional[StoryDoc]:
    """check_doc on a whole script (None when it is empty: only the
    premise is checked then). With a script, the title and premise still
    get the explicit-content check of a clean deployment (check_story's
    covers the script, not them)."""
    from . import explicit_check

    if not (text or "").strip():
        check_premise(title, premise)
        return None
    check_cast_once(text)
    about = "\n".join(x.strip() for x in (title or "", premise or "") if x and x.strip())
    if about:
        explicit_check.check(about)
    doc = story_script.parse(text, style=style)
    check_doc(doc, title=title, premise=premise, settings=settings, text=text)
    return doc


def header_of(text: str) -> str:
    """The script's @cast lines, as the parser spots them (the cast every
    part is read with)."""
    return "\n".join(ln for ln in (text or "").splitlines() if story_script.is_cast_line(ln))


def check_part(header: str, part: str, *, style: str = "", title: str = "", premise: str = "") -> None:
    """One chapter (or one Enhance rewrite) checked with the cast in front
    (check_doc on the header plus the part)."""
    text = f"{header}\n\n{part}" if header else part
    doc = story_script.parse(text, style=style, max_minutes=0)
    check_doc(doc, title=title, premise=premise, text=text)


# ---------- claims ----------


def claim(db: Session, story: models.SoundStory, task: str, status: str = "scripting", *,
          progress_extra: Optional[dict] = None, fields: Optional[dict] = None) -> tuple[str, str]:
    """Claim the story for a job (conditional UPDATE: two requests can't
    both get through): `status` ('scripting', or 'generating' for the
    clips) and a fresh claim_token. `progress_extra` (keys of
    progress_json) and `fields` (columns) are written by the same
    conditional UPDATE, so nothing is saved over a story another request
    claimed meanwhile. Returns (token, previous status). Raises LookupError
    when it is busy."""
    previous = story.status
    token = uuid.uuid4().hex
    progress = dict(story.progress_json or {})
    progress.update(progress_extra or {})
    progress[TASK_KEY] = task
    progress["previous"] = previous
    done = (db.query(models.SoundStory)
            .filter(models.SoundStory.id == story.id, models.SoundStory.status.notin_(BUSY))
            .update({**(fields or {}), "status": status, "claim_token": token, "queue_job_id": "", "error": "",
                     "progress_json": progress, "heartbeat_at": datetime.utcnow()},
                    synchronize_session=False))
    db.commit()
    if done != 1:
        raise LookupError("this story is busy; wait or cancel first")
    return token, previous


def enqueue_claimed(db: Session, story: models.SoundStory, job: Callable, *args, task: str,
                    status: str = "scripting", progress_extra: Optional[dict] = None,
                    fields: Optional[dict] = None) -> str:
    """Claim, then queue `job(story.id, *args, claim_token=token)`; the
    queue entry is recorded while the story is still claimed. If nothing
    was queued (Redis gone), the claim is given back."""
    from ..workers.queue import enqueue

    token, previous = claim(db, story, task, status, progress_extra=progress_extra, fields=fields)
    try:
        job_id = enqueue(job, story.id, *args, claim_token=token)
    except Exception:
        db.query(models.SoundStory).filter(
            models.SoundStory.id == story.id, models.SoundStory.status == status,
            models.SoundStory.claim_token == token,
        ).update({"status": previous, "claim_token": ""}, synchronize_session=False)
        db.commit()
        raise
    # Recorded while the claim (or the job's generation) is still this one,
    # even when a Cancel came first: sound_clips.in_flight asks the queue
    # about it (a job run inline, or finished, is "gone").
    db.query(models.SoundStory).filter(
        models.SoundStory.id == story.id,
        models.SoundStory.claim_token.in_((token, running_token(token))),
    ).update({"queue_job_id": str(job_id or "")[:80]}, synchronize_session=False)
    db.commit()
    return str(job_id or "")


def consume_claim(db: Session, story_id: int, token: str, status: str = "scripting") -> bool:
    """The job takes the claim over (conditional UPDATE, committed by the
    caller): a cancel while it waited, or a newer claim, makes it a no-op.
    The token becomes running_token(token), the job's generation."""
    if not token or token.startswith(RUNNING):
        return False
    done = (db.query(models.SoundStory)
            .filter(models.SoundStory.id == story_id, models.SoundStory.status == status,
                    models.SoundStory.claim_token == token)
            .update({"claim_token": running_token(token)}, synchronize_session=False))
    if done != 1:
        log.info("sound story %s claim was cancelled or replaced; skipping its job", story_id)
        return False
    return True


def running_token(token: str) -> str:
    return f"{RUNNING}{token}"


def _held(query, story_id: int, gen: str):  # noqa: ANN001, ANN202 — a SoundStory query
    """`query` narrowed to the story while no newer claim replaced this job's
    (generation `gen`): it may still save the result of its call in flight,
    even after a Cancel."""
    S = models.SoundStory
    return query.filter(S.id == story_id, S.claim_token == gen)


def _mine(query, story_id: int, gen: str):  # noqa: ANN001, ANN202 — a SoundStory query
    """`query` narrowed to the story while this job (generation `gen`)
    still runs it: claimed by it and not cancelled."""
    return _held(query, story_id, gen).filter(models.SoundStory.status.in_(CLAIMED))


def _alive(story_id: int, gen: str) -> bool:
    """Whether this job still holds the story, read in a fresh session (a
    Cancel or a newer claim commits there while the job runs)."""
    from ..db import SessionLocal

    s = SessionLocal()
    try:
        return _mine(s.query(models.SoundStory.id), story_id, gen).first() is not None
    finally:
        s.close()


def cancelled_note(chapter: int, reason: str, *, final: bool = False, resumable: bool = True) -> str:
    """A cancelled story's error when the writer call in flight at the
    Cancel failed or was refused (`chapter` 0: the outline; `final`: the
    whole-story check after the last chapter). `resumable` False (a minors
    refusal, a decline that asks for another premise): no "Resume writes it
    again", which would only be refused again."""
    reason = " ".join(str(reason or "").split()).rstrip(".") or "it failed"
    what = "the final check" if final else (f"chapter {chapter}" if chapter else "the outline")
    if final:
        note = f"Cancelled; the story didn't pass {what}: {reason}."
    else:
        note = f"Cancelled; {what} wasn't kept: {reason}."
    return f"{note} Resume writes it again." if resumable else note


def _back_to(progress: dict) -> str:
    prev = str(progress.get("previous") or "draft")
    return "draft" if prev in BUSY else prev


def render_back(progress: dict) -> str:
    """Where a render (finished, cancelled or swept) leaves its story: as it
    was, but never 'failed' or 'cancelled' (a render needs every clip made,
    so nothing is left to resume: no "Resume" wording either)."""
    prev = str(progress.get("previous") or "")
    return prev if prev in ("ready", "completed") else "ready"


def cancel(db: Session, story: models.SoundStory) -> dict:
    """Cancel the story's job. Waiting in the queue (its claim not taken
    yet): released at once. Running: marked, and the job stops before its
    next call (the call in flight is still paid for and kept)."""
    if story.status not in CLAIMED:
        return {"status": story.status, "action": "noop"}
    progress = dict(story.progress_json or {})
    task = progress.get(TASK_KEY)
    to = "cancelled" if task in RESUMABLE_TASKS else _back_to(progress)
    error = CANCELLED if to == "cancelled" else ""
    if task == ENHANCE_KEY:
        progress[ENHANCE_KEY] = {**(progress.get(ENHANCE_KEY) or {}), "status": "cancelled"}
    if task in (REGEN_KEY, PREVIEW_KEY):
        # A regenerate or preview lock (sound_clips._Lock): the story goes
        # back to what it was, with the task, previous status and error the
        # lock found (a resumable clips run stays resumable). The request
        # stops before its next paid call; its clip in flight still counts
        # (sound_clips.in_flight) until the request lets go.
        held = progress.pop(HELD_FROM_KEY, None)
        if isinstance(held, dict):
            for k in (TASK_KEY, "previous"):
                if held.get(k) is None:
                    progress.pop(k, None)
                else:
                    progress[k] = held[k]
            error = str(held.get("error") or "")
        else:
            error = story.error or ""
    if task == RENDER_KEY:
        # The render (services/audio_mix.py): it stops within a second; its
        # row says so at once, in this transaction (a render still waiting
        # in the queue has no row yet). Rendering again is free.
        from .audio_mix import CANCELLED as RENDER_CANCELLED

        db.query(models.SoundRender).filter(
            models.SoundRender.story_id == story.id, models.SoundRender.status == "rendering"
        ).update({"status": "cancelled", "error": RENDER_CANCELLED}, synchronize_session=False)
        progress[RENDER_KEY] = {**(progress.get(RENDER_KEY) or {}), "outcome": "cancelled"}
        to, error = render_back(progress), ""
    waiting = not (story.claim_token or "").startswith(RUNNING)
    S = models.SoundStory
    # A running job keeps its generation (its call in flight is still
    # saved); a claim no job has taken yet is given back.
    keep = case((S.claim_token.startswith(RUNNING), S.claim_token), else_="")
    done = (db.query(S)
            .filter(S.id == story.id, S.status == story.status)
            .update({"status": to, "claim_token": keep, "progress_json": progress,
                     "error": error}, synchronize_session=False))
    if done != 1:
        db.rollback()
        db.refresh(story)
        return {"status": story.status, "action": "noop"}
    db.refresh(story)
    story_event(db, story, "cancelled")
    db.commit()
    return {"status": story.status, "action": "released" if waiting else "signalled"}


# ---------- events ----------


def story_event(db: Session, story: models.SoundStory, status: str, *, detail: str = "",
                error: str = "") -> None:
    events.sound_story_event(db, story, status, detail=detail, error=error)


# ---------- the writer ----------


# A writer reply that ran out of room (openrouter_chat.WriterOutOfRoom) is
# asked for once more with this much more room (and reasoning off, as
# always), then goes the way of a refusal (the adult fallback model).
WRITER_RETRY_ROOM = 1.5
OUT_OF_ROOM = "The writer ran out of room; Resume tries again."
# The writer's provider answered with an HTTP error (_ask).
PROVIDER_ERROR = ("The writer ({model}) returned an error ({what}); Resume tries again, or pick another "
                  "model in Settings -> Models.")


def _whole_and_lines(*texts: str) -> list[str]:
    """Each text, and each of its lines: "Tim, 9" at the end of a line is
    only read as an age on its own."""
    return [p for t in texts for p in (t, *(t or "").splitlines()) if (p or "").strip()]


def has_child(doc: StoryDoc, *, title: str = "", premise: str = "", other: str = "") -> bool:
    """Whether a child is in the story, for choosing its writer: the cast,
    title or premise by the wide hints (minor_check.minor_hint, as the
    story checks read them; whole and a line at a time), or a spoken line that names a child or a
    minor's age (safety.mentions_minor: a "lullaby" in an adult's line is
    not a child). `other`: what else the writer is sent and no voice reads
    (unvoiced_text: headings, sound cues, notes; the chapter plan), read a
    line at a time by the wide hints ("Tim, 9")."""
    from .minor_check import minor_hint
    from .safety import mentions_minor

    if any(minor_hint(p) for p in _whole_and_lines(story_script.cast_header(doc), title, premise)):
        return True
    if any(mentions_minor(f"{i.speaker}: {i.voice_text}") for i in doc.speech()):
        return True
    return any(minor_hint(ln) for ln in other.splitlines() if ln.strip())


# A number alone ("not seen for 12 years"; also "Ellie, 7"): the one hint of
# a child the planner is asked about, in adult mode. What it cleared is kept
# for this process, so a story's chapters don't each ask again.
_ADULTS_CLEARED: "OrderedDict[tuple[str, str], bool]" = OrderedDict()
_ADULTS_LOCK = threading.Lock()
ADULTS_CLEARED_MAX = 500
# The most the planner reads in one check (minor_check.JUDGE_WINDOW): a
# longer text is never cut, it counts as a child.
ADULTS_TEXT_MAX = 6000
# A long story is read in parts, each with the title, premise and cast in
# front, and in at most this many (see only_adults).
ADULTS_PARTS_MAX = 8


# "Tim (nine)": as clear as "Tim (9)" is to the word lists.
_NAME_AGE_RE = re.compile(r"\b(?!(?:chapter|part|scene|act|episode|take|book|room)\b)[a-z][\w'’-]*\s*\(\s*(?:"
                          r"\d|1[0-7]|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
                          r"fourteen|fifteen|sixteen|seventeen)\s*\)", re.I)


def _clear_child(text: str) -> bool:
    """A child or a young age said in words ("kids", "a 12-year-old",
    "third-grader", "Tim (9)"), and not only a number that may be something
    else: the minor words, or a hint that stays with the numbers taken out."""
    from .minor_check import _AGE_N, minor_hint
    from .safety import mentions_minor_wide

    return (mentions_minor_wide(text) or bool(_NAME_AGE_RE.search(text))
            or minor_hint(re.sub(rf"\b{_AGE_N}\b", " ", text, flags=re.I)))


_MAYBE_AGE_RE = re.compile(r"\b(?:[3-9]|1[0-7]|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
                           r"fourteen|fifteen|sixteen|seventeen)\b", re.I)


def _near_ages(lines: list[str]) -> list[str]:
    """The lines with a hint of an age or a child, or any number from 3 to 17
    ("at 15 I ran away" is no hint by itself), each with its two neighbours
    on either side: what is read of a story too long to read whole."""
    from .minor_check import minor_hint

    keep = sorted({k for i, ln in enumerate(lines) if _MAYBE_AGE_RE.search(ln) or minor_hint(ln)
                   for k in range(max(0, i - 2), min(len(lines), i + 3))})
    return [lines[k] for k in keep]


def _adults_parts(head: str, lines: list[str]) -> Optional[list[str]]:
    """What the planner is asked about: `head` with the lines, in parts of at
    most ADULTS_TEXT_MAX; None when it can't all be read."""
    label = "\n\nLines:"
    room = ADULTS_TEXT_MAX - len(head) - len(label)
    if room < 0 or any(len(ln) + 1 > room for ln in lines):
        return None
    parts, size = [""], 0
    for ln in lines:
        if size + len(ln) + 1 > room:
            parts.append("")
            size = 0
        parts[-1] += f"\n{ln}"
        size += len(ln) + 1
    if len(parts) > ADULTS_PARTS_MAX:
        return None
    return [f"{head}{label}{p}" if p else head for p in parts]


def only_adults(doc: StoryDoc, *, title: str = "", premise: str = "", other: str = "") -> bool:
    """For a story has_child says yes to: whether a number is all that hints
    at a child, and the planner, reading it in context, says it is no one's
    age and everyone is an adult. It is shown every spoken line and every
    line of `other`, whatever raised the question. A story too long for that
    (ADULTS_PARTS_MAX) is judged by the lines that may name an age
    (_near_ages): the weaker reading, since a child no pattern catches isn't
    shown. Only in adult mode (the writer is the
    planner either way otherwise). False for a clear word or age, an unsure
    planner, a refusal, an error or a text too long to read whole: the story
    then counts as one with a child in it, as before."""
    from . import content_mode
    from .safety import mentions_minor

    if not content_mode.adult_mode():
        return False
    cast = story_script.cast_header(doc)
    lines = [ln for ln in other.splitlines() if ln.strip()]
    spoken = [f"{i.speaker}: {' '.join(i.voice_text.split())}" for i in doc.speech()]
    if any(_clear_child(p) for p in (*_whole_and_lines(cast, title, premise), *lines)) or any(
            mentions_minor(ln) for ln in spoken):
        return False
    head = "\n\n".join(f"{label}:\n{part}" for label, part in (
        ("Title", title.strip()), ("Premise", premise.strip()), ("Cast", cast.strip())) if part)
    # Spoken lines first: a new chapter then changes only the last parts.
    parts = _adults_parts(head, spoken + lines) or _adults_parts(head, _near_ages(spoken) + _near_ages(lines))
    return parts is not None and all(_reads_adults(p) for p in parts)


def _reads_adults(text: str) -> bool:
    """The planner's answer about one part: True only for a plain "no one is
    under 18". Kept for this process; an error or a refusal is not."""
    from . import minor_check

    try:
        chat, model = minor_check._classifier()
        key = (minor_check._identity() or model, text)
        with _ADULTS_LOCK:
            if key in _ADULTS_CLEARED:
                _ADULTS_CLEARED.move_to_end(key)
                return _ADULTS_CLEARED[key]
        adults = chat.classify_under_18(text).get("under_18") is False
    except Exception as e:  # noqa: BLE001 — no key, HTTP error, refusal, garbage
        log.warning("story ages could not be read in context (%s); counted as a child", type(e).__name__)
        return False
    with _ADULTS_LOCK:
        _ADULTS_CLEARED[key] = adults
        while len(_ADULTS_CLEARED) > ADULTS_CLEARED_MAX:
            _ADULTS_CLEARED.popitem(last=False)
    return adults


def child_writer(doc: StoryDoc, *, title: str = "", premise: str = "", other: str = "") -> str:
    """The writer model for a story with a child in it (has_child, unless
    only_adults: a number that is no one's age): the
    planner (Settings -> Models), never the adult text model or its
    fallback. "" for any other story (the active chat model, as before).
    Live, an adult text model wrote intimate-sounding cues into a child's
    bedtime scene and the story judge refused it, rightly; the judge is not
    loosened, the writer is chosen."""
    from . import model_registry

    about = {"title": title, "premise": premise, "other": other}
    if not has_child(doc, **about) or only_adults(doc, **about):
        return ""
    return model_registry.active_model("chat")


CHILD_NOT_ADULT = "This story mentions a child or what may be a young age, so it can't be made more adult."


def adult_rewrite_blocked(text: str, *, title: str = "", premise: str = "") -> str:
    """Why the "adult" rewrite isn't done, or "": only in adult mode, and
    never for a story with a child in it (child_writer, on the script
    `text`), whatever part of it is rewritten."""
    from . import content_mode

    if not content_mode.features():
        return "This server writes general-audience stories only."
    if not content_mode.adult_mode():
        return "Turn on Adult mode first (Settings -> Adult content)."
    doc = story_script.parse(text, max_minutes=0)
    if child_writer(doc, title=title, premise=premise, other=unvoiced_text(text, doc)):
        return CHILD_NOT_ADULT
    return ""


def _ask(call: Callable, *, text: str = "", alive: Optional[Callable[[], bool]] = None,
         writer: str = "") -> tuple[str, str]:
    """One writer call through the active chat model (prompting._chat_for:
    the planner, or the adult text model in adult mode), or `writer` when
    given (child_writer: a story with a child in it, never retried with the
    adult fallback): (reply, model). A
    reply that ran out of room (WriterOutOfRoom: finish "length" or no
    text, paid for and never used) is asked for once more with more room
    (WRITER_RETRY_ROOM). A refusal (prompting.refusal), or a reply still
    out of room, in adult mode is retried once with the adult fallback
    model; outside adult mode it stands. A refusal that remains raises
    WriterRefused (OUT_OF_ROOM, reason "out_of_room", for a reply that
    never came).

    `alive` (the job still holds the story: not cancelled or claimed
    again) is asked before each extra call: once it says no, no more paid
    calls are made and the reply in hand stands (out of room or refused).

    A reply cut off at "length" that already refused (REFUSED_MINOR, a
    leading DECLINED: writer_refusal on its partial text) is that refusal,
    not out of room. An HTTP error from the provider (a 400 for a setting
    the model rejects, a 5xx), an error body with no completion (often an
    HTTP 200) or a request that never reached the provider is not asked
    again of that model; in adult mode the fallback model is tried, as for
    a refusal, and otherwise the story fails with PROVIDER_ERROR (reason
    "provider_error")."""
    import httpx

    from ..providers.openrouter_chat import ProviderReplyError, WriterOutOfRoom
    from . import content_mode, model_registry, prompting

    adult = content_mode.adult_mode()
    failed: dict = {}

    def run(m: str, room: float = 1.0) -> tuple[Optional[str], str]:
        chat = prompting._chat_for(m)
        used = getattr(chat, "model", "") or m or model_registry.active_model("chat")
        if room != 1.0:
            chat.writer_room = room
        chat.adult_story = adult and not writer  # a story with a child in it has a `writer`
        failed.pop("what", None)
        try:
            return call(chat), used
        except WriterOutOfRoom as e:
            partial = getattr(e, "text", "") or ""
            if partial.strip() and writer_refusal(partial, text):
                log.info("story writer: %s was cut off in a refusal", used)
                return partial, used
            log.warning("story writer: %s gave no usable reply (%s)", used, e)
            return None, used
        except httpx.HTTPStatusError as e:
            failed["what"] = f"HTTP {e.response.status_code}"
            log.warning("story writer: %s returned HTTP %s", used, e.response.status_code)
            return None, used
        except ProviderReplyError as e:
            failed["what"] = "an error reply"
            log.warning("story writer: %s gave no completion (%s)", used, str(e)[:300])
            return None, used
        except httpx.RequestError as e:
            failed["what"] = "no reply (timeout or no connection)"
            log.warning("story writer: %s could not be reached (%s)", used, type(e).__name__)
            return None, used

    def read(out: Optional[str]) -> Optional[str]:
        if failed.get("what"):
            return "provider_error"
        if out is None:
            return "out_of_room"
        return writer_refusal(out, text) if out.strip() else "declined"

    gone = False

    def stopped() -> bool:
        # A Cancel (or a newer claim) while the call before was in flight:
        # the job stops before its next call.
        nonlocal gone
        if gone or alive is None or alive():
            return gone
        gone = True
        log.info("story writer: the story was cancelled during the call to %s; not asking again", used)
        return True

    out, used = run(writer)
    if read(out) == "out_of_room" and not stopped():
        log.info("story writer: asking %s once more with more room", used)
        out, used = run(writer, WRITER_RETRY_ROOM)
    why = read(out)
    if why in ("declined", "out_of_room", "provider_error") and adult and not writer:
        fallback = get_settings().adult_text_fallback_model or ""
        if fallback and fallback != used and not stopped():
            log.info("story writer: %s %s; retrying with %s", used,
                     {"out_of_room": "ran out of room", "provider_error": "returned an error"}.get(why, "declined"),
                     fallback)
            out, used = run(fallback, WRITER_RETRY_ROOM if why == "out_of_room" else 1.0)
            why = read(out)
    if why == "provider_error":
        raise WriterRefused(PROVIDER_ERROR.format(model=used, what=failed.get("what")), "provider_error")
    if why == "out_of_room":
        raise WriterRefused(OUT_OF_ROOM, "out_of_room")
    if why:
        raise _refused(why, used)
    return out or "", used


def _refusal_reason(e: Exception) -> str:
    """A writer refusal's reason (WriterRefused.reason); a check's refusal
    of the written text is "unsafe_minor" when it is a minors refusal (its
    message says so) and "unsafe" otherwise."""
    if isinstance(e, WriterRefused):
        return e.reason
    return "unsafe_minor" if re.search(r"\bminors?\b", str(e), re.I) else "unsafe"


def _refused(why: str, used: str) -> WriterRefused:
    from . import content_mode

    if why == "minor":
        return WriterRefused("The writer refused this story: it appears to sexualise a minor.", "minor")
    if not content_mode.features():
        msg = f"The writer ({used}) declined to write this; this server writes general-audience stories only."
    else:
        msg = f"The writer ({used}) declined to write this; change the premise and try again."
    return WriterRefused(msg, "declined")


_MINOR_SENTINEL_RE = re.compile(r"\bREFUSED_MINOR\b")
_DECLINED_RE = re.compile(r"\bDECLINED\b")
_DECLINED_LEAD_RE = re.compile(r"^\W*DECLINED\b")
# A reply this short that says DECLINED anywhere is a refusal, explained
# or wrapped ("DECLINED\n\nI won't write this.", {"error": "DECLINED"}).
SHORT_REPLY = 600


def writer_refusal(out: str, text: str = "") -> Optional[str]:
    """prompting.refusal, and the sentinel however it comes: REFUSED_MINOR
    anywhere in a reply is a minors refusal (no story says it); DECLINED
    leading a reply, or anywhere in a short one, is a refusal (a minors one
    when it names a minor or `text` mentions one)."""
    from . import prompting

    why = prompting.refusal(out, text)
    if why:
        return why
    flat = " ".join((out or "").split())
    if _MINOR_SENTINEL_RE.search(flat):
        return "minor"
    if _DECLINED_LEAD_RE.match(flat) or (len(flat) <= SHORT_REPLY and _DECLINED_RE.search(flat)):
        return prompting.refusal(f"DECLINED: {flat[:200]}", text) or "declined"
    return None


def outline_refusal(data: object, text: str = "") -> Optional[str]:
    """A refusal wrapped in the outline's JSON ({"refusal": "REFUSED_MINOR"},
    {"title": "DECLINED"}, {"chapters": [], "reason": "I can't write
    this."}), as hook_lab.wrapped_refusal reads a hook planner's: REFUSED_MINOR
    anywhere; DECLINED as a whole value or leading one, or under a refusal
    key; a refusal in words when the outline has no chapter to write."""
    from . import prompting
    from .hook_lab import _REFUSAL_KEYS, _strings

    found: Optional[str] = None
    for t, _ in _strings(data):
        flat = " ".join(str(t).split())
        if _MINOR_SENTINEL_RE.search(flat):
            return "minor"
        if _DECLINED_LEAD_RE.match(flat):
            found = prompting.refusal(f"DECLINED: {flat[:200]}", text) or "declined"
    if found:
        return found
    if isinstance(data, dict) and any(data.get(k) for k in _REFUSAL_KEYS):
        return prompting.refusal("DECLINED", text) or "declined"
    chapters = data.get("chapters") if isinstance(data, dict) else None
    if not (isinstance(chapters, list) and any(isinstance(c, dict) for c in chapters)):
        for t, _ in _strings(data):
            why = prompting.refusal(str(t), text)
            if why:
                return why
    return None


_NAME_OK = re.compile(r"^[A-Z][A-Z0-9 .'\-]{0,39}$")


# Voice texture and delivery words: kept out of the cast descriptions of a
# story with a child in it (openrouter_chat.CHILD_CAST_RULE); delivery goes
# in each line's tags.
_VOICE_WORD_RE = re.compile(
    r"\b(?:soft(?:ly)?|sleepy|drowsy|breathy|breathless|husky|low|deep|unhurried|slow(?:ly)?|whisper(?:y|ing|ed)?|"
    r"intimate|sultry|sensual|seductive|escalating|hushed|murmur(?:ing|ed)?|silky|velvety|smoky|throaty|purring|"
    r"gentle|gently|warm|tender|lilting|dreamy|languid)\b", re.I)
# The voice wording inside a phrase: "whose voice is bright and clear",
# "who speaks slowly", "speaks in a hush", "soft-spoken", "voice", "tone".
_VOICE_PHRASE_RE = re.compile(
    r"\b(?:whose|with\s+(?:an?|her|his|their))\s+(?:voice|tone|delivery)\b.*$"
    r"|\b(?:who\s+)?(?:speaks|speaking|talks|talking|sounds?)\b.*$"
    r"|\b[\w]+-spoken\b|\b(?:voice|voiced|tone|delivery)\b", re.I)


def _cast_has_child(cast: list[dict], premise: str = "") -> bool:
    from .minor_check import minor_hint

    parts = [premise] + [f"{c.get('name')}: {c.get('description') or ''}" for c in cast]
    return any(minor_hint(p) for p in parts if (p or "").strip())


def plain_cast(desc: str) -> str:
    """A cast description with what a voice sounds like taken out: the
    voice wording ("with a soft, sleepy voice", "whose voice is bright",
    "speaks slowly", "soft-spoken") and any delivery word are removed, and
    everything else in the same phrase stays ("a soft-spoken seven-year-old
    girl" -> "a seven-year-old girl"). Who the character is (age, role,
    relationship, traits) is never lost: if the result no longer says a
    child is there and the original did, the original is kept with only its
    voice wording and delivery words taken out. A description only about
    the voice becomes empty."""
    from .minor_check import minor_hint

    text = " ".join(str(desc or "").split())
    if not text:
        return text
    # "with a soft, sleepy voice" spans a comma: taken out whole first.
    rest = re.sub(r"\s*\b(?:with|has|in)\s+(?:an?|her|his|their)\s+[^;.]*?\b(?:voice|tone)\b", "", text,
                  flags=re.I).strip(" ,;")
    out = []
    for c in re.split(r"\s*[,;]\s*", rest):
        c = _VOICE_PHRASE_RE.sub(" ", c)
        c = " ".join(_VOICE_WORD_RE.sub(" ", c).split())
        c = re.sub(r"^(?:and|but|with)\b\s*", "", c, flags=re.I)
        c = re.sub(r"(?:\s+\b(?:and|but|with|who|whose|is|an?|the))+$", "", c, flags=re.I).strip(" ,;.-")
        if c and not re.fullmatch(r"(?:an?|the|and|with|who|is)", c, re.I):
            out.append(c)
    plain = ", ".join(out).rstrip(".")
    if minor_hint(text) and not minor_hint(plain):
        kept = _VOICE_WORD_RE.sub(" ", re.sub(r"\b[\w]+-spoken\b|\b(?:voice|tone)\b", " ", text, flags=re.I))
        plain = " ".join(kept.split()).strip(" ,;.-")
    return plain


def read_outline(reply: str, chapters: int, *, text: str = "", model: str = "") -> dict:
    """The writer's outline, checked and trimmed: a title, a cast of at most
    12 (NARRATOR first), exactly `chapters` chapters. A refusal wrapped in
    its JSON (outline_refusal) raises WriterRefused."""
    from ..providers.openrouter_chat import extract_json

    try:
        data = extract_json(reply)
    except Exception:  # noqa: BLE001
        raise WriterRefused("The writer's outline couldn't be read; try again.", "unreadable") from None
    why = outline_refusal(data, text)
    if why:
        raise _refused(why, model or "the writer")
    if not isinstance(data, dict):
        raise WriterRefused("The writer's outline couldn't be read; try again.", "unreadable")
    cast: list[dict] = []
    seen: set[str] = set()
    for c in data.get("cast") or []:
        if not isinstance(c, dict):
            continue
        name = " ".join(str(c.get("name") or "").upper().replace("[", " ").replace("]", " ").replace(":", " ")
                        .split())[:40]
        if not name or not _NAME_OK.match(name) or name in seen:
            continue
        seen.add(name)
        pan = str(c.get("pan") or "").lower()
        desc = " ".join(str(c.get("description") or "").replace("[", "(").replace("]", ")").split())[:300]
        cast.append({"name": name, "pan": pan if pan in story_script.PLACEMENTS else "",
                     "description": desc})
    if story_script.NARRATOR not in seen:
        cast.insert(0, {"name": story_script.NARRATOR, "pan": "center", "description": "calm adult narrator"})
    cast = cast[:12]
    if _cast_has_child(cast, text):
        for c in cast:
            c["description"] = plain_cast(c["description"])
    raw = [c for c in data.get("chapters") or [] if isinstance(c, dict)]
    out_ch = []
    for i in range(chapters):
        c = raw[i] if i < len(raw) else {}
        title = " ".join(str(c.get("title") or f"Chapter {i + 1}").replace("#", " ").split())[:120]
        out_ch.append({"title": title, "summary": " ".join(str(c.get("summary") or "").split())[:800]})
    return {"title": " ".join(str(data.get("title") or "").split())[:200], "cast": cast, "chapters": out_ch}


def cast_lines(outline: dict) -> str:
    out = []
    for c in outline.get("cast") or []:
        pan = f" [{c['pan']}]" if c.get("pan") else ""
        out.append(f"@cast {c['name']}{pan}: {c.get('description') or ''}".rstrip())
    return "\n".join(out)


# A chapter's own structure lines are the app's (headings, cast): the
# writer's are dropped.
_STRUCTURE_RE = re.compile(r"^\s*(?:#|@cast\b)", re.I)


def clean_chapter(reply: str) -> str:
    t = (reply or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return "\n".join(ln.rstrip() for ln in t.splitlines() if not _STRUCTURE_RE.match(ln)).strip()


def chapter_heading(index: int, title: str) -> str:
    return f"# Chapter {index + 1}: {title}".rstrip(": ")


def _with_cast(header: str, text: str) -> str:
    """`text` (a script with no lines yet) with its @cast lines replaced by
    `header`: the cast the writer's outline gave is the one the chapters are
    written and checked with."""
    rest = "\n".join(ln for ln in (text or "").splitlines() if not ln.strip().lower().startswith("@cast")).strip()
    return f"{header}\n\n{rest}\n" if rest else f"{header}\n"


def write_story(db: Session, story_id: int, gen: str = "") -> None:
    """The writer job's body (claim consumed by the caller; `gen` is the
    claim it holds, running_token(token)): the outline, then each missing
    chapter, committed one by one; stops before the next call when the
    story was cancelled or claimed again, and none of its writes land once
    its claim is gone. Ends 'ready', 'cancelled' or 'failed' (with what was
    written kept).

    A "Write again" (writer["replace"]) keeps the old script until the first
    new chapter is written over it. Every chapter is checked alone with the
    cast and then with the whole story it would join before it is saved."""
    from .safety import UnsafeScriptError

    story = db.get(models.SoundStory, story_id)
    if story is None:
        return
    settings = dict(story.settings_json or {})
    style = str(settings.get("style") or "")
    density = str(settings.get("sfx_density") or "medium")
    minutes = max(1, min(int(story.target_minutes or 10), max_minutes()))
    progress = dict(story.progress_json or {})
    writer = dict(progress.get(WRITER_KEY) or {})
    n = chapter_count(minutes)
    start_text = story.script_text or ""
    story_event(db, story, "started")
    db.commit()

    def save(expect: Optional[int] = None, **fields) -> None:  # noqa: ANN003
        """Commit-ready update while the claim is this job's; with `expect`
        (a script it saves) only over the script_version it read, so a script
        saved meanwhile is never overwritten."""
        nonlocal progress
        progress = {**progress, WRITER_KEY: dict(writer)}
        q = _held(db.query(models.SoundStory), story_id, gen)
        if expect is not None:
            q = q.filter(models.SoundStory.script_version == expect)
        done = q.update({"progress_json": progress, "heartbeat_at": datetime.utcnow(), **fields},
                        synchronize_session=False)
        if done != 1:
            raise _Superseded()

    def finish(status: str, error: str = "", *, held: bool = False, reason: str = "") -> None:
        # `held`: the story is finished even when it was cancelled after its
        # last chapter was asked for (that chapter is paid for and saved).
        scope = _held if held else _mine
        done = scope(db.query(models.SoundStory), story_id, gen).update(
            {"status": status, "error": error, "claim_token": ""}, synchronize_session=False)
        db.commit()
        if done == 1:
            db.refresh(story)
            story_event(db, story, status if status != "ready" else "completed", error=error)
            db.commit()
            return
        if held or status != "failed":
            return
        # Cancelled while its call was in flight, and that call failed or was
        # refused: the story stays cancelled, but says why the chapter it was
        # writing wasn't kept (else the failure leaves no trace).
        # `reason`: the refusal's (WriterRefused.reason, "unsafe" for a
        # check); after the last chapter only the whole-story check is left.
        outline_ = writer.get("outline") or {}
        done_ = int(writer.get("chapters_done") or 0)
        total_ = len(outline_.get("chapters") or []) or int(writer.get("chapters") or 0)
        final = bool(outline_) and total_ > 0 and done_ >= total_
        why = cancelled_note(done_ + 1 if outline_ else 0, error, final=final,
                             resumable=reason not in ("minor", "declined", "unsafe_minor"))
        done = (_held(db.query(models.SoundStory), story_id, gen)
                .filter(models.SoundStory.status == "cancelled")
                .update({"error": why}, synchronize_session=False))
        db.commit()
        if done == 1:
            log.warning("sound story %s: cancelled, and the call in flight failed: %s", story_id, error[:300])
            db.refresh(story)
            story_event(db, story, "cancelled", detail=why, error=why)
            db.commit()

    def still_mine() -> bool:
        return _alive(story_id, gen)

    def check_whole(text: str) -> None:
        check_script_text(text, style=style, title=story.title or "", premise=story.premise or "",
                          settings=settings)

    try:
        outline = writer.get("outline")
        if not outline:
            seen_version = story.script_version or 0
            doc = parse_story(story)
            writer_model = child_writer(doc, title=story.title or "", premise=story.premise or "",
                                        other=unvoiced_text(story.script_text or "", doc))
            reply, used = _ask(lambda chat: chat.story_outline(
                premise=story.premise or "", title=story.title or "", minutes=minutes, style=style,
                sfx_density=density, chapters=n), text=story.premise or "", alive=still_mine,
                writer=writer_model)
            outline = read_outline(reply, n, text=story.premise or "", model=used)
            header = cast_lines(outline)
            # The cast (who each character is, and their age) is checked with
            # the premise before any chapter is written.
            check_part(header, "", style=style, title=outline.get("title") or story.title or "",
                       premise=story.premise or "")
            # The plan every chapter call is sent (the title, each chapter's
            # title and summary) and the title saved: checked as prose with
            # the cast, explicit content too on a clean deployment.
            check_prose(outline_text(outline), story_script.parse(header, style=style, max_minutes=0))
            writer.update({"outline": outline, "chapters_done": 0, "chapters": n, "model": used,
                           "child": bool(writer_model)})
            fields: dict = {}
            old = story.script_text or ""
            if not writer.get("replace") and not parse_story(story, old).speech():
                # No lines yet: the outline's cast replaces any cast there.
                new_text = _with_cast(header, old)
                if new_text != old:
                    fields = {"script_text": new_text, "script_version": seen_version + 1}
            if not (story.title or "").strip() and outline.get("title"):
                fields["title"] = outline["title"]
            save(expect=seen_version if "script_text" in fields else None, **fields)
            db.commit()
            db.refresh(story)
        total = len(outline.get("chapters") or []) or n
        cap = max_minutes() * 60.0
        for i in range(int(writer.get("chapters_done") or 0), total):
            if not _alive(story_id, gen):
                log.info("sound story %s cancelled before chapter %s", story_id, i + 1)
                return
            db.refresh(story)
            replacing = bool(writer.get("replace"))
            seen_text, seen_version = story.script_text or "", story.script_version or 0
            header = cast_lines(outline) if replacing else (header_of(seen_text) or cast_lines(outline))
            previous = "" if replacing else context_tail(seen_text, style=style)
            per = chapter_minutes(0.0 if replacing else parse_story(story, seen_text).est_seconds,
                                  minutes=minutes, cap=cap, left=total - i,
                                  squeeze=float(writer.get("squeeze") or 1.0), index=i)
            # The cast the outline gave (and anything written so far) says
            # whether a child is in the story, and so does the chapter plan,
            # which every chapter call is sent: the writer is chosen for it.
            sofar = f"{header}\n\n{seen_text}"
            doc = parse_story(story, sofar)
            writer_model = child_writer(doc, title=outline.get("title") or story.title or "",
                                        premise=story.premise or "",
                                        other="\n".join((unvoiced_text(sofar, doc), cast_lines(outline),
                                                         outline_text(outline))))
            reply, used = _ask(lambda chat, i=i, previous=previous, per=per: chat.story_chapter(
                premise=story.premise or "", outline=outline, index=i, minutes=per, style=style,
                sfx_density=density, previous=previous), text=story.premise or "", alive=still_mine,
                writer=writer_model)
            body = clean_chapter(reply)
            if style.lower() == "asmr":
                # Nothing sudden in ASMR: no exclamation marks (checked below as saved),
                # and its triggers at a calm rhythm, whatever the writer sent.
                from ..providers.openrouter_chat import ASMR_TRIGGER_GAP_LINES

                body = story_script.calm_marks(body)
                body, dropped = story_script.space_triggers(body, ASMR_TRIGGER_GAP_LINES,
                                                            before="" if replacing else seen_text)
                if dropped:
                    log.info("sound story %s: chapter %d: %d ASMR trigger cue(s) dropped for the rhythm",
                             story.id, i + 1, dropped)
            if not body:
                raise WriterRefused("The writer returned an empty chapter; Resume tries again.", "unreadable")
            part = f"{chapter_heading(i, outline['chapters'][i]['title'])}\n{body}"
            check_part(header, part, style=style, title=story.title or "", premise=story.premise or "")
            base = header if replacing else seen_text.rstrip()
            text = base + "\n\n" + part + "\n"
            if story_script.parse(text, style=style, max_minutes=0).est_seconds > cap:
                # Too long for the cap: the next try asks for less (and one
                # that can't fit is refused before it is paid for).
                writer["squeeze"] = round(float(writer.get("squeeze") or 1.0) * 0.6, 3)
                save()
                db.commit()
                raise WriterRefused(f"Chapter {i + 1} came out longer than the {max_minutes()}-minute limit "
                                    "allows; Resume asks for a shorter one.", "too_long")
            # The chapter with the story it joins (facts from earlier chapters,
            # such as a character's age, count): nothing unsafe is saved.
            check_whole(text)
            writer["chapters_done"] = i + 1
            writer["model"] = used
            writer["child"] = bool(writer_model)
            writer.pop("replace", None)
            writer.pop("squeeze", None)
            save(expect=seen_version, script_text=text, script_version=seen_version + 1)
            story_event(db, story, "progress", detail=f"Chapter {i + 1} of {total} written")
            db.commit()
            db.refresh(story)
        # The whole story, as a save checks it.
        try:
            check_whole(story.script_text)
        except UnsafeScriptError:
            # Never leave refused text saved: back to the script this run began with.
            if (story.script_text or "") != start_text:
                v = story.script_version or 0
                save(expect=v, script_text=start_text, script_version=v + 1)
                db.commit()
            raise
        writer["finished"] = True
        save()
        db.commit()
        # Ready even when Cancel came while the last chapter was written.
        finish("ready", held=True)
    except _Superseded:
        db.rollback()
        log.info("sound story %s: the writer's claim was cancelled or replaced; stopping", story_id)
    except (WriterRefused, UnsafeScriptError) as e:
        db.rollback()
        finish("failed", str(e), reason=_refusal_reason(e))
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("sound story %s: writing failed", story_id)
        finish("failed", f"Writing stopped: {str(e)[:300]}. Resume continues where it left off.")


# The shortest chapter worth asking for, in seconds: with less room left
# under the cap, the chapter is refused before it is paid for.
MIN_CHAPTER_SECONDS = 30.0


def chapter_minutes(so_far: float, *, minutes: float, cap: float, left: int, squeeze: float = 1.0,
                    index: int = 0) -> float:
    """The minutes chapter `index` is asked for: its share of what is left
    of the story's length (`so_far` seconds written of `minutes`), never
    more than its share of the room left under the cap (`cap` seconds,
    less the gaps between chapters), times `squeeze` (smaller after a
    chapter came out too long). Raises WriterRefused when there's no room
    left for a chapter."""
    from .story_script import CHAPTER_GAP

    left = max(1, left)
    room = cap - so_far - CHAPTER_GAP * left
    if room / left < MIN_CHAPTER_SECONDS:
        raise WriterRefused(f"The story is already about {so_far / 60:.0f} minutes, at the "
                            f"{cap / 60:.0f}-minute limit: there's no room for chapter {index + 1}. Shorten "
                            "the script or lower the length, then Resume.", "too_long")
    share = max(MIN_CHAPTER_SECONDS, (minutes * 60.0 - so_far) / left)
    return round(max(MIN_CHAPTER_SECONDS, min(share, room / left) * squeeze) / 60.0, 2)


def outline_text(outline: dict) -> str:
    """The outline's title and chapter plan as prose (what check_prose reads)."""
    out = [str(outline.get("title") or "")]
    for c in outline.get("chapters") or []:
        out += [str(c.get("title") or ""), str(c.get("summary") or "")]
    return "\n".join(x for x in out if x.strip())


def can_resume(story: models.SoundStory) -> bool:
    """A writer run that stopped part-way (cancelled, failed or swept):
    Resume continues at the next missing chapter (or the outline, when that
    is what stopped; or only the final check, when every chapter landed).
    Judged on the writer's own progress, so an Enhance on the story since
    (its task, its cancel, the sweep or a queue rollback) keeps it."""
    progress = story.progress_json or {}
    w = progress.get(WRITER_KEY) or {}
    if story.status not in ("cancelled", "failed"):
        return False
    if progress.get(TASK_KEY) == CLIPS_KEY:
        # A clips run that stopped (services/sound_clips.can_resume): the
        # writer's own Resume only when it never finished.
        return bool(w) and not w.get("finished")
    return progress.get(TASK_KEY) in (WRITER_KEY, ENHANCE_KEY) or (bool(w) and not w.get("finished"))


def writer_progress(story: models.SoundStory) -> dict:
    w = (story.progress_json or {}).get(WRITER_KEY) or {}
    return {"chapters_done": int(w.get("chapters_done") or 0), "chapters": int(w.get("chapters") or 0),
            "has_outline": bool(w.get("outline")), "finished": bool(w.get("finished")),
            # Who wrote the newest chapter, and whether that was the general
            # writer because a child is in the story (child_writer).
            "model": str(w.get("model") or ""), "child": bool(w.get("child"))}


def reset_writer(story: models.SoundStory, *, replace: bool = False) -> None:
    """A fresh Write: forget an earlier run's outline and chapters. With
    `replace` the script it has is kept until the job writes the first new
    chapter over it."""
    progress = dict(story.progress_json or {})
    progress.pop(WRITER_KEY, None)
    if replace:
        progress[WRITER_KEY] = {"replace": True}
    story.progress_json = progress


def write_estimate(minutes: int) -> dict:
    calls = 1 + chapter_count(minutes)
    unit = float(get_settings().cost_chat_per_story_call)
    return {"calls": calls, "unit_cost": unit, "cost": round(calls * unit, 4)}


def remaining_write_estimate(story: models.SoundStory) -> dict:
    w = (story.progress_json or {}).get(WRITER_KEY) or {}
    n = int(w.get("chapters") or chapter_count(story.target_minutes or 10))
    calls = (0 if w.get("outline") else 1) + max(0, n - int(w.get("chapters_done") or 0))
    unit = float(get_settings().cost_chat_per_story_call)
    return {"calls": calls, "unit_cost": unit, "cost": round(calls * unit, 4)}


# ---------- Enhance ----------


def direction(action: str, minutes: Optional[int] = None) -> str:
    from ..providers.openrouter_chat import AUDIO_SCRIPT_ACTIONS

    text = AUDIO_SCRIPT_ACTIONS[action]
    return f"{action}: " + text.replace("{minutes}", str(int(minutes or 5)))


def pieces(text: str, size: int) -> list[str]:
    """`text` cut at line ends into pieces of at most `size` characters (a
    single longer line is cut between words)."""
    out: list[str] = []
    buf = ""
    for ln in text.split("\n"):
        while len(ln) > size:
            cut = ln.rfind(" ", 0, size)
            cut = cut if cut > 0 else size
            if buf:
                out.append(buf)
                buf = ""
            out.append(ln[:cut])
            ln = ln[cut:].lstrip()
        cand = f"{buf}\n{ln}" if buf else ln
        if len(cand) > size and buf:
            out.append(buf)
            buf = ln
        else:
            buf = cand
    if buf.strip():
        out.append(buf)
    return out


def segments(text: str) -> list[tuple[int, int, bool]]:
    """`text` cut at its chapter headings into (start, end, enhance) parts
    that cover all of it: each chapter from its heading to the next one,
    and the text before the first heading (enhanced only when it says
    anything besides the cast and notes)."""
    starts: list[int] = []
    pos = 0
    for ln in text.splitlines(keepends=True):
        if ln.startswith("#"):
            starts.append(pos)
        pos += len(ln)
    if not starts or starts[0] != 0:
        head = text[: starts[0]] if starts else text
        said = any(ln.strip() and not ln.strip().lower().startswith(("@cast", "//")) for ln in head.splitlines())
        out = [(0, len(head), said)]
    else:
        out = []
    for k, st in enumerate(starts):
        out.append((st, starts[k + 1] if k + 1 < len(starts) else len(text), True))
    return [x for x in out if x[1] > x[0]]


def _bare(reply: str) -> str:
    t = (reply or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def enhance_text(text: str, action: str, *, header: str = "", style: str = "", title: str = "",
                 premise: str = "", minutes: Optional[int] = None, story_text: str = "") -> str:
    """One Enhance call on at most prompting.AUDIO_SCRIPT_MAX characters,
    checked as a written part is (check_part). A chapter keeps its own
    heading. Raises EnhanceRefused, UnsafeScriptError or EmptyRewrite (an
    empty reply, or only the heading back, is never a rewrite)."""
    from . import prompting
    from .safety import UnsafeScriptError

    # What no voice reads is sent to the model too: checked first (a script
    # saved before these checks may hold some).
    sent = f"{header}\n\n{text}" if header else text
    sent_doc = story_script.parse(sent, style=style, max_minutes=0)
    check_unvoiced(sent, sent_doc)
    # The writer is chosen from the whole saved story (`story_text`) as well
    # as what is sent: a child named only in an earlier chapter still means
    # the planner, for every piece of one Enhance.
    writer = child_writer(sent_doc, title=title, premise=premise, other=unvoiced_text(sent, sent_doc))
    if not writer and story_text.strip():
        whole = story_script.parse(story_text, style=style, max_minutes=0)
        writer = child_writer(whole, title=title, premise=premise, other=unvoiced_text(story_text, whole))
    if action == ADULT_ACTION:
        # Asked here too: adult mode may be switched off while the job runs.
        why = CHILD_NOT_ADULT if writer else adult_rewrite_blocked(sent, title=title, premise=premise)
        if why:
            raise UnsafeScriptError(why)
    out = _bare(prompting.enhance(text, "audio_script", direction=direction(action, minutes),
                                  writer=writer, adult_story=True)["text"])
    out = _reply_cast(text, out, header)
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if first.startswith("#") and not out.startswith(first):
        out = f"{first}\n" + "\n".join(ln for ln in out.splitlines() if not ln.startswith("#")).strip()
    said = text.strip() != first.strip() if first.startswith("#") else bool(text.strip())
    if said and (not out.strip() or (first.startswith("#") and out.strip() == first.strip())):
        raise EmptyRewrite("The text model returned an empty rewrite; try again. Your text is unchanged.")
    check_part(header, out, style=style, title=title, premise=premise)
    return out


def _reply_cast(text: str, out: str, header: str) -> str:
    """An Enhance reply's @cast lines, spotted as the parser spots them
    (story_script.is_cast_line: after the sound cues it skips): dropped
    when the range it rewrote had none (the cast is the header's);
    otherwise a reply that declares a name the header, the range or the
    reply itself already declares, differently (description or placement),
    is refused: the later line would win, and the story would be checked
    with the new declaration in place of the one it has. Then the header
    with the reply is parsed and every name the header (or the range)
    declares must keep its declaration."""
    from .safety import UnsafeScriptError

    def refuse(name: str) -> None:
        raise UnsafeScriptError(f"The rewrite changes how {name} is declared in the cast; the cast is "
                                "edited by hand only.")

    if not any(story_script.is_cast_line(ln) for ln in text.splitlines()):
        out = "\n".join(ln for ln in out.splitlines() if not story_script.is_cast_line(ln)).strip()
    known: dict[str, tuple[Optional[str], str]] = {}
    for src in (header, text):
        for _, name, pan, description in _cast_decls(src):
            known.setdefault(name, (pan, description.lower()))
    for _, name, pan, description in _cast_decls(out):
        if name in known and known[name] != (pan, description.lower()):
            refuse(name)
        known[name] = (pan, description.lower())
    before = story_script.parse(f"{header}\n\n{text}" if header else text, max_minutes=0).cast
    after = story_script.parse(f"{header}\n\n{out}" if header else out, max_minutes=0).cast
    for name, member in before.items():
        if not member.declared:
            continue
        now = after.get(name)
        if now is None or (now.pan, now.description.lower()) != (member.pan, member.description.lower()):
            refuse(name)
    return out


def enhance_estimate(story: models.SoundStory, start: int, end: int) -> dict:
    from . import prompting

    text = (story.script_text or "")[start:end]
    calls = sum(len(pieces(text[a:b].strip("\n"), prompting.AUDIO_SCRIPT_MAX))
                for a, b, on in segments(text) if on and text[a:b].strip()) or 1
    unit = float(get_settings().cost_chat_per_story_call)
    return {"calls": calls, "unit_cost": unit, "cost": round(calls * unit, 4)}


def enhance_range(db: Session, story_id: int, gen: str = "") -> None:
    """The Enhance job's body (claim consumed by the caller; `gen` is the
    claim it holds): each chapter (or piece) of the range rewritten and
    checked, the result kept as a proposal (progress_json["enhance"]), then
    the story goes back to what it was. Stops before the next call when
    cancelled or claimed again; once a newer claim replaced its own, nothing
    it writes lands (the proposal belongs to the newer Enhance)."""
    from . import prompting
    from .safety import UnsafeScriptError

    story = db.get(models.SoundStory, story_id)
    if story is None:
        return
    progress = dict(story.progress_json or {})
    job = dict(progress.get(ENHANCE_KEY) or {})
    start, end = int(job.get("start") or 0), int(job.get("end") or 0)
    text = (story.script_text or "")[start:end]
    style = style_of(story)
    header = header_of(story.script_text)
    out_parts: list[str] = []
    story_event(db, story, "started", detail="Enhance")
    db.commit()

    def finish(state: str, error: str = "", after: str = "") -> None:
        prog = dict(story.progress_json or {})
        cur = dict(prog.get(ENHANCE_KEY) or job)
        cur.update({"status": state, "error": error})
        if after:
            cur["after"] = after
        prog[ENHANCE_KEY] = cur
        done = _mine(db.query(models.SoundStory), story_id, gen).update(
            {"status": _back_to(prog), "claim_token": "", "progress_json": prog}, synchronize_session=False)
        db.commit()
        if done == 1:
            db.refresh(story)
            story_event(db, story, "completed" if state == "ready" else "failed", detail="Enhance", error=error)
            db.commit()

    try:
        parts = segments(text)
        total = sum(1 for _, _, on in parts if on) or 1
        # Lengthen asks for N minutes in all: each piece gets its share, by
        # length, so four chapters don't each grow to N minutes.
        asked = job.get("minutes")
        voiced = sum(len(text[a:b].strip("\n")) for a, b, on in parts if on and text[a:b].strip()) or 1
        k = -1
        for a, b, on in parts:
            span = text[a:b]
            if not on or not span.strip():
                out_parts.append(span)
                continue
            k += 1
            if not _alive(story_id, gen):
                return
            lead = span[: len(span) - len(span.lstrip("\n"))]
            trail = span[len(span.rstrip("\n")):]
            body = span.strip("\n")
            rewritten = []
            for piece in pieces(body, prompting.AUDIO_SCRIPT_MAX):
                if not _alive(story_id, gen):
                    return
                share = max(1, round(float(asked) * len(piece) / voiced)) if asked else None
                rewritten.append(enhance_text(piece, str(job.get("action")), header=header, style=style,
                                              title=story.title or "", premise=story.premise or "",
                                              minutes=share, story_text=story.script_text or ""))
            new = "\n".join(rewritten)
            # Every rewritten chapter is checked whole, with the cast.
            check_part(header, new, style=style, title=story.title or "", premise=story.premise or "")
            out_parts.append(lead + new + (trail or ("\n" if b < len(text) else "")))
            db.refresh(story)
            prog = dict(story.progress_json or {})
            prog[ENHANCE_KEY] = {**(prog.get(ENHANCE_KEY) or job), "done": k + 1, "total": total}
            if _mine(db.query(models.SoundStory), story_id, gen).update(
                    {"progress_json": prog, "heartbeat_at": datetime.utcnow()}, synchronize_session=False) != 1:
                db.rollback()
                return
            story_event(db, story, "progress", detail=f"Enhance: part {k + 1} of {total}")
            db.commit()
            db.refresh(story)
        finish("ready", after="".join(out_parts))
    except prompting.EnhanceRefused as e:
        db.rollback()
        finish("failed", refused_message(e))
    except UnsafeScriptError as e:
        db.rollback()
        finish("failed", f"The rewrite was refused: {e} Your text is unchanged.")
    except EmptyRewrite as e:
        db.rollback()
        finish("failed", str(e))
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("sound story %s: enhance failed", story_id)
        finish("failed", f"The rewrite stopped: {str(e)[:300]}. Your text is unchanged.")


def refused_message(e) -> str:  # noqa: ANN001 — prompting.EnhanceRefused
    if e.reason == "minor":
        return "This text was refused: it appears to sexualise a minor. Your text is unchanged."
    if e.reason == "unsafe_rewrite":
        return "The rewrite was refused by the minors check, so your text is unchanged."
    return f"The text model ({e.model}) declined to rewrite this, so your text is unchanged."


# ---------- the sweeper ----------


def sweep(db: Session, *, now: datetime, limit, heartbeat) -> dict:  # noqa: ANN001 — timedeltas
    """Stories a dead worker left 'scripting' (or generating / rendering):
    past the queue time limit, or without a heartbeat for `heartbeat`, and
    whose queue entry is gone -> failed (Resume continues)."""
    from ..workers.queue import queue_entry_state

    S = models.SoundStory
    out = {"failed": 0}
    rows = (db.query(S).filter(S.status.in_(BUSY), S.updated_at <= now - min(limit, heartbeat))
            .order_by(S.id).limit(50).all())
    for story in rows:
        beat = story.heartbeat_at or story.updated_at
        stale = story.updated_at <= now - limit or (beat is not None and beat <= now - heartbeat)
        if not stale or queue_entry_state(story.queue_job_id or "") != "gone":
            continue
        progress = dict(story.progress_json or {})
        to = "failed"
        if progress.get(TASK_KEY) in (REGEN_KEY, PREVIEW_KEY):
            # A regenerate or preview request that died holding the lock:
            # the story goes back to what it was (its finished clips kept),
            # with the task it had (a clips run stays resumable).
            to = _back_to(progress)
            held = progress.pop(HELD_FROM_KEY, None)
            if isinstance(held, dict):
                for k in (TASK_KEY, "previous"):
                    if held.get(k) is None:
                        progress.pop(k, None)
                    else:
                        progress[k] = held[k]
        elif progress.get(TASK_KEY) == ENHANCE_KEY:
            to = _back_to(progress)
            progress[ENHANCE_KEY] = {**(progress.get(ENHANCE_KEY) or {}), "status": "failed", "error": STOPPED}
        elif progress.get(TASK_KEY) == RENDER_KEY:
            # A render a dead worker left: the story goes back to what it
            # was (no Resume: rendering again is free), its row fails, and
            # its scratch folder goes (below).
            from .audio_mix import SWEPT

            to = render_back(progress)
            progress[RENDER_KEY] = {**(progress.get(RENDER_KEY) or {}), "outcome": "failed", "error": SWEPT}
            db.query(models.SoundRender).filter(
                models.SoundRender.story_id == story.id, models.SoundRender.status == "rendering"
            ).update({"status": "failed", "error": SWEPT}, synchronize_session=False)
        res = db.execute(update(S).where(S.id == story.id, S.status == story.status,
                                         S.updated_at == story.updated_at)
                         .values(status=to, error=STOPPED if to == "failed" and progress.get(TASK_KEY) != RENDER_KEY
                                 else "", claim_token="",
                                 progress_json=progress, updated_at=datetime.utcnow()))
        if res.rowcount != 1:
            db.rollback()
            continue
        db.refresh(story)
        rendering = progress.get(TASK_KEY) == RENDER_KEY
        story_event(db, story, "failed", error=STOPPED if not rendering else "Stopped unexpectedly",
                    detail="Render" if rendering else "")
        db.commit()
        if rendering:
            from .audio_mix import clear_scratch

            clear_scratch(story.id)
        out["failed"] += 1
    return out


# ---------- output ----------


def doc_out(doc: StoryDoc) -> dict:
    return {
        "chapters": [{"index": c.index, "title": c.title, "line": c.line, "items": c.item_count,
                      "est_seconds": round(c.est_seconds, 1)} for c in doc.chapters],
        "cast": [{"name": c.name, "pan": c.pan, "description": c.description, "declared": c.declared}
                 for c in doc.cast.values()],
        "warnings": [{"line": w.line, "message": w.message} for w in doc.warnings],
        "est_seconds": round(doc.est_seconds, 1),
        "voiced_chars": doc.voiced_chars,
        "words": doc.word_count,
        "sfx": len(doc.sfx()),
    }


def to_out(story: models.SoundStory, *, full: bool = True) -> dict:
    progress = dict(story.progress_json or {})
    out = {
        "id": story.id, "title": story.title or "", "kind": story.kind or "story", "premise": story.premise or "",
        "target_minutes": story.target_minutes or 10, "settings": dict(story.settings_json or {}),
        "script_version": story.script_version or 0, "status": story.status, "error": story.error or "",
        "estimated_cost": story.estimated_cost or 0.0, "actual_cost": story.actual_cost or 0.0,
        "task": progress.get(TASK_KEY) if story.status in BUSY else None,
        "writer": writer_progress(story), "can_resume": can_resume(story),
        "created_at": story.created_at.isoformat() if story.created_at else None,
        "updated_at": story.updated_at.isoformat() if story.updated_at else None,
    }
    from . import sound_clips

    out["clips"] = sound_clips.progress_out(story)
    r = progress.get(RENDER_KEY) or {}
    # The render running now (services/audio_mix.py; GET .../renders has the rest).
    out["render"] = {"running": story.status == "rendering" and progress.get(TASK_KEY) == RENDER_KEY,
                     "render_id": r.get("render_id"), "step": r.get("step") or "",
                     "blocks_done": int(r.get("blocks_done") or 0), "blocks_total": int(r.get("blocks_total") or 0),
                     "chapter": int(r.get("chapter") or 0)}
    out["cast_voices"] = dict(story.cast_json or {})
    if full:
        out["script_text"] = story.script_text or ""
        out["enhance"] = progress.get(ENHANCE_KEY)
        out["parsed"] = doc_out(parse_story(story))
    return out


def dumps(x) -> str:  # noqa: ANN001
    return json.dumps(x, ensure_ascii=False)
