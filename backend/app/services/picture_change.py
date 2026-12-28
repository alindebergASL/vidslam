"""Change this: a new version of a finished picture, made from the picture
itself and a sentence saying what to change ("make the coat red").

The result is a Studio job with operation "edit" whose source is the
picture it was made from (a Studio result or a Cast picture). It is a copy
of that picture wherever it is used next, as a cutout or an upscale is
(pipeline.studio_cast_source), so a changed picture of a Cast character is
still that character's picture."""
from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy.orm import Session

from .. import models
from . import image_ops, safety
from . import model_registry as reg
from .safety import UnsafePromptError

OP = "edit"
LABEL = "Changed"
NO_MODEL = "None of your picture models can change a picture. Pick one that takes a picture in Settings → Models."


def _route(model: str) -> str:
    """What decides a model's provider: its prefix, or "" for every model the
    active provider serves (one routing lookup each, however many models)."""
    return model.split("/", 1)[0] + "/" if model.startswith(("sogni/", "runware/", "mock/")) else ""


def _takes(model: str, catalog: dict, mocked: dict[str, bool]) -> bool:
    from ..providers import runware, sogni

    if not model or model.startswith("custom:"):
        return False  # a trained model makes its character from words
    route = _route(model)
    if route not in mocked:
        mocked[route] = reg.provider_for("image", model) == "mock"
    if mocked[route]:
        return True  # the pretend provider draws what it is told; asked of this model's own provider
    if sogni.is_sogni(model):
        return sogni.can_use_references(model)
    if runware.is_runware(model):
        return runware.takes_reference_pictures(model)
    entry = catalog.get(model)
    if entry is None:
        return False
    if "takes_pictures" in entry:
        return bool(entry["takes_pictures"])
    return "image" in [str(x).lower() for x in entry.get("input_modalities") or []]


def _catalog() -> dict:
    """The stored image entries by id (as polled: what a model takes isn't
    changed by keys or prices, so the live view isn't needed)."""
    from . import model_catalog

    return {e.get("id"): e for e in (reg.get_setting(model_catalog.CATALOG_KEY) or {}).get("entries") or []
            if e.get("kind") == "image"}


def takes_pictures(model: str) -> bool:
    """Whether a picture model makes its picture from one sent along (an
    edit), rather than from words alone."""
    return _takes(model, _catalog(), {})


def takers(model_ids: Iterable[str]) -> set[str]:
    """Those of `model_ids` that take a picture (one catalog read for all)."""
    catalog, mocked = _catalog(), {}
    return {m for m in model_ids if _takes(m, catalog, mocked)}


def pick_model(db: Session, asked: Optional[str], source: Optional[models.AssetGenerationJob]) -> str:
    """The model that makes the change: the one asked for; else the source
    picture's own when it takes a picture; else the active picture model.
    OpError when that one can't change a picture."""
    from .pipeline import _resolve_model

    if asked:
        model = _resolve_model(db, asked)
        if not takes_pictures(model):
            raise image_ops.OpError(422, f"{model} makes pictures from words only; pick a model that takes a picture")
        return model
    for candidate in ((source.provider_model if source is not None and not source.operation else ""),
                      reg.active_model("image")):
        model = _resolve_model(db, candidate) if candidate else ""
        if model and takes_pictures(model):
            return model
    raise image_ops.OpError(422, NO_MODEL)


# How far back a picture's history is read (words_behind): enough for any
# real chain of changes, and a bound on what one check costs.
HISTORY_JOBS = 40


# options_json of a Studio job: {"<asset id>": the Studio result that Cast
# picture was saved from, or None (an upload)} for each picture it was made
# from that has been deleted since (pipeline.remember_deleted_pictures).
DELETED_SOURCES = "deleted_sources"


# (the Studio result behind a picture, or None when it has none; whether
# that is known). (None, False): what the picture was made from can't be found.
_Behind = tuple[Optional[models.AssetGenerationJob], bool]


