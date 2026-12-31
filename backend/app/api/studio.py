from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Response, UploadFile
from sqlalchemy import and_, case, false, func, or_, update
from sqlalchemy.orm import Session

from .. import models
from ..db import get_db
from ..schemas import AssetOut, StudioJobOut, StudioRequest
from ..schemas.api import (
    ASSET_TYPES,
    CHARACTER_SHEET_VIEWS,
    CharacterSheetOut,
    CharacterSheetRequest,
    CharacterSheetView,
    ImageOpEstimateOut,
    ImageOpModelOut,
    StudioAssigned,
    StudioBinOut,
    StudioBulkAssign,
    StudioBulkAssignOut,
    StudioBulkBin,
    StudioBulkBinOut,
    StudioBulkDelete,
    StudioBulkDeleteOut,
    StudioBulkFavorite,
    StudioBulkFavoriteOut,
    StudioBulkMove,
    StudioBulkMoveOut,
    StudioBulkSave,
    StudioBulkSaveOut,
    StudioChangeRequest,
    StudioContinueInfo,
    StudioContinueRequest,
    StudioEmptyBinOut,
    StudioFolderIn,
    StudioFolderOut,
    StudioFoldersOut,
    StudioFrameRequest,
    StudioGuessedOut,
    StudioJobUpdate,
    StudioJoinRequest,
    StudioMoved,
    StudioRemoveBackgroundRequest,
    StudioRetryRequest,
    StudioSaveRequest,
    StudioSkipped,
    StudioUpscaleRequest,
)
from ..services import cast_bin, provider_gate, studio_bin, thumbs
from ..services.image_ops import NOBODY, beside, kept_with, live_folder, owner_exists
from ..services.model_registry import LOCAL_PREFIX
from ..services.pictures import picture_response
from ..services.pipeline import (
    PICK_AN_OWNER,
    STUDIO_DELETED,
    options_with_audio,
    save_studio_result_as_asset,
    studio_clip_audio,
)
from ..services.ratelimit import rate_limit
from ..services.spend import budget_guard
from ..services.storage import drop_reference_copy
from ..workers.jobs import generate_asset_job
from ..workers.queue import enqueue
from .auth import require_auth

router = APIRouter(dependencies=[Depends(require_auth)])


def _check_folder(db: Session, folder_id: Optional[int]) -> None:
    if folder_id is not None and live_folder(db, folder_id) is None:
        raise HTTPException(404, FOLDER_GONE)


FOLDER_GONE = "That folder was deleted"


