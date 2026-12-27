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
from . import image_ops
from . import model_registry as reg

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


def saved_from(db: Session, asset_id: int) -> Optional[models.AssetGenerationJob]:
    """The Studio result a Cast picture was saved from; None for an upload."""
    asset = db.get(models.Asset, asset_id)
    if asset is None or not asset.generation_job_id:
        return None
    return db.get(models.AssetGenerationJob, asset.generation_job_id)


def history(db: Session, job: Optional[models.AssetGenerationJob]) -> tuple[list[str], bool]:
    """(the words every step of a Studio picture's history was made from,
    oldest first; whether all of it was read). The words: the prompt it was
    made from, each change's sentence, and for a frame of a clip the clip's
    words and those behind the picture it started from, the clip it
    continues or the clips it joins. A cutout, an upscale or a saved frame
    adds no words of its own. A Cast picture saved from Studio leads to the
    result it was saved from (also once that is deleted from Studio); an
    uploaded one has none.

    The walk goes from the newest step back and stops after HISTORY_JOBS:
    what is left unread then is the oldest part, which says who is in the
    picture, so the caller must treat the history as unknown (False)."""
    from . import video_ops

    Job = models.AssetGenerationJob
    out: list[str] = []
    seen: set[int] = set()
    todo: list[Optional[models.AssetGenerationJob]] = [job]
    while todo and len(seen) < HISTORY_JOBS:
        step = todo.pop()
        if step is None or step.id in seen:
            continue
        seen.add(step.id)
        if step.operation == video_ops.JOIN_OP:
            todo += [db.get(Job, i) for i in video_ops.join_options(step)[0]]
            continue
        if not step.operation or step.operation == OP:
            out.append((step.prompt or "").strip())  # newest first; turned round below
        before = [step.source_job_id, step.first_frame_job_id, (step.options_json or {}).get(video_ops.CONTINUES)]
        todo += [db.get(Job, int(i)) for i in before if isinstance(i, int) or (isinstance(i, str) and i.isdigit())]
        todo += [saved_from(db, i) for i in (step.source_asset_id, step.first_frame_asset_id) if i]
    words = [w for w in reversed(out) if w]
    words = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]  # a retry repeats its words
    return words, not any(s is not None and s.id not in seen for s in todo)


def words_behind(db: Session, job: Optional[models.AssetGenerationJob]) -> list[str]:
    """The words of history(); see there for when they aren't all of it."""
    return history(db, job)[0]


def _picture_of(db: Session, row) -> Optional[models.AssetGenerationJob]:  # noqa: ANN001
    """The Studio result behind the picture `row` is made from: a "Change
    this" job's source, or the picture a clip starts from (a Studio clip, a
    storyboard shot, or the request for one)."""
    for name in ("source_job_id", "first_frame_job_id"):
        if getattr(row, name, None):
            return db.get(models.AssetGenerationJob, getattr(row, name))
    for name in ("source_asset_id", "first_frame_asset_id"):
        if getattr(row, name, None):
            return saved_from(db, getattr(row, name))
    return None


def history_unread(db: Session, row) -> bool:  # noqa: ANN001
    """The picture `row` is made from has more history than is read: who is
    in it isn't known, so the content filter must stay on for it."""
    return not history(db, _picture_of(db, row))[1]


def whole_request(db: Session, row) -> str:  # noqa: ANN001
    """What a "Change this" job, or a clip that starts from a picture, asks
    for as one text: the words behind the picture, then its own. The safety
    check reads this as well as the row's own words, so a rule that needs
    two facts (who is in the picture, and what they are to do) sees both,
    as it would in one prompt. The own words alone when the picture has
    none, or was made from the very same ones."""
    own = row.prompt or ""
    words = words_behind(db, _picture_of(db, row))
    if words and words[-1] == own.strip():
        words = words[:-1]
    return "\n".join([*words, own])


def filter_on(db: Session, row) -> bool:  # noqa: ANN001
    """Whether the picture `row` is made from must be sent with the
    provider's own content check on, whoever it shows: the whole request
    names a minor (as a prompt naming one does), or the picture's history
    is too long to read to its start."""
    from . import safety

    return safety.mentions_minor(whole_request(db, row)) or history_unread(db, row)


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