def _behind_asset(db: Session, asset_id: int, holder=None) -> _Behind:  # noqa: ANN001 — a Studio job
    """The Studio result a Cast picture was saved from; an upload has none.
    A picture deleted since: as `holder`, made from it, noted then (the note
    goes first: SQLite may have given the id to another picture)."""
    noted = (getattr(holder, "options_json", None) or {}).get(DELETED_SOURCES)
    if isinstance(noted, dict) and str(asset_id) in noted:
        source = noted[str(asset_id)]
        return (None, True) if source is None else _behind_job(db, source)
    asset = db.get(models.Asset, asset_id)
    if asset is None:
        return None, False
    return _behind_job(db, asset.generation_job_id) if asset.generation_job_id else (None, True)


def _behind_job(db: Session, job_id) -> _Behind:  # noqa: ANN001 — an id from a row or its options
    if not (isinstance(job_id, int) or (isinstance(job_id, str) and job_id.isdigit())):
        return None, False
    job = db.get(models.AssetGenerationJob, int(job_id))
    return job, job is not None


def opening_assets(db: Session, model: str, strategy: str, asset_ids: list[int]) -> list[int]:
    """Which of its reference pictures a clip about to be sent will really
    open on (and, for the second of frame pictures, end on), as the video
    adapters send them: the first of a "frame_images" clip, and the second
    where the model can end on one; the first one on a model that only works
    from a picture. The others are loose references, and so are all of them
    on any other model. Pictures deleted since aren't sent. For a clip made
    already: _opened_on."""
    from ..providers import video_capabilities

    if not asset_ids:
        return []
    there = {i for (i,) in db.query(models.Asset.id).filter(models.Asset.id.in_(asset_ids))}
    live = [i for i in dict.fromkeys(asset_ids) if i in there]
    if not live:
        return []
    caps = video_capabilities(model)
    if strategy == "frame_images":
        return live[:2 if caps.last_frame or not caps.known else 1]
    return live[:1] if caps.needs_first_frame else []


def _opened_on(db: Session, clip: models.AssetGenerationJob) -> list[_Behind]:
    """What is behind the reference picture a Studio clip made already
    opened on: the first one it was sent, on a model that only works from a
    picture. One deleted since still counts, as noted then. An id that is
    neither there nor noted may have been the one: not known."""
    from ..providers import video_capabilities
    from .pipeline import _asset_ids

    ids = _asset_ids(clip.reference_asset_ids_json)
    if not ids or not video_capabilities(clip.provider_model or "").needs_first_frame:
        return []
    noted = (clip.options_json or {}).get(DELETED_SOURCES)
    if (isinstance(noted, dict) and str(ids[0]) in noted) or db.get(models.Asset, ids[0]) is not None:
        return [_behind_asset(db, ids[0], clip)]
    # Gone without a note: before the clip was made (then the next one was
    # sent) or after. Both are read, and the history isn't complete.
    left = next((i for i in ids[1:] if db.get(models.Asset, i) is not None), None)
    return [(None, False)] + ([_behind_asset(db, left, clip)] if left is not None else [])


def _before(db: Session, step: models.AssetGenerationJob) -> list[_Behind]:
    """What one Studio result was made from, a step back."""
    from . import video_ops

    if step.operation == video_ops.JOIN_OP:
        return [_behind_job(db, i) for i in video_ops.join_options(step)[0]]
    out = [_behind_job(db, i) for i in (step.source_job_id, step.first_frame_job_id,
                                        (step.options_json or {}).get(video_ops.CONTINUES)) if i]
    out += [_behind_asset(db, i, step) for i in (step.source_asset_id, step.first_frame_asset_id) if i]
    if step.operation in (OP, *image_ops.OPS) and not step.source_job_id and not step.source_asset_id:
        # Its picture was deleted (the column is cleared with it): as noted then.
        noted = (step.options_json or {}).get(DELETED_SOURCES)
        out += [_behind_asset(db, int(i), step) for i in noted] if isinstance(noted, dict) and noted else [(None, False)]
    if step.output_kind == "video_clip" and not step.operation and not step.first_frame_job_id \
            and not step.first_frame_asset_id:
        out += _opened_on(db, step)
    return out


