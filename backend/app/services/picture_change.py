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


def _takes(model: str, catalog: dict) -> bool:
    from ..providers import runware, sogni

    if not model or model.startswith("custom:"):
        return False  # a trained model makes its character from words
    if reg.provider_for("image", model) == "mock":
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
    return _takes(model, _catalog())


def takers(model_ids: Iterable[str]) -> set[str]:
    """Those of `model_ids` that take a picture (one catalog read for all)."""
    catalog = _catalog()
    return {m for m in model_ids if _takes(m, catalog)}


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