def _enqueue_jobs(db: Session, jobs: list[models.AssetGenerationJob]) -> list[models.AssetGenerationJob]:
    """Store new jobs (one commit) and enqueue each on its own. When the
    queue refuses one, it and the rest are marked failed (nothing would
    ever run them) before the error goes back to the caller."""
    db.add_all(jobs)
    db.commit()
    for job in jobs:
        db.refresh(job)
    for i, job in enumerate(jobs):
        try:
            qid = enqueue(generate_asset_job, job.id)
            # The sweeper leaves a pending job alone while this entry waits.
            db.query(models.AssetGenerationJob).filter(
                models.AssetGenerationJob.id == job.id, models.AssetGenerationJob.status == "pending",
            ).update({"queue_job_id": str(qid)[:80]}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
            left = [j.id for j in jobs[i:]]
            db.query(models.AssetGenerationJob).filter(
                models.AssetGenerationJob.id.in_(left),
                models.AssetGenerationJob.status == "pending",
            ).update({"status": "failed", "error": "Couldn't queue this job"}, synchronize_session=False)
            db.commit()
            raise
    return jobs


def _video_model(db: Session, model: Optional[str]) -> str:
    from ..services.model_registry import active_model
    from ..services.pipeline import _resolve_model

    return _resolve_model(db, model or active_model("video"))


def _check_first_frame(db: Session, output_kind: str, model: Optional[str],
                       job_id: Optional[int], asset_id: Optional[int]) -> None:
    """A clip that starts from a picture: the picture is usable and the
    video model can start from one (422 before anything is queued)."""
    if job_id is None and asset_id is None:
        return
    if output_kind != "video_clip":
        raise HTTPException(422, "Only clips can start from a picture")
    if job_id is not None and asset_id is not None:
        raise HTTPException(422, "Pick one picture to start from, not two")
    if job_id is not None:
        src = _live_job(db, job_id)
        if src is None:
            raise HTTPException(404, "The picture to start from was deleted")
        if (src.output_kind != "image" or src.status not in ("completed", "saved")
                or not src.result_path or not Path(src.result_path).exists()):
            raise HTTPException(422, "Only a finished Studio picture can start a clip")
    else:
        asset = db.get(models.Asset, asset_id)
        if asset is None:
            raise HTTPException(404, "The picture to start from was deleted")
        if not (asset.mime_type or "").startswith("image/"):
            raise HTTPException(422, "Only a picture can start a clip")
    from ..providers import video_capabilities

    resolved = _video_model(db, model)
    if not video_capabilities(resolved).first_frame:
        raise HTTPException(422, f"{resolved or 'This model'} can't start from a picture; pick another model")


def _check_safety(prompt: str, negative: str, output_kind: str, *, avoid_defaults: bool = True) -> None:
    """The safety check now, as the worker will run it (same avoid list,
    so the worker's check is a cache hit): a refusal is a 422.
    `avoid_defaults=False`: a job that is sent without the Settings avoid
    list (a picture change) is checked without it too."""
    from ..services.minor_check import check_or_422
    from ..services.prompting import effective_negative

    kind = "image" if output_kind == "image" else "video"
    check_or_422(prompt or "", effective_negative(kind, negative or "") if avoid_defaults else (negative or ""), kind=kind)


def _check_start_picture(db: Session, row, model: Optional[str]) -> None:  # noqa: ANN001 — a StudioRequest or a job
    """A clip that starts from a picture, chosen for it or the reference
    picture its model opens on: the words behind the picture and the clip's
    own, checked together as the worker does. 422 when refused."""
    from ..services.picture_change import opening_assets
    from ..services.pipeline import _asset_ids, check_start_picture
    from ..services.prompting import effective_negative
    from ..services.safety import UnsafeScriptError

    chosen = row.first_frame_job_id is not None or row.first_frame_asset_id is not None
    ids = row.reference_asset_ids if isinstance(row, StudioRequest) else row.reference_asset_ids_json
    opens_on = [] if chosen else opening_assets(db, _video_model(db, model), "input_references", _asset_ids(ids))
    if not chosen and not opens_on:
        return
    try:
        check_start_picture(db, row, effective_negative("video", row.negative_prompt or ""), opens_on)
    except UnsafeScriptError as e:
        raise HTTPException(422, str(e)) from None


def _create_jobs(db: Session, body: StudioRequest, output_kind: str, count: int, *,
                 options: Optional[dict] = None, place: Optional[dict] = None) -> StudioJobOut:
    """`count` separate jobs for one request (same prompt, refs, model and
    aspect), each enqueued on its own. Answers with the first job plus the
    ids of all of them. `options`: each job's options_json (a continuation's
    intent). `place`: where they go (image_ops.beside), else the folder asked
    for, kept with the owner."""
    if not owner_exists(db, body.owner_kind, body.owner_id):
        raise HTTPException(404, "owner not found")
    _check_folder(db, body.folder_id)
    # The model's provider switched off in Settings: 409 before anything is queued.
    provider_gate.require_model("image" if output_kind == "image" else "video", body.model or None, db)
    _check_first_frame(db, output_kind, body.model or None, body.first_frame_job_id, body.first_frame_asset_id)
    _check_safety(body.prompt, body.negative_prompt, output_kind)
    if output_kind == "video_clip":
        _check_start_picture(db, body, body.model)
    place = place or {"folder_id": body.folder_id, **kept_with(body.owner_kind, body.owner_id)}
    jobs = _enqueue_jobs(db, [
        models.AssetGenerationJob(
            owner_kind=body.owner_kind,
            owner_id=body.owner_id,
            output_kind=output_kind,
            duration_seconds=body.duration_seconds,
            prompt=body.prompt,
            negative_prompt=body.negative_prompt,
            reference_asset_ids_json=list(body.reference_asset_ids),
            aspect_ratio=body.aspect_ratio or "",
            provider_model=body.model or "",
            first_frame_job_id=body.first_frame_job_id,
            first_frame_asset_id=body.first_frame_asset_id,
            **place,
            # A clip keeps its sound choice (Retry and Try another model reuse
            # it), beside `options` (a continuation's intent).
            options_json=(options_with_audio(options, body.audio) if output_kind == "video_clip"
                          else dict(options) if options else None),
            status="pending",
        )
        for _ in range(count)
    ])
    out = _with_costs(db, [jobs[0]])[0]
    out.batch_ids = [j.id for j in jobs]
    return out


def _with_costs(db: Session, jobs: list[models.AssetGenerationJob]) -> list[StudioJobOut]:
    """The jobs as StudioJobOut with what the spend ledger holds for each:
    one query for the images ("studio_job:<id>") and one for the clips
    (their studio VideoJobs' "video_job:<vid>" entries), whatever the count."""
    Spend, Video = models.SpendEntry, models.VideoJob
    costs: dict[int, tuple[float, bool]] = {}
    estimate = func.max(case((Spend.is_estimate.is_(True), 1), else_=0))
    image_ids = [j.id for j in jobs if j.output_kind == "image"]
    if image_ids:
        by_ref = {f"studio_job:{i}": i for i in image_ids}
        rows = (
            db.query(Spend.ref, func.sum(Spend.cost_usd), estimate)
            .filter(Spend.ref.in_(list(by_ref)))
            .group_by(Spend.ref)
            .all()
        )
        for ref, total, est in rows:
            costs[by_ref[ref]] = (float(total or 0.0), bool(est))
    clip_ids = [j.id for j in jobs if j.output_kind != "image"]
    if clip_ids:
        # Two indexed lookups: the clips' video jobs, then their ledger rows.
        owner = {f"video_job:{vid}": ref_id for vid, ref_id in
                 db.query(Video.id, Video.ref_id).filter(Video.purpose == "studio", Video.ref_id.in_(clip_ids))}
        if owner:
            rows = (
                db.query(Spend.ref, func.sum(Spend.cost_usd), estimate)
                .filter(Spend.ref.in_(list(owner)))
                .group_by(Spend.ref)
                .all()
            )
            for ref, total, est in rows:
                prev_total, prev_est = costs.get(owner[ref], (0.0, False))
                costs[owner[ref]] = (prev_total + float(total or 0.0), prev_est or bool(est))
    # Reference pictures deleted since the job was made (Remix drops them),
    # and what the others are (for ref_intent).
    wanted = {i for j in jobs for i in _ref_ids(j)}
    found = ({a: (kind, atype) for a, kind, atype in db.query(
        models.Asset.id, models.Asset.owner_kind, models.Asset.asset_type).filter(models.Asset.id.in_(wanted))}
             if wanted else {})
    out = []
    for j in jobs:
        o = StudioJobOut.model_validate(j)
        if j.id in costs:
            o.cost_usd, o.cost_is_estimate = costs[j.id]
        ids = _ref_ids(j)
        o.missing_reference_ids = [i for i in ids if i not in found]
        if j.output_kind == "image" and not j.operation:
            o.ref_intent = _ref_intent([found[i] for i in ids if i in found])
        out.append(o)
    return out


def _ref_intent(pictures: list[tuple]) -> Optional[str]:
    """What a picture's reference pictures (owner kind, asset type) are for
    when Sogni picks an editor, as sogni.reference_intent decides from
    pipeline._asset_refs' roles: a Cast character's picture, not its logo,
    keeps a likeness ("identity"); any other picture guides ("guide")."""
    if not pictures:
        return None
    return "identity" if any(kind == "avatar" and atype != "logo" for kind, atype in pictures) else "guide"


def _ref_ids(j: models.AssetGenerationJob) -> list[int]:
    out = []
    for x in j.reference_asset_ids_json or []:
        text = str(x).strip()
        if text.isascii() and text.isdecimal():
            out.append(int(text))
    return out


@router.post("/generate-image", response_model=StudioJobOut, status_code=202, dependencies=[Depends(rate_limit("generation")), Depends(budget_guard)])
def generate_image(body: StudioRequest, db: Session = Depends(get_db)) -> StudioJobOut:
    return _create_jobs(db, body, "image", body.variations)


@router.post("/generate-clip", response_model=StudioJobOut, status_code=202, dependencies=[Depends(rate_limit("generation")), Depends(budget_guard)])
def generate_clip(body: StudioRequest, db: Session = Depends(get_db)) -> StudioJobOut:
    if body.variations > 1:
        # Clips are the expensive output; one per request, never N by accident.
        raise HTTPException(422, "variations apply to images only; make one clip at a time")
    return _create_jobs(db, body, "video_clip", 1)


def _live_job(db: Session, job_id: int) -> Optional[models.AssetGenerationJob]:
    """The job, or None when it doesn't exist or was deleted (tombstoned)."""
    j = db.get(models.AssetGenerationJob, job_id)
    return None if j is None or j.status == STUDIO_DELETED else j


# Statuses a job leaves for good; anything else is still being worked on.
_TERMINAL = ("completed", "saved", "failed", STUDIO_DELETED)


def _id_list(text: str, what: str) -> list[int]:
    """The numbers in "3,1,2", each once."""
    wanted: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not (part.isascii() and part.isdecimal()):
            raise HTTPException(422, f"{what} must be comma-separated numbers")
        wanted.append(int(part))
    wanted = list(dict.fromkeys(wanted))
    if len(wanted) > 200:
        raise HTTPException(422, f"at most 200 {what}")
    return wanted


def _in_order(db: Session, query, sort: str, after_id: Optional[int]):
    """`query` in the order asked for, from the one after `after_id` (which
    may have been deleted since: its row stays). By name: what a tile says,
    its name or else its words or an uploaded video's file name; the ones
    with none of these last. Those that say the same stay together, newest
    first."""
    Job = models.AssetGenerationJob
    if sort == "newest":
        return (query if after_id is None else query.filter(Job.id < after_id)).order_by(Job.id.desc())
    if sort == "oldest":
        return (query if after_id is None else query.filter(Job.id > after_id)).order_by(Job.id)
    says = func.lower(func.trim(case((Job.name != "", Job.name), (Job.prompt != "", Job.prompt),
                                     else_=func.coalesce(Job.options_json["upload"].as_string(), ""))))
    silent = case((says == "", 1), else_=0)
    if after_id is not None:
        last = db.query(silent, says).filter(Job.id == after_id).first()
        if last is None:
            return query.filter(false())
        query = query.filter(or_(silent > last[0], and_(silent == last[0], or_(
            says > last[1], and_(says == last[1], Job.id < after_id)))))
    return query.order_by(silent, says, Job.id.desc())


@router.get("/jobs", response_model=list[StudioJobOut])
def list_jobs(
    q: Optional[str] = None,
    favorite: Optional[bool] = None,
    output_kind: Optional[Literal["image", "video_clip"]] = None,
    owner_kind: Optional[Literal["avatar", "ingredient", "none"]] = None,
    owner_id: Optional[int] = None,
    status: Optional[Literal["completed", "failed", "active"]] = None,
    folder_id: Optional[int] = None,
    unsorted: bool = False,
    for_kind: Optional[Literal["avatar", "ingredient", "none"]] = None,
    for_id: int = 0,
    binned: bool = False,
    limit: int = Query(50, ge=1, le=200),
    before_id: Optional[int] = None,
    sort: Literal["newest", "oldest", "name"] = "newest",
    after_id: Optional[int] = None,
    top: Optional[str] = Query(None, description="comma-separated job ids (max 200) to list before the others"),
    ids: Optional[str] = Query(None, description="comma-separated job ids (max 200); ignores other filters"),
    db: Session = Depends(get_db),
) -> list[StudioJobOut]:
    """Newest first (by id), or in the order `sort` says. Every filter is
    optional and they combine; `before_id` pages back from the last id the
    caller has. In any order, `after_id` is the last result the caller has
    and brings the ones after it. `top`: those of them that match come first,
    newest first, on the first page only (what was just made, say). `ids`
    fetches just those jobs (the page's batched poll), whatever the other
    filters. What is in the bin is only listed with `binned`, and then alone."""
    Job = models.AssetGenerationJob
    # `unsorted`: kept with nobody and in no folder (_unsorted). `for_kind`
    # and `for_id`: kept with them, or saved as one of their Cast pictures.
    if ids is not None:
        wanted = _id_list(ids, "ids")
        if not wanted:
            return []
        rows = (db.query(Job).filter(Job.id.in_(wanted), Job.status != STUDIO_DELETED)
                .order_by(Job.id.desc()).all())
        return _with_costs(db, rows)
    if (owner_kind is None) != (owner_id is None):
        raise HTTPException(422, "owner_kind and owner_id go together")
    query = db.query(Job).filter(Job.status != STUDIO_DELETED,
                                 Job.binned_at.is_not(None) if binned else Job.binned_at.is_(None))
    text = (q or "").strip()
    if text:
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.filter(or_(*(c.ilike(pattern, escape="\\") for c in (Job.name, Job.prompt, Job.label))))
    if favorite:
        query = query.filter(Job.favorite.is_(True))
    if output_kind:
        query = query.filter(Job.output_kind == output_kind)
    if folder_id is not None:
        query = query.filter(Job.folder_id == folder_id)
    if for_kind == NOBODY:
        query = query.filter(*_with_nobody())
    elif for_kind:
        Asset = models.Asset
        theirs = Asset.avatar_id if for_kind == "avatar" else Asset.ingredient_id
        label = Job.for_avatar_id if for_kind == "avatar" else Job.for_ingredient_id
        saved = db.query(Asset.generation_job_id).filter(theirs == for_id, Asset.generation_job_id.is_not(None))
        query = query.filter(or_(label == for_id, Job.id.in_(saved)))
    if unsorted:
        query = query.filter(*_unsorted())
    if owner_kind is not None:
        query = query.filter(Job.owner_kind == owner_kind, Job.owner_id == owner_id)
    if status == "completed":
        query = query.filter(Job.status.in_(("completed", "saved")))
    elif status == "failed":
        query = query.filter(Job.status == "failed")
    elif status == "active":
        query = query.filter(Job.status.notin_(_TERMINAL))
    if before_id is not None:
        query = query.filter(Job.id < before_id)
    first = _id_list(top, "top") if top else []
    if after_id is None and len(first) >= limit:  # a page of only these has no last one to go on from
        raise HTTPException(422, "top must have fewer ids than limit")
    rows = [] if after_id is not None or not first else (
        query.filter(Job.id.in_(first)).order_by(Job.id.desc()).limit(limit).all())
    if first:
        query = query.filter(Job.id.not_in(first))
    if len(rows) < limit:
        rows += _in_order(db, query, sort, after_id).limit(limit - len(rows)).all()
    return _with_costs(db, rows)


@router.get("/jobs/{job_id}", response_model=StudioJobOut)
def get_job(job_id: int, db: Session = Depends(get_db)) -> StudioJobOut:
    j = _live_job(db, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return _with_costs(db, [j])[0]


@router.patch("/jobs/{job_id}", response_model=StudioJobOut)
def update_job(job_id: int, body: StudioJobUpdate, db: Session = Depends(get_db)) -> StudioJobOut:
    j = studio_bin.lock_live(db, [job_id]).get(job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    if body.favorite or body.name:
        j.binned_at = None  # picked out
    if body.favorite is not None:
        j.favorite = body.favorite
    if body.label is not None:
        j.label = body.label
    if body.name is not None:
        j.name = body.name
    db.commit()
    db.refresh(j)
    return _with_costs(db, [j])[0]


@router.get("/jobs/{job_id}/preview")
def preview_job(job_id: int, ext: Optional[Literal["jpg", "png"]] = Query(None, alias="as"),
                thumb: Optional[Literal["s", "m"]] = None, db: Session = Depends(get_db)) -> Response:
    """The result's file as it is stored; `?as=jpg` or `?as=png` converts a
    picture. `?thumb=s` or `m`: a small copy of the picture, or a still
    image of the clip (services/thumbs)."""
    j = _live_job(db, job_id)
    if j is None or not j.result_path or not Path(j.result_path).exists():
        raise HTTPException(404, "result not ready")
    if ext and j.output_kind != "image":
        raise HTTPException(400, "Only pictures can be converted")
    path, mime = Path(j.result_path), media_type_of(j.result_path, j.output_kind)
    clip = j.output_kind != "image"
    db.close()  # a conversion can wait for its turn: not with a connection
    if thumb:
        return thumbs.response(path, thumb, clip=clip, media_type=mime)
    return picture_response(path, mime, ext)


_MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


def media_type_of(path: str, output_kind: str = "image") -> str:
    """From the file's real suffix (providers return PNG, JPEG or WebP)."""
    return _MEDIA_TYPES.get(Path(path).suffix.lower(), "image/png" if output_kind == "image" else "video/mp4")


def _check_asset_type(kind: str, asset_type: Optional[str]) -> None:
    if asset_type is not None and asset_type not in ASSET_TYPES.get(kind, ()):
        raise HTTPException(422, f"asset_type must be one of {', '.join(ASSET_TYPES.get(kind, ()))}")


def _unsavable(j: models.AssetGenerationJob) -> Optional[str]:
    """Why a job's result can't be filed as an asset, or None when it can."""
    if j.output_kind != "image":
        return "only image studio results can be saved as cast assets"
    if j.status not in ("completed", "saved") or not j.result_path or not Path(j.result_path).exists():
        return "studio job is not completed"
    return None


@router.post("/jobs/{job_id}/save", response_model=AssetOut)
def save_job(
    job_id: int,
    asset_type: Optional[str] = None,
    body: Optional[StudioSaveRequest] = Body(None),
    db: Session = Depends(get_db),
) -> models.Asset:
    j = _live_job(db, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    body = body or StudioSaveRequest()
    kind = body.owner_kind or j.owner_kind
    if body.owner_id is not None:
        owner_id = body.owner_id
    elif kind == j.owner_kind:
        owner_id = j.owner_id
    else:
        # An id from the job's own owner means nothing under another kind.
        raise HTTPException(422, "owner_id is required when owner_kind changes")
    if kind == NOBODY:
        raise HTTPException(422, PICK_AN_OWNER)
    # The body wins over the legacy ?asset_type= query param.
    chosen = body.asset_type or asset_type
    _check_asset_type(kind, chosen)
    reason = _unsavable(j)
    if reason:
        raise HTTPException(400, reason)
    if not owner_exists(db, kind, owner_id):
        raise HTTPException(404, "owner not found")
    studio_bin.take_out(db, [j.id])
    try:
        return save_studio_result_as_asset(
            db, j, asset_type=chosen, owner_kind=kind, owner_id=owner_id
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/jobs/bulk-save", response_model=StudioBulkSaveOut)
def bulk_save(body: StudioBulkSave, db: Session = Depends(get_db)) -> StudioBulkSaveOut:
    """File several results to one owner. A job that can't be saved is
    reported in `skipped`; only a bad owner or asset type fails the batch."""
    _check_asset_type(body.owner_kind, body.asset_type)
    if not owner_exists(db, body.owner_kind, body.owner_id):
        raise HTTPException(404, "owner not found")
    saved: list[AssetOut] = []
    skipped: list[StudioSkipped] = []
    for job_id in body.ids:
        j = _live_job(db, job_id)
        reason = "not found" if j is None else _unsavable(j)
        if reason is None:
            try:
                studio_bin.take_out(db, [j.id])
                asset = save_studio_result_as_asset(
                    db, j, asset_type=body.asset_type, owner_kind=body.owner_kind, owner_id=body.owner_id
                )
                saved.append(AssetOut.model_validate(asset))
                continue
            except ValueError as e:
                db.rollback()
                reason = str(e)
        skipped.append(StudioSkipped(id=job_id, reason=reason))
    return StudioBulkSaveOut(saved=saved, skipped=skipped)


def _tombstone(db: Session, j: models.AssetGenerationJob) -> list[str]:
    """Delete one job in the open transaction (the caller commits). Answers
    the files to clean up once committed: stale clip renders, and the job's
    own result (only removed when no asset still uses it)."""
    path = j.result_path
    # Cast pictures saved from it keep their file, and the link to this row
    # (it stays, hidden): the words they were made from are still read when
    # one is changed or animated (picture_change.history).
    # SQLite hands a deleted max id to the next row, so a clip still being
    # rendered for this job would later fill whatever new job took the id.
    # Point it at id 0 (never used) so the completion handlers no-op; the
    # VideoJob stays active so the sweeper still records its provider spend.
    clip_jobs = db.query(models.VideoJob).filter(
        models.VideoJob.purpose == "studio", models.VideoJob.ref_id == j.id
    )
    stale_clips = [v.result_path for v in clip_jobs if v.result_path and v.result_path != path]
    clip_jobs.update({models.VideoJob.ref_id: 0}, synchronize_session="fetch")
    # Tombstone rather than delete: on SQLite a deleted max id is handed to
    # the next job, and an image still being generated for this one would
    # then fill that new job. The row stays (hidden everywhere) so the id is
    # never reused; the worker drops a late result for a deleted job.
    j.status = STUDIO_DELETED
    j.result_path = ""
    j.result_asset_id = None
    return stale_clips + ([path] if path else [])


def _remove_files(db: Session, paths: list[str]) -> None:
    """After the commit: unlink each file no asset points at, a recently
    deleted one included (assets saved before saves made copies point at
    the job's own file)."""
    for p in paths:
        if db.query(models.Asset).filter(models.Asset.file_path == p).first() or cast_bin.holds(db, p):
            continue
        drop_reference_copy(Path(p))
        thumbs.delete(Path(p))


@router.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: int, db: Session = Depends(get_db)) -> None:
    j = _live_job(db, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    files = _tombstone(db, j)
    db.commit()
    _remove_files(db, files)


@router.post("/jobs/{job_id}/cancel", response_model=StudioJobOut)
def cancel_job(job_id: int, db: Session = Depends(get_db)) -> StudioJobOut:
    """Stop waiting for a running job: it is marked failed ("Cancelled").
    There is no provider cancel, so a clip already sent may still finish
    and be billed; its video job stays tracked so that spend is recorded.
    A job that already finished is answered unchanged."""
    from ..services import events
    from ..services.pipeline import STUDIO_RUNNING

    j = _live_job(db, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    done = db.query(models.AssetGenerationJob).filter(
        models.AssetGenerationJob.id == job_id,
        models.AssetGenerationJob.status.in_(STUDIO_RUNNING),
    ).update({"status": "failed", "error": "Cancelled"}, synchronize_session=False)
    if done:
        db.refresh(j)
        events.studio_event(db, j, "cancelled")
    db.commit()
    db.refresh(j)
    return _with_costs(db, [j])[0]


@router.post("/jobs/bulk-delete", response_model=StudioBulkDeleteOut)
def bulk_delete(body: StudioBulkDelete, db: Session = Depends(get_db)) -> StudioBulkDeleteOut:
    """Delete for good. With `unfinished`, only what is still being made (or
    in the bin already): what has finished in the meantime goes in the bin,
    decided here so that none can finish in between."""
    binned: set[int] = set()
    if body.unfinished:
        studio_bin.lock_live(db, body.ids)  # PostgreSQL holds the rows from here, SQLite from the update
        binned = _set_binned(db, True, [models.AssetGenerationJob.id.in_(body.ids)])
        db.expire_all()  # read as they are now, not as before the wait
    deleted: list[int] = []
    missing: list[int] = []
    files: list[str] = []
    for job_id in body.ids:
        if job_id in binned:
            continue
        j = _live_job(db, job_id)
        if j is None:
            missing.append(job_id)
            continue
        files += _tombstone(db, j)
        deleted.append(job_id)
    db.commit()
    _remove_files(db, files)
    return StudioBulkDeleteOut(deleted=deleted, missing=missing, binned=[i for i in body.ids if i in binned])


# ---------- folders ----------


def _with_nobody() -> tuple:
    Job = models.AssetGenerationJob
    return Job.for_avatar_id.is_(None), Job.for_ingredient_id.is_(None)


def _unsorted() -> tuple:
    """Results waiting to be sorted: kept with nobody and in no folder. A
    failed one has nothing to sort."""
    Job = models.AssetGenerationJob
    return Job.folder_id.is_(None), *_with_nobody(), Job.status != "failed"


def _folder_name(db: Session, name: str, but: Optional[int] = None) -> str:
    """`name`, when no other folder has it (whatever the capitals)."""
    if any(f.id != but and f.name.casefold() == name.casefold() for f in db.query(models.StudioFolder)):
        raise HTTPException(409, f"You already have a folder called {name}")
    return name


def _folder(db: Session, folder_id: int) -> models.StudioFolder:
    folder = db.get(models.StudioFolder, folder_id)
    if folder is None:
        raise HTTPException(404, FOLDER_GONE)
    return folder


@router.get("/folders", response_model=StudioFoldersOut)
def list_folders(db: Session = Depends(get_db)) -> StudioFoldersOut:
    """Every folder by name with how many results it holds, and the counts
    of everything and of what is waiting to be sorted."""
    Job = models.AssetGenerationJob
    live = db.query(Job.folder_id, func.count(Job.id)).filter(Job.status != STUDIO_DELETED, Job.binned_at.is_(None))
    counts = dict(live.group_by(Job.folder_id).all())
    folders = sorted(db.query(models.StudioFolder).all(), key=lambda f: (f.name.casefold(), f.id))
    unsorted = (db.query(func.count(Job.id))
                .filter(Job.status != STUDIO_DELETED, Job.binned_at.is_(None), *_unsorted()).scalar())
    binned = db.query(func.count(Job.id)).filter(Job.status != STUDIO_DELETED, Job.binned_at.is_not(None)).scalar()
    return StudioFoldersOut(folders=[StudioFolderOut(id=f.id, name=f.name, count=counts.get(f.id, 0)) for f in folders],
                            everything=sum(counts.values()), unsorted=unsorted or 0, binned=binned or 0,
                            bin_days=studio_bin.BIN_DAYS)


@router.post("/folders", response_model=StudioFolderOut, status_code=201)
def create_folder(body: StudioFolderIn, db: Session = Depends(get_db)) -> StudioFolderOut:
    folder = models.StudioFolder(name=_folder_name(db, body.name))
    db.add(folder)
    db.commit()
    return StudioFolderOut(id=folder.id, name=folder.name)


@router.patch("/folders/{folder_id}", response_model=StudioFolderOut)
def rename_folder(folder_id: int, body: StudioFolderIn, db: Session = Depends(get_db)) -> StudioFolderOut:
    folder = _folder(db, folder_id)
    folder.name = _folder_name(db, body.name, folder_id)
    db.commit()
    Job = models.AssetGenerationJob
    count = (db.query(func.count(Job.id))
             .filter(Job.folder_id == folder_id, Job.status != STUDIO_DELETED, Job.binned_at.is_(None)).scalar())
    return StudioFolderOut(id=folder.id, name=folder.name, count=count or 0)


def _move(db: Session, which, **place) -> None:  # noqa: ANN001 — a filter
    """Set where results are (folder_id, for_avatar_id, for_ingredient_id).
    `updated_at` is kept: the sweepers read it as activity."""
    Job = models.AssetGenerationJob
    db.query(Job).filter(which).update({**place, "updated_at": Job.updated_at}, synchronize_session=False)


@router.delete("/folders/{folder_id}", status_code=204)
def delete_folder(folder_id: int, db: Session = Depends(get_db)) -> None:
    """The folder only: its results stay in Studio, in no folder."""
    folder = _folder(db, folder_id)
    Job = models.AssetGenerationJob
    _move(db, Job.folder_id == folder_id, folder_id=None)
    db.delete(folder)
    db.commit()


@router.post("/jobs/bulk-move", response_model=StudioBulkMoveOut)
def bulk_move(body: StudioBulkMove, db: Session = Depends(get_db)) -> StudioBulkMoveOut:
    """Put results in a folder, or (null) take them out of theirs. Answers
    the folder each was in. Who a result is for doesn't change."""
    _check_folder(db, body.folder_id)
    Job = models.AssetGenerationJob
    was = {i: j.folder_id for i, j in studio_bin.lock_live(db, body.ids).items()}
    _move(db, Job.id.in_(list(was)), folder_id=body.folder_id)
    if body.folder_id is not None:
        studio_bin.take_out(db, was)
    db.commit()
    return StudioBulkMoveOut(moved=[StudioMoved(id=i, from_folder_id=was[i]) for i in body.ids if i in was],
                             missing=[i for i in body.ids if i not in was])


def _set_binned(db: Session, binned: bool, which: list) -> set[int]:
    """Put the finished ones among `which` in the bin, or take them out (the
    caller commits). Answers the ones it moved."""
    Job = models.AssetGenerationJob
    return set(db.execute(
        update(Job).where(*which, Job.status.in_(("completed", "saved", "failed")),
                          Job.binned_at.is_(None) if binned else Job.binned_at.is_not(None))
        .values(binned_at=datetime.utcnow() if binned else None, updated_at=Job.updated_at)
        .returning(Job.id), execution_options={"synchronize_session": False}).scalars())


@router.post("/jobs/bulk-bin", response_model=StudioBulkBinOut)
def bulk_bin(body: StudioBulkBin, db: Session = Depends(get_db)) -> StudioBulkBinOut:
    """Put finished results in the bin, or take them out. Nothing is deleted
    until purge_bin does, BIN_DAYS later; a project that uses one keeps
    working. One still being made can't go in, nor one that is starred or
    has a name: its owner picked it out. With `chosen` (Delete was pressed on
    these themselves) those go in as well. `keep`: the version these are put
    aside for. It is out of the bin afterwards, and nothing moves when it
    was deleted, so that one is always left."""
    Job = models.AssetGenerationJob
    live = studio_bin.lock_live(db, [*body.ids, *([body.keep] if body.keep else [])])
    if body.keep:
        if body.keep not in live or live[body.keep].status not in ("completed", "saved"):
            raise HTTPException(409, "The one to keep was deleted, so nothing was put in the bin")
        studio_bin.take_out(db, [body.keep])
    which = [Job.id.in_(body.ids)]
    if body.binned and not body.chosen:
        which += [Job.favorite.is_(False), Job.name == ""]
    changed = _set_binned(db, body.binned, which)
    db.commit()
    return StudioBulkBinOut(changed=[i for i in body.ids if i in changed],
                            missing=[i for i in body.ids if i not in changed])


_PURGE_BATCH, _PURGE_MOST = 20, 500


def purge_bin(db: Session, now: Optional[datetime] = None) -> int:
    """Delete what has been in the bin for BIN_DAYS (the sweeper's daily
    step), a few at a time. What a storyboard shot starts from or a story
    shows stays while it does, and its days only run after that; so does
    one that has a star or a name. As with Delete, something that was made
    from a deleted picture can't be run again."""
    studio_bin.restart(db, sorted({*studio_bin.in_use(db), *studio_bin.picked(db)}), now)
    db.commit()
    return _delete_batches(db, lambda: studio_bin.due(db, now, _PURGE_BATCH))[0]


def _delete_batches(db: Session, following: Callable[[], list[models.AssetGenerationJob]]) -> tuple[int, bool]:
    """Delete what `following` answers, batch after batch: how many, and
    whether it stopped at _PURGE_MOST with more to come."""
    gone = 0
    while gone < _PURGE_MOST:
        batch = following()
        files = [f for j in batch for f in _tombstone(db, j)]
        db.commit()
        _remove_files(db, files)
        gone += len(batch)
        if len(batch) < _PURGE_BATCH:
            return gone, False
    return gone, True


@router.get("/bin", response_model=StudioBinOut)
def bin_now(db: Session = Depends(get_db)) -> StudioBinOut:
    now = datetime.utcnow()
    Job = models.AssetGenerationJob
    inside = {i for (i,) in db.query(Job.id).filter(Job.status != STUDIO_DELETED, Job.binned_at <= now)}
    used = inside & set(studio_bin.in_use(db))
    return StudioBinOut(count=len(inside), in_use=len(used),
                        picked=len(inside & set(studio_bin.picked(db)) - used), until=now)


@router.post("/bin/empty", response_model=StudioEmptyBinOut)
def empty_bin(until: datetime, db: Session = Depends(get_db)) -> StudioEmptyBinOut:
    """Delete what went in the bin up to `until` (from `bin_now`, which the
    question to the owner was about), the starred and named included. What a
    storyboard shot starts from or a story shows stays; so does what goes in
    later. A big bin takes several requests, all with the same `until`."""
    if until.tzinfo:
        until = until.astimezone(timezone.utc).replace(tzinfo=None)
    until = min(until, datetime.utcnow())
    deleted, more = _delete_batches(db, lambda: studio_bin.put_in_by(db, until, _PURGE_BATCH))
    return StudioEmptyBinOut(deleted=deleted, in_use=len(studio_bin.in_use(db)), more=more)


@router.post("/jobs/bulk-assign", response_model=StudioBulkAssignOut)
def bulk_assign(body: StudioBulkAssign, db: Session = Depends(get_db)) -> StudioBulkAssignOut:
    """Keep results with a character or scene, or with nobody. Only a label:
    it adds no picture to Cast, and who a result was made under (what the
    content filter reads) stays. Answers who each was kept with."""
    if not owner_exists(db, body.for_kind, body.for_id):
        raise HTTPException(404, "They were deleted from Cast")
    Job = models.AssetGenerationJob
    was = {i: (j.for_avatar_id, j.for_ingredient_id) for i, j in studio_bin.lock_live(db, body.ids).items()}
    _move(db, Job.id.in_(list(was)), **kept_with(body.for_kind, body.for_id))
    if body.for_kind != NOBODY:
        studio_bin.take_out(db, was)
    db.commit()

    def out(i: int) -> StudioAssigned:
        avatar, ingredient = was[i]
        kind = "avatar" if avatar else "ingredient" if ingredient else NOBODY
        return StudioAssigned(id=i, from_kind=kind, from_id=avatar or ingredient or 0)

    return StudioBulkAssignOut(assigned=[out(i) for i in body.ids if i in was],
                               missing=[i for i in body.ids if i not in was])


@router.get("/guessed", response_model=StudioGuessedOut)
def list_guessed(db: Session = Depends(get_db)) -> StudioGuessedOut:
    """The results Studio once filed under a character or scene on its own
    (services/studio_guesses.py), newest first, to offer to take them off."""
    from ..services.studio_guesses import guessed_ids

    return StudioGuessedOut(ids=guessed_ids(db))


@router.post("/jobs/bulk-favorite", response_model=StudioBulkFavoriteOut)
def bulk_favorite(body: StudioBulkFavorite, db: Session = Depends(get_db)) -> StudioBulkFavoriteOut:
    updated: list[int] = []
    missing: list[int] = []
    live = studio_bin.lock_live(db, body.ids)
    for job_id in body.ids:
        j = live.get(job_id)
        if j is None:
            missing.append(job_id)
            continue
        if body.favorite:
            j.binned_at = None  # picked out
        j.favorite = body.favorite
        updated.append(job_id)
    db.commit()
    return StudioBulkFavoriteOut(updated=updated, missing=missing)


def _beside(db: Session, made: StudioJobOut, src: models.AssetGenerationJob) -> StudioJobOut:
    """A retry goes where the result it runs again is (folder, and who it
    is kept with), which may have moved since from what that was made from."""
    place = beside(src)
    if any(getattr(made, k) != v for k, v in place.items()):
        _move(db, models.AssetGenerationJob.id == made.id, **place)
        db.commit()
        for k, v in place.items():
            setattr(made, k, v)
    return made


@router.post("/jobs/{job_id}/retry", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def retry_job(job_id: int, response: Response, body: Optional[StudioRetryRequest] = Body(None),
              db: Session = Depends(get_db)) -> StudioJobOut:
    """Run a job again as a new job (failed or completed alike), with any
    of model, prompt, avoid text, aspect and (a clip's) sound changed."""
    src = _live_job(db, job_id)
    if src is None:
        raise HTTPException(404, "job not found")
    body = body or StudioRetryRequest()
    if not owner_exists(db, src.owner_kind, src.owner_id):
        raise HTTPException(404, "owner not found")
    if src.operation == "extract_frame":
        # Grabs the same frame of the same clip again (free, no model).
        if src.source_job_id is None:
            raise HTTPException(409, "The uploaded video isn't kept; upload it again to save another frame")
        from ..services import video_ops

        return _beside(db, _frame_from_clip(db, src.source_job_id, video_ops.at_of(src), response), src)
    if src.operation == "upload_video":
        raise HTTPException(409, "An uploaded video can't be made again; upload it again")
    if src.operation == "upload_image":
        raise HTTPException(409, "An uploaded photo can't be made again; upload it again")
    if src.operation == "join_clips":
        # Joins the same clips again, the same way (free, no model).
        from ..services import video_ops

        ids, transition, crossfade = video_ops.join_options(src)
        try:
            return _beside(db, _join(db, ids, transition, crossfade, response, replaces=src), src)
        except HTTPException as e:
            if e.status_code == 404:
                # A clip it joined was deleted since: it can't be made again.
                raise HTTPException(409, f"{e.detail}, so these clips can't be joined again") from e
            raise
    if src.operation == "edit":
        # Changes the same picture again, with the same sentence unless the
        # body has another; a model given replaces it.
        if src.source_job_id is None and src.source_asset_id is None:
            raise HTTPException(404, "The original picture was deleted")
        return _beside(db, _queue_change(db, body.prompt if body.prompt is not None else src.prompt,
                                         body.model or src.provider_model or None,
                                         source_job_id=src.source_job_id, source_asset_id=src.source_asset_id), src)
    if src.operation:
        # Runs the same operation again on the same picture (the prompt,
        # avoid text and aspect don't apply); a model given replaces it.
        from ..services import image_ops

        if src.source_job_id is None and src.source_asset_id is None:
            raise HTTPException(404, "The original picture was deleted")
        return _beside(db, _queue_operation(db, src.operation, body.model or src.provider_model or None,
                                            image_ops.factor_of(src), source_job_id=src.source_job_id,
                                            source_asset_id=src.source_asset_id, label=src.label or None), src)
    from ..services import video_ops

    budget_guard()
    model = body.model or src.provider_model or ""
    provider_gate.require_model("image" if src.output_kind == "image" else "video", model or None, db)
    _check_first_frame(db, src.output_kind, model or None, src.first_frame_job_id, src.first_frame_asset_id)
    job = models.AssetGenerationJob(
        owner_kind=src.owner_kind,
        owner_id=src.owner_id,
        output_kind=src.output_kind,
        duration_seconds=src.duration_seconds,
        prompt=body.prompt if body.prompt is not None else src.prompt,
        negative_prompt=body.negative_prompt if body.negative_prompt is not None else (src.negative_prompt or ""),
        reference_asset_ids_json=list(src.reference_asset_ids_json or []),
        aspect_ratio=body.aspect_ratio or src.aspect_ratio or "",
        label=src.label or "",
        provider_model=model,
        first_frame_job_id=src.first_frame_job_id,
        first_frame_asset_id=src.first_frame_asset_id,
        **beside(src),
        # A clip asks for sound as the one it remakes did, unless the body
        # says. A continuation run again stays one (and joins with its
        # original once finished, when it was asked to).
        options_json=(options_with_audio(video_ops.continuation_of(src),
                                         studio_clip_audio(src) if body.audio is None else body.audio)
                      if src.output_kind == "video_clip" else None),
        status="pending",
    )
    _check_safety(job.prompt, job.negative_prompt, job.output_kind)
    if job.output_kind == "video_clip":
        _check_start_picture(db, job, job.provider_model)
    _enqueue_jobs(db, [job])
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


# ---------- character sheet ----------

# An avatar's own pictures that show the character best, in this order.
_SHEET_REF_TYPES = ("hero", "reference_sheet", "expression_sheet", "outfit_sheet", "lifestyle", "other")
_SHEET_MAX_REFS = 4


def _sheet_references(db: Session, avatar_id: int) -> list[int]:
    """Up to four of the avatar's image assets: hero and reference sheets
    first, then the other picture types (never the logo), newest first."""
    assets = (
        db.query(models.Asset)
        .filter(models.Asset.avatar_id == avatar_id, models.Asset.mime_type.like("image/%"),
                models.Asset.asset_type.in_(_SHEET_REF_TYPES))
        .order_by(models.Asset.created_at.desc(), models.Asset.id.desc())
        .all()
    )
    assets.sort(key=lambda a: _SHEET_REF_TYPES.index(a.asset_type))  # stable: newest first per type
    return [a.id for a in assets[:_SHEET_MAX_REFS]]


def _checked_sheet_references(db: Session, avatar: models.Avatar, ids: list[int]) -> list[int]:
    """The caller's own reference list, held to the same rules as the
    default pick: each id is a picture of this avatar, never its logo."""
    found = {a.id: a for a in db.query(models.Asset).filter(models.Asset.id.in_(ids)).all()}
    for i in ids:
        a = found.get(i)
        if a is None:
            raise HTTPException(422, f"reference picture {i} not found")
        if not (a.mime_type or "").startswith("image/"):
            raise HTTPException(422, f"reference {i} is not a picture")
        if a.avatar_id != avatar.id:
            raise HTTPException(422, f"reference picture {i} is not a picture of {avatar.name}")
        if a.asset_type == "logo":
            raise HTTPException(422, f"reference {i} is a logo, not a picture of {avatar.name}")
    return list(dict.fromkeys(ids))


def _sheet_prompt(avatar: models.Avatar, view: str, style: str) -> str:
    _label, _aspect, shot = CHARACTER_SHEET_VIEWS[view]
    parts = [
        f"Character reference picture of {avatar.name}: {shot}.",
        "The same person as in the reference pictures: same face, hair, body and outfit.",
    ]
    look = " ".join(x.strip() for x in (avatar.visual_identity, avatar.description) if x and x.strip())
    if look:
        parts.append(look if look.endswith(".") else look + ".")
    style = style.strip()
    if "background" not in style.lower():
        # One backdrop for every view, so the sheet reads as a set.
        parts.append("Plain, evenly lit light grey background, the same in every picture.")
    if style:
        parts.append(style if style.endswith(".") else style + ".")
    return " ".join(parts)


@router.get("/character-sheet/views", response_model=list[CharacterSheetView])
def character_sheet_views() -> list[CharacterSheetView]:
    return [CharacterSheetView(id=k, label=label, aspect_ratio=aspect)
            for k, (label, aspect, _shot) in CHARACTER_SHEET_VIEWS.items()]


@router.post("/character-sheet", response_model=CharacterSheetOut, status_code=202,
             dependencies=[Depends(rate_limit("generation")), Depends(budget_guard)])
def character_sheet(body: CharacterSheetRequest, db: Session = Depends(get_db)) -> CharacterSheetOut:
    """One image job per view of a Cast member, all from the same
    references, each labelled with its view."""
    avatar = db.get(models.Avatar, body.avatar_id)
    if avatar is None:
        raise HTTPException(404, "owner not found")
    if body.reference_asset_ids:
        refs = _checked_sheet_references(db, avatar, list(body.reference_asset_ids))
    else:
        refs = _sheet_references(db, avatar.id)
    if not refs:
        raise HTTPException(422, f"add a picture of {avatar.name} first")
    _check_folder(db, body.folder_id)
    provider_gate.require_model("image", body.model or None, db)
    for view in body.views:
        _check_safety(_sheet_prompt(avatar, view, body.style), body.negative_prompt, "image")
    jobs = _enqueue_jobs(db, [
        models.AssetGenerationJob(
            owner_kind="avatar",
            owner_id=avatar.id,
            output_kind="image",
            prompt=_sheet_prompt(avatar, view, body.style),
            negative_prompt=body.negative_prompt,
            reference_asset_ids_json=refs,
            aspect_ratio=CHARACTER_SHEET_VIEWS[view][1],
            label=CHARACTER_SHEET_VIEWS[view][0],
            provider_model=body.model or "",
            folder_id=body.folder_id,
            **kept_with("avatar", avatar.id),
            status="pending",
        )
        for view in body.views
    ])
    return CharacterSheetOut(batch_ids=[j.id for j in jobs], jobs=_with_costs(db, jobs))


# ---------- picture operations: remove background, upscale ----------


def _queue_operation(db: Session, op: str, model: Optional[str], factor: int, *,
                     source_job_id: Optional[int] = None, source_asset_id: Optional[int] = None,
                     label: Optional[str] = None) -> StudioJobOut:
    """Check and queue one operation job; it lands in Studio as a new
    pending tile owned by the source's owner."""
    from ..services import image_ops

    try:
        job = image_ops.new_job(db, op, model, factor, source_job_id=source_job_id,
                                source_asset_id=source_asset_id, label=label)
    except image_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    if not owner_exists(db, job.owner_kind, job.owner_id):
        raise HTTPException(404, "owner not found")
    # The free upscale costs nothing, so the monthly cap doesn't stop it (the
    # rate limit still applies: it uses this machine's CPU).
    if not (job.provider_model or "").startswith(LOCAL_PREFIX):
        budget_guard()
    _enqueue_jobs(db, [job])
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


@router.post("/jobs/{job_id}/remove-background", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def remove_background_job(job_id: int, body: Optional[StudioRemoveBackgroundRequest] = Body(None),
                          db: Session = Depends(get_db)) -> StudioJobOut:
    """A new job: this finished Studio picture with its background removed
    (transparent PNG)."""
    body = body or StudioRemoveBackgroundRequest()
    return _queue_operation(db, "remove_background", body.model or None, 1, source_job_id=job_id)


@router.post("/jobs/{job_id}/upscale", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def upscale_job(job_id: int, body: Optional[StudioUpscaleRequest] = Body(None),
                db: Session = Depends(get_db)) -> StudioJobOut:
    """A new job: this finished Studio picture ×2 or ×4 larger."""
    body = body or StudioUpscaleRequest()
    return _queue_operation(db, "upscale", body.model or None, body.factor, source_job_id=job_id)


@router.post("/assets/{asset_id}/remove-background", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def remove_background_asset(asset_id: int, body: Optional[StudioRemoveBackgroundRequest] = Body(None),
                            db: Session = Depends(get_db)) -> StudioJobOut:
    """A Cast (or ingredient) picture with its background removed; the
    result is a Studio job owned by that cast member."""
    body = body or StudioRemoveBackgroundRequest()
    return _queue_operation(db, "remove_background", body.model or None, 1, source_asset_id=asset_id)


@router.post("/assets/{asset_id}/upscale", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def upscale_asset(asset_id: int, body: Optional[StudioUpscaleRequest] = Body(None),
                  db: Session = Depends(get_db)) -> StudioJobOut:
    """A Cast (or ingredient) picture ×2 or ×4 larger, as a Studio job."""
    body = body or StudioUpscaleRequest()
    return _queue_operation(db, "upscale", body.model or None, body.factor, source_asset_id=asset_id)


def _queue_change(db: Session, prompt: str, model: Optional[str], *, source_job_id: Optional[int] = None,
                  source_asset_id: Optional[int] = None) -> StudioJobOut:
    """Check and queue one "Change this" job: a new picture made from the
    source and the sentence, beside the source."""
    from ..services import image_ops, picture_change
    from ..services.safety import UnsafeScriptError

    try:
        job = picture_change.new_job(db, prompt, model, source_job_id=source_job_id, source_asset_id=source_asset_id)
    except image_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    if not owner_exists(db, job.owner_kind, job.owner_id):
        raise HTTPException(404, "owner not found")
    budget_guard()  # before the check, which costs a little
    # The sentence, and the whole request (the words the picture was made
    # from, then the sentence): as the worker checks them, so its checks are
    # cache hits.
    _check_safety(job.prompt, "", "image", avoid_defaults=False)
    try:
        picture_change.check_request(db, job, kind="image")
    except UnsafeScriptError as e:
        raise HTTPException(422, str(e)) from None
    _enqueue_jobs(db, [job])
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


@router.post("/jobs/{job_id}/change", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def change_job(job_id: int, body: StudioChangeRequest, db: Session = Depends(get_db)) -> StudioJobOut:
    """A new job: this finished Studio picture, changed as `prompt` says."""
    return _queue_change(db, body.prompt, body.model or None, source_job_id=job_id)


@router.post("/assets/{asset_id}/change", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def change_asset(asset_id: int, body: StudioChangeRequest, db: Session = Depends(get_db)) -> StudioJobOut:
    """A Cast (or ingredient) picture, changed as `prompt` says; the result
    is a Studio job owned by that cast member."""
    return _queue_change(db, body.prompt, body.model or None, source_asset_id=asset_id)


@router.get("/operations/estimate", response_model=ImageOpEstimateOut)
def operation_estimate(
    op: Literal["remove_background", "upscale"],
    model: Optional[str] = Query(None, max_length=300),
    factor: int = Query(2, description="2 or 4 (upscale only)"),
    source_job_id: Optional[int] = None,
    source_asset_id: Optional[int] = None,
    db: Session = Depends(get_db),
) -> ImageOpEstimateOut:
    """Rough cost and output size of a run, before it runs (nothing is
    queued or billed). Without a source the price is for a 1 MP picture."""
    from ..services import image_ops

    if source_job_id is not None and source_asset_id is not None:
        raise HTTPException(422, "Pick one picture, not two")
    try:
        return ImageOpEstimateOut(**image_ops.estimate(
            db, op, model or None, int(factor), source_job_id=source_job_id, source_asset_id=source_asset_id))
    except image_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e


@router.get("/operations/models", response_model=list[ImageOpModelOut])
def operation_models(op: Literal["remove_background", "upscale"]) -> list[ImageOpModelOut]:
    """The models offered for an operation, each with its price in plain
    words (Try another model, the Upscale dialog)."""
    from ..services import image_ops

    return [ImageOpModelOut(**m) for m in image_ops.models_for(op)]


# ---------- save a frame of a video as a picture ----------


def _frame_from_clip(db: Session, job_id: int, at, response: Response) -> StudioJobOut:
    """A new Studio picture: the frame of a finished Studio clip at `at`.
    Grabbed here and finished before answering (ffmpeg is in the API
    image), else queued for the worker (202). Free: no model, no spend, no
    budget cap. No new safety check, except for a clip with pictures of an
    uploaded video (video_ops.checked_grab): that check is a vision call
    costing a fraction of a cent, so it is refused past the budget's hard
    stop, before anything is read."""
    from ..services import video_ops

    try:
        src = video_ops.source_clip(db, job_id)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    if not owner_exists(db, src.owner_kind, src.owner_id):
        raise HTTPException(404, "owner not found")
    if video_ops.has_upload(db, src):
        budget_guard()
    if not video_ops.ffmpeg_here():
        job = video_ops.new_clip_job(db, src, at)
        _enqueue_jobs(db, [job])
        response.status_code = 202
    else:
        job = _grab_now(db, src, at)
        response.status_code = 201
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


def _grab_now(db: Session, src: models.AssetGenerationJob, at) -> models.AssetGenerationJob:
    """The frame of `src` at `at`, grabbed here and stored as a finished
    Studio picture (ffmpeg must be here)."""
    from ..services import video_ops
    from ..services.renderer import FFmpegTimeout

    try:
        data, seconds = video_ops.checked_grab(db, src, at)
    except FFmpegTimeout as e:
        raise HTTPException(504, video_ops.CLIP_TOO_SLOW) from e
    except RuntimeError as e:
        raise HTTPException(422, "Couldn't read a frame from that clip") from e
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    job = video_ops.new_clip_job(db, src, at, seconds=seconds)
    job.status = "submitted"
    db.add(job)
    db.commit()
    db.refresh(job)
    return video_ops.finish(db, job, data, seconds)


@router.post("/jobs/{job_id}/frame-to-picture", response_model=StudioJobOut, status_code=201,
             dependencies=[Depends(rate_limit("generation"))])
def frame_to_picture(job_id: int, response: Response, body: Optional[StudioFrameRequest] = Body(None),
                     db: Session = Depends(get_db)) -> StudioJobOut:
    """Save a frame of a finished Studio clip ("first", "last" or a time in
    seconds) as a new Studio picture owned by the clip's owner (free)."""
    from ..services import video_ops

    body = body or StudioFrameRequest()
    try:
        at = video_ops.parse_at(body.at)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    return _frame_from_clip(db, job_id, at, response)


@router.post("/frame-from-video", response_model=StudioJobOut, status_code=201,
             dependencies=[Depends(rate_limit("generation"))])
def frame_from_video(
    file: UploadFile = File(...),
    owner_kind: Literal["avatar", "ingredient", "none"] = Form(...),
    owner_id: int = Form(0),
    folder_id: Optional[int] = Form(None),
    at: str = Form("first", max_length=20),
    db: Session = Depends(get_db),
) -> StudioJobOut:
    """Save a frame of a video uploaded from this device ("first", "last" or
    a time in seconds) as a new Studio picture owned by `owner`. The video
    isn't kept. The frame comes from outside the app, so the picture
    safety check runs on it before it is stored (a vision call that costs
    a fraction of a cent: refused past the budget's hard stop, before
    anything is read), and refuses it when it can't run (see
    services/video_ops.py)."""
    from ..config import get_settings
    from ..services import video_ops

    budget_guard()
    if not owner_exists(db, owner_kind, owner_id):
        raise HTTPException(404, "owner not found")
    _check_folder(db, folder_id)
    if not video_ops.looks_like_video(file.content_type or "", file.filename or ""):
        raise HTTPException(422, video_ops.NOT_A_VIDEO)
    try:
        job = video_ops.frame_from_upload(
            db, owner_kind=owner_kind, owner_id=owner_id, file=file.file, filename=file.filename or "",
            at=video_ops.parse_at(at), limit=get_settings().max_upload_bytes, folder_id=folder_id)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


# ---------- join clips ----------


def _join(db: Session, job_ids: list[int], transition: str, crossfade: float, response: Response, *,
          replaces: Optional[models.AssetGenerationJob] = None) -> StudioJobOut:
    """Check the clips and queue one job that joins them (202): a new
    Studio clip owned by the first clip's owner. Free: no model, no spend,
    no budget cap, but at most JOIN_MAX_RUNNING at once (429). No new
    safety check: see services/video_ops.py. `replaces`: the failed join
    this one retries; a continuation's auto-join stays linked to it."""
    from ..services import video_ops

    try:
        sources = video_ops.join_sources(db, job_ids)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    first = sources[0]
    if not owner_exists(db, first.owner_kind, first.owner_id):
        raise HTTPException(404, "owner not found")
    busy = HTTPException(429, f"{video_ops.JOIN_MAX_RUNNING} joins are already running; "
                              "try again when one has finished")
    if video_ops.join_busy(db):
        raise busy
    job = video_ops.new_join_job(sources, transition, crossfade)
    # Stored first, then all the joins holding a place counted again (this
    # one among them): of requests that passed the check above together,
    # any that sees the cap passed is removed before it is ever queued.
    # Counting every join, not only those with a lower id (on Postgres ids
    # aren't handed out in commit order), two racing requests may both be
    # refused; never both queued past the cap.
    db.add(job)
    db.commit()
    if video_ops.joins_running(db) > video_ops.JOIN_MAX_RUNNING:
        db.delete(job)
        db.commit()
        raise busy
    if replaces is not None:
        # Committed with the queueing below.
        video_ops.relink_auto_join(db, replaces, job)
    _enqueue_jobs(db, [job])
    db.refresh(job)
    response.status_code = 202
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


@router.post("/join-clips", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation"))])
def join_clips(body: StudioJoinRequest, response: Response, db: Session = Depends(get_db)) -> StudioJobOut:
    """One new Studio clip that plays 2 to 12 finished Studio clips back to
    back, in the order given (a clip may repeat), with a cut or a short
    dissolve between them. Free (made here by ffmpeg)."""
    from ..services import video_ops

    try:
        crossfade = video_ops.parse_crossfade(body.transition, body.crossfade)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    return _join(db, list(body.job_ids), body.transition, crossfade, response)


# ---------- continue a clip ----------


def _continue_model(db: Session, src: models.AssetGenerationJob) -> str:
    """The model a continuation of `src` uses when none is picked: the model
    of the clip it follows on from when that one can start from a picture
    and its provider is on, else the default video model when it can; ""
    when neither can start from a picture. (A default whose provider is off
    is still answered, so the request gets the plain "switched off" 409.)"""
    from ..providers import video_capabilities
    from ..services import video_ops
    from ..services.provider_keys import ProviderUnavailable

    def first_frame(model: str) -> bool:
        try:
            return bool(video_capabilities(_video_model(db, model)).first_frame)
        except Exception:  # noqa: BLE001 — an old or unknown model: not usable
            return False

    def gate_open(model: str) -> bool:
        try:
            provider_gate.require_model("video", model, db)
        except ProviderUnavailable:
            return False
        return True

    origin = video_ops.continue_origin(db, src)
    own = (origin.provider_model if origin is not None else "") or ""
    if own and not own.startswith(LOCAL_PREFIX) and first_frame(own) and gate_open(own):
        return own
    default = _video_model(db, None)
    return default if first_frame(default) else ""


def _continue_source(db: Session, job_id: int) -> models.AssetGenerationJob:
    from ..services import video_ops

    try:
        src = video_ops.source_clip(db, job_id)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    if not owner_exists(db, src.owner_kind, src.owner_id):
        raise HTTPException(404, "owner not found")
    return src


@router.get("/jobs/{job_id}/continue", response_model=StudioContinueInfo)
def continue_info(job_id: int, db: Session = Depends(get_db)) -> StudioContinueInfo:
    """What "Continue this clip" starts from (nothing is made)."""
    from ..services import video_ops

    src = _continue_source(db, job_id)
    origin = video_ops.continue_origin(db, src)
    return StudioContinueInfo(
        prompt=video_ops.continue_prompt(db, src),
        negative_prompt=(origin.negative_prompt or "") if origin is not None else "",
        aspect_ratio=video_ops.continue_aspect(src),
        model=_continue_model(db, src),
        duration_seconds=float(origin.duration_seconds or 5.0) if origin is not None else 5.0,
        audio=video_ops.continue_audio(db, src),
    )


@router.post("/jobs/{job_id}/continue", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation")), Depends(budget_guard)])
def continue_clip(job_id: int, body: StudioContinueRequest, db: Session = Depends(get_db)) -> StudioJobOut:
    """A new clip that carries on from this finished Studio clip (generated,
    joined, continued or uploaded): its last frame is saved as a Studio
    picture and the new clip starts from it, from `prompt` (paid like any
    clip). With `auto_join`, once the new clip is finished it is joined
    after this one as one more clip (see services/video_ops.py). It asks
    for sound as the clip it continues does unless `audio` says (priced
    that way). Every check a clip's prompt gets applies. The frame keeps
    the clip's Cast link (pipeline.studio_cast_source), so the new clip
    starts from it as "Animate this" on the clip's Cast picture would: an
    unticked character's content filter is forced on, a ticked one's
    follows the tick."""
    from ..providers import video_capabilities
    from ..services import video_ops

    src = _continue_source(db, job_id)
    model = body.model or _continue_model(db, src)
    if not model:
        raise HTTPException(422, "The default video model can't start from a picture; pick a model that can")
    # Every check before anything is made (the frame included).
    provider_gate.require_model("video", model, db)
    resolved = _video_model(db, model)
    if not video_capabilities(resolved).first_frame:
        raise HTTPException(422, f"{resolved or 'This model'} can't start from a picture; pick another model")
    _check_safety(body.prompt, body.negative_prompt, "video_clip")
    if not video_ops.ffmpeg_here():
        raise HTTPException(503, video_ops.NO_FFMPEG)
    frame = _grab_now(db, src, "last")
    try:
        if frame.status not in ("completed", "saved"):
            raise HTTPException(409, "Couldn't save the clip's last frame; try again")
        request = StudioRequest(
            owner_kind=src.owner_kind, owner_id=src.owner_id, output_kind="video_clip", prompt=body.prompt,
            negative_prompt=body.negative_prompt, model=model, duration_seconds=body.duration_seconds,
            aspect_ratio=video_ops.continue_aspect(src) or None, first_frame_job_id=frame.id,
            audio=video_ops.continue_audio(db, src) if body.audio is None else body.audio,
        )
        return _create_jobs(db, request, "video_clip", 1,
                            options=video_ops.continue_options(src.id, body.auto_join), place=beside(src))
    except Exception:
        # Nothing was started (a check refused it, the queue is down): the
        # frame saved for it, and a continuation stored but never queued,
        # are removed, so a retry doesn't leave one more frame behind.
        _drop_continue_frame(db, frame.id)
        raise


def _drop_continue_frame(db: Session, frame_id: int) -> None:
    """Tombstone the frame a failed Continue saved and the clip stored from
    it in that request when it was never run (its queue entry was refused,
    so it is marked failed). Kept as they are when that clip was queued."""
    db.rollback()
    Job = models.AssetGenerationJob
    clips = db.query(Job).filter(Job.first_frame_job_id == frame_id, Job.status != STUDIO_DELETED).all()
    if any(c.status != "failed" for c in clips):
        return
    frame = _live_job(db, frame_id)
    files: list[str] = []
    for j in clips + ([frame] if frame is not None else []):
        files += _tombstone(db, j)
    db.commit()
    _remove_files(db, files)


# ---------- a video uploaded as a clip ----------


@router.post("/upload-photo", response_model=StudioJobOut, status_code=201,
             # Its own, lighter limit: a day's photos come in one go, each one cheap call.
             dependencies=[Depends(rate_limit("photos", scale=4))])
def upload_photo(
    file: UploadFile = File(...),
    owner_kind: Literal["avatar", "ingredient", "none"] = Form("none"),
    owner_id: int = Form(0),
    folder_id: Optional[int] = Form(None),
    db: Session = Depends(get_db),
) -> StudioJobOut:
    """Keep a photo from this device as a finished Studio picture, for
    nobody unless an owner is named. The picture safety check looks at it
    before anything is stored (a vision call costing a fraction of a cent:
    refused past the budget's hard stop, before anything is read), and it
    is refused when that can't run (see services/photo_uploads.py)."""
    from ..services import photo_uploads, video_ops

    budget_guard()
    if not owner_exists(db, owner_kind, owner_id):
        raise HTTPException(404, "owner not found")
    _check_folder(db, folder_id)
    try:
        job = photo_uploads.photo_from_upload(
            db, owner_kind=owner_kind, owner_id=owner_id, file=file.file, filename=file.filename or "",
            content_type=file.content_type or "", folder_id=folder_id)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out


@router.post("/upload-video", response_model=StudioJobOut, status_code=201,
             dependencies=[Depends(rate_limit("generation"))])
def upload_video(
    file: UploadFile = File(...),
    owner_kind: Literal["avatar", "ingredient", "none"] = Form(...),
    owner_id: int = Form(0),
    folder_id: Optional[int] = Form(None),
    db: Session = Depends(get_db),
) -> StudioJobOut:
    """Keep a video from this device as a finished Studio clip owned by
    `owner`, so it can be continued, joined or have its frames saved.
    Frames across it go through the picture safety checks before anything
    is stored (vision calls costing a fraction of a cent: refused past the
    budget's hard stop, before anything is read), and it is refused when
    they can't run (see services/video_ops.py)."""
    from ..config import get_settings
    from ..services import video_ops

    budget_guard()
    if not owner_exists(db, owner_kind, owner_id):
        raise HTTPException(404, "owner not found")
    _check_folder(db, folder_id)
    if not video_ops.looks_like_video(file.content_type or "", file.filename or ""):
        raise HTTPException(422, video_ops.NOT_A_VIDEO)
    try:
        job = video_ops.video_from_upload(
            db, owner_kind=owner_kind, owner_id=owner_id, file=file.file, filename=file.filename or "",
            limit=get_settings().max_upload_bytes, folder_id=folder_id)
    except video_ops.OpError as e:
        raise HTTPException(e.status, e.message) from e
    out = _with_costs(db, [job])[0]
    out.batch_ids = [job.id]
    return out