def history(db: Session, job: Optional[models.AssetGenerationJob]) -> tuple[list[str], bool]:
    """(the words every step of a Studio picture's history was made from,
    oldest first; whether all of it was read). The words: the prompt it was
    made from, each change's sentence, and for a frame of a clip the clip's
    words and those behind the picture it started from, the clip it
    continues or the clips it joins. A cutout, an upscale or a saved frame
    adds no words of its own. A Cast picture saved from Studio leads to the
    result it was saved from (also once either is deleted); an uploaded one
    has none.

    The walk goes from the newest step back and stops after HISTORY_JOBS:
    what is left unread then is the oldest part, which says who is in the
    picture, so the caller must treat the history as unknown (False). The
    same when a step was made from something that can't be found any more."""
    out: list[str] = []
    seen: set[int] = set()
    complete = True
    todo: list[models.AssetGenerationJob] = [job] if job is not None else []
    while todo and len(seen) < HISTORY_JOBS:
        step = todo.pop()
        if step.id in seen:
            continue
        seen.add(step.id)
        if not step.operation or step.operation == OP:
            out.append((step.prompt or "").strip())  # newest first; turned round below
        for before, known in _before(db, step):
            complete = complete and known
            if before is not None:
                todo.append(before)
    words = [w for w in reversed(out) if w]
    words = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]  # a retry repeats its words
    return words, complete and all(s.id in seen for s in todo)


def words_behind(db: Session, job: Optional[models.AssetGenerationJob]) -> list[str]:
    """The words of history(); see there for when they aren't all of it."""
    return history(db, job)[0]


def _all_words(db: Session, row, opens_on: Iterable[int] = ()) -> tuple[list[str], bool]:  # noqa: ANN001
    """history() of every picture `row` is made from: a "Change this" job's
    source, or the picture a clip starts from (a Studio clip, a storyboard
    shot, or the request for one), chosen for it or (`opens_on`, asset ids)
    the reference pictures it opens on (opening_assets). `picture_words`: an
    ambient scene's own picture has no Studio result, only these."""
    behind: list[_Behind] = []
    if getattr(row, "source_job_id", None) or getattr(row, "first_frame_job_id", None):
        behind.append(_behind_job(db, getattr(row, "source_job_id", None) or row.first_frame_job_id))
    elif getattr(row, "source_asset_id", None) or getattr(row, "first_frame_asset_id", None):
        behind.append(_behind_asset(db, getattr(row, "source_asset_id", None) or row.first_frame_asset_id, row))
    behind += [_behind_asset(db, i) for i in opens_on]
    words: list[str] = [w for w in [(getattr(row, "picture_words", None) or "").strip()] if w]
    complete = True
    for job, known in behind:
        some, read = history(db, job)
        words += [w for w in some if w not in words]
        complete = complete and known and read
    own = (row.prompt or "").strip()
    if words and words[-1] == own:
        words = words[:-1]  # made from the very same words: nothing to add
    return words, complete


def whole_request(db: Session, row, opens_on: Iterable[int] = ()) -> str:  # noqa: ANN001
    """What a "Change this" job, or a clip that starts from a picture, asks
    for as one text: the words behind the picture, then its own. The safety
    check reads this as well as the row's own words, so a rule that needs
    two facts (who is in the picture, and what they are to do) sees both,
    as it would in one prompt. The own words alone when the picture has
    none, or was made from the very same ones."""
    return "\n".join([*_all_words(db, row, opens_on)[0], row.prompt or ""])


def _room(own: str, negative: str) -> int:
    """How many characters of a picture's history fit in front of `own` in
    what the safety check's model reads at once."""
    from .minor_check import JUDGE_WINDOW, classifier_text, quote_marks

    return JUDGE_WINDOW - len(classifier_text(quote_marks(own), quote_marks(negative))) - 2


def _fits(whole: str, negative: str) -> bool:
    return _room(whole, negative) >= 0


# Added to a refusal of the whole request: the words refused may not be the
# ones on the screen.
COUNTS_CLIP = ("The words its starting picture was made from count too: choose another picture, or reword the clip.")
COUNTS_CHANGE = "The words the picture was made from count too."
SHORTEN = ("This was refused: together with the words its picture was made from, it is longer than the safety check "
           "can read. Shorten what you wrote here, or its avoid list.")
TOO_FAR_BACK = ("This was refused: the picture it is made from has a history longer than the safety check can read. "
                "Choose another picture.")

# A history longer than the check's model reads at once is read in
# overlapping windows, each with the start of the history in front (it says
# who is in the picture) and the row's own words behind.
MIN_WINDOW = 960  # characters of history a window must have room for (what explicit_check.parts can cut to)
HEAD = 600
MAX_WINDOWS = 12


class _Unread(UnsafePromptError):
    """Refused because the check can't read all of it, not for what it says."""


def _windows(before: str, own: str, negative: str) -> Optional[list[str]]:
    """`before` (the words behind a picture) and `own` as texts the check's
    model reads whole (and, on a clean deployment, the explicit check, which
    would cut a longer one again); None when `own` leaves too little room."""
    from . import explicit_check

    room = _room(own, negative)
    if explicit_check.active():
        room = min(room, explicit_check.PART - len(own) - 2)
    if room < MIN_WINDOW:
        return None
    head = before[: min(HEAD, room // 4)]
    if len(head) < len(before) and not before[len(head)].isspace() and " " in head:
        head = head[: head.rindex(" ")]  # never half a word, or half an age
    head = head.strip()
    out = explicit_check.parts(before, size=room - len(head) - 20)
    return [f"{w}\n{own}" if i == 0 else f"{head}\n…\n{w}\n{own}" for i, w in enumerate(out)]


def _paused(e: Exception) -> bool:
    """The check couldn't run (no verdict), rather than refused."""
    from . import explicit_check, minor_check

    return str(e) in (minor_check.UNAVAILABLE, minor_check.UNAVAILABLE_CLEAN, minor_check.CREDIT,
                      minor_check.CREDIT_CLEAN, explicit_check.PROMPT_UNAVAILABLE, explicit_check.PROMPT_CREDIT)


def _check_windows(whole: str, windows: list[str], negative: str, kind: str, ask: bool) -> None:
    """The model's part of the check of a request read in windows; the word
    rules have read the whole. `ask`: it is asked about each (it would be
    about the whole). What happens when it can't answer is decided by the
    whole too: a request that waits then stops at the first window without
    a verdict. One that may go ahead still has the others read; after a
    second one (in an outage each can take until it times out) only a
    refusal given before still counts, and nothing more is asked."""
    from . import explicit_check, minor_check

    waits = minor_check._fails_closed(whole, negative, kind)
    missed = 0
    for w in windows if ask else []:
        if missed == 2:
            if minor_check.cached(minor_check.text_hash(w, negative)) == "minor_sexual":
                raise UnsafePromptError(minor_check.REFUSED)
            continue
        try:
            # As a kind that always waits, so that a window without a
            # verdict says so; the question and the verdict are the same.
            minor_check._check_minors(w, negative, kind="script", words=False)
        except safety.UnsafeScriptError as e:
            if waits or not _paused(e):
                raise
            missed += 1
    if explicit_check.active():
        for w in windows:
            explicit_check.check_prompt(w)
        explicit_check.check_avoid(negative)


def check_request(db: Session, row, negative: str = "", *, kind: str,  # noqa: ANN001
                  opens_on: Iterable[int] = ()) -> None:
    """The safety check of the whole request (whole_request); nothing to do
    when the picture adds no words. The row's own words are checked on their
    own as well, as every prompt is. Raises UnsafeScriptError.

    A long history isn't refused for its length: the word rules read all of
    it at once, and the model reads it in windows (_windows), every one of
    them when it would be asked about the whole. What the model should judge
    and can't is refused: the row's own words fill what it reads (they can
    be shortened), or there are more than MAX_WINDOWS.

    Not covered: two facts far apart in a long history, neither at its start
    nor in the row's own words, are never in one window, so only the word
    rules see them together (a join of many clips, mostly)."""
    from . import explicit_check, minor_check

    own = row.prompt or ""
    whole = whole_request(db, row, list(opens_on))
    if whole == own:
        return
    try:
        if _fits(whole, negative):
            minor_check.check_generation(whole, negative, kind=kind)
            return
        minor_check._word_filter(whole, negative, kind)
        ask = minor_check.needs_ai(whole, negative, kind=kind)
        if not ask and not explicit_check.active():
            return  # nothing the model is asked about, in one prompt or in many
        # Quoted before it is measured and cut, as the check quotes it.
        windows = _windows(minor_check.quote_marks(whole[: len(whole) - len(own)].strip()), own, negative)
        if windows is None or len(windows) > MAX_WINDOWS or not all(_fits(w, negative) for w in windows):
            raise _Unread(SHORTEN if windows is None else TOO_FAR_BACK)
        _check_windows(whole, windows, negative, kind, ask)
    except _Unread:
        raise
    except safety.UnsafeScriptError as e:
        if _paused(e) or str(e) in (minor_check.DECLINED, explicit_check.PROMPT_DECLINED):
            raise
        raise type(e)(f"{e} {COUNTS_CHANGE if kind == 'image' else COUNTS_CLIP}") from None


def filter_on(db: Session, row, negative: str = "", opens_on: Iterable[int] = ()) -> bool:  # noqa: ANN001
    """Whether the picture `row` is made from must be sent with the
    provider's own content check on, whoever it shows: the whole request
    names a minor (as a prompt naming one does), or it wasn't judged in one
    look (a history read in windows, too long to be read to its start, or
    with a step that can't be found any more). Sogni and Runware have such a setting; OpenRouter's video models
    have none, so there it changes nothing."""
    words, complete = _all_words(db, row, opens_on)
    whole = "\n".join([*words, row.prompt or ""])
    return not complete or safety.mentions_minor(whole) or (bool(words) and not _fits(whole, negative))


def _aspect(w: int, h: int) -> str:
    """The shape Studio offers that is nearest the picture's own."""
    if not w or not h:
        return ""
    ratio = w / h
    return min((("9:16", 9 / 16), ("1:1", 1.0), ("16:9", 16 / 9)), key=lambda a: abs(a[1] - ratio))[0]


def new_job(db: Session, prompt: str, model: Optional[str], *, source_job_id: Optional[int] = None,
            source_asset_id: Optional[int] = None) -> models.AssetGenerationJob:
    """The checked, unsaved job for one change (the caller checks the words,
    stores and queues it). OpError for anything that can't run."""
    from .provider_gate import require_model

    prompt = " ".join((prompt or "").split())
    if not prompt:
        raise image_ops.OpError(422, "Say what to change")
    src = None
    if source_job_id is not None:
        found = db.get(models.AssetGenerationJob, source_job_id)
        if found is not None and found.output_kind != "image":
            raise image_ops.OpError(422, "Only a picture can be changed this way, not a clip")
        src = image_ops.source_job(db, source_job_id)
        owner_kind, owner_id = src.owner_kind, src.owner_id
        place = image_ops.beside(src)
    elif source_asset_id is not None:
        owner_kind, owner_id = image_ops.asset_owner(image_ops.source_asset(db, source_asset_id))
        place = image_ops.kept_with(owner_kind, owner_id)
    else:
        raise image_ops.OpError(422, "Pick a picture")
    model = pick_model(db, model, src)
    # The model's provider switched off in Settings: 409 before anything is queued.
    require_model("image", model, db)
    w, h = image_ops.source_dims(db, source_job_id=source_job_id, source_asset_id=source_asset_id)
    return models.AssetGenerationJob(
        owner_kind=owner_kind, owner_id=owner_id, output_kind="image", prompt=prompt,
        negative_prompt="", reference_asset_ids_json=[], provider_model=model, label=LABEL, operation=OP,
        source_job_id=source_job_id, source_asset_id=source_asset_id, aspect_ratio=_aspect(w, h), **place,
        options_json={}, status="pending",
    )
