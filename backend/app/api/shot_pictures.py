"""A still picture of a storyboard shot, made and chosen before its clip is
paid for. The pictures are ordinary Studio pictures; the one chosen is what
the shot's clip starts from."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models
from ..db import get_db
from ..schemas import ShotOut, StudioJobOut, StudioRequest
from ..schemas.api import ShotPictureChoiceIn, ShotPictureMakeIn
from ..services import studio_bin
from ..services import takes as takes_svc
from ..services.pipeline import STUDIO_DELETED, reference_asset_ids
from ..services.ratelimit import rate_limit
from ..services.spend import budget_guard
from .auth import require_auth
from .projects import _shot_of, refuse_while_busy
from .studio import _check_first_frame, _create_jobs, _with_costs

router = APIRouter(dependencies=[Depends(require_auth)])

# Pictures remembered per shot (older ones are still in the Studio).
KEEP = 40


def _picture_shot(db: Session, project_id: int, shot_id: int) -> models.VideoShot:
    shot = _shot_of(db, project_id, shot_id)
    if not takes_svc._is_storyboard_shot(shot):
        raise HTTPException(409, "The end card has no clip, so it can't start from a picture.")
    if shot.shot_type == "talking_head":
        raise HTTPException(409, "A talking shot is made from the character's own picture and the voiceover, "
                                 "so it can't start from another one.")
    return shot


def _folder_for(db: Session, project: models.VideoProject) -> Optional[int]:
    """The Studio folder named after the project, made when there is none:
    a video's tries stay together instead of piling up under Unsorted.
    Saved with the picture's job, so a refused picture makes no folder."""
    name = " ".join((project.title or "").split())[:60].strip()
    if not name:
        return None
    for folder in db.query(models.StudioFolder).order_by(models.StudioFolder.id):
        if folder.name.casefold() == name.casefold():
            return folder.id
    folder = models.StudioFolder(name=name)
    db.add(folder)
    db.flush()
    return folder.id


@router.get("/projects/{project_id}/shots/{shot_id}/pictures", response_model=list[StudioJobOut])
def list_pictures(project_id: int, shot_id: int, db: Session = Depends(get_db)) -> list[StudioJobOut]:
    """The pictures made for this shot, newest first (not the ones deleted
    in the Studio)."""
    shot = _picture_shot(db, project_id, shot_id)
    Job = models.AssetGenerationJob
    rows = (db.query(Job).filter(Job.id.in_(shot.picture_job_ids_json or []), Job.status != STUDIO_DELETED)
            .order_by(Job.id.desc()).all())
    return _with_costs(db, rows)


@router.post("/projects/{project_id}/shots/{shot_id}/pictures", response_model=StudioJobOut, status_code=202,
             dependencies=[Depends(rate_limit("generation")), Depends(budget_guard)])
def make_picture(project_id: int, shot_id: int, body: Optional[ShotPictureMakeIn] = Body(None),
                 db: Session = Depends(get_db)) -> StudioJobOut:
    """Make a still picture of the shot (paid, as a Studio picture) in the
    video's shape, with the shot's reference pictures. It isn't used until
    it is chosen. `prompt` describes the picture alone; the shot's own
    prompt stays as it is."""
    shot = _picture_shot(db, project_id, shot_id)
    project = shot.project
    body = body or ShotPictureMakeIn()
    prompt = (body.prompt if body.prompt is not None else shot.prompt or "").strip()
    if not prompt:
        raise HTTPException(422, "Describe the picture first.")
    aspect = project.aspect_ratio if project.aspect_ratio in ("9:16", "16:9", "1:1") else None
    made = _create_jobs(
        db,
        StudioRequest(owner_kind="none", prompt=prompt, negative_prompt=shot.negative_prompt or "",
                      reference_asset_ids=reference_asset_ids(project, shot), model=body.model or None,
                      aspect_ratio=aspect),
        "image", 1, place={"folder_id": _folder_for(db, project), "label": f"Shot {shot.shot_order}"})
    db.refresh(shot, with_for_update=True)
    shot.picture_job_ids_json = [*(shot.picture_job_ids_json or []), made.id][-KEEP:]
    db.commit()
    return made


@router.put("/projects/{project_id}/shots/{shot_id}/picture", response_model=ShotOut)
def choose_picture(project_id: int, shot_id: int, body: ShotPictureChoiceIn,
                   db: Session = Depends(get_db)) -> models.VideoShot:
    """Start the shot's next clip from this picture, or from none. Free: a
    clip is only made by Generate video or New clip."""
    shot = _picture_shot(db, project_id, shot_id)
    if (body.studio_job_id, body.asset_id) == (shot.first_frame_job_id, shot.first_frame_asset_id):
        return shot
    _check_first_frame(db, "video_clip", shot.model_override or None, body.studio_job_id, body.asset_id)
    refuse_while_busy(db, shot.project, "A shot's picture")
    if body.studio_job_id is not None:
        if body.studio_job_id not in studio_bin.lock_live(db, [body.studio_job_id]):
            raise HTTPException(404, "The picture to start from was deleted")
        studio_bin.take_out(db, [body.studio_job_id])
    shot.first_frame_job_id, shot.first_frame_asset_id = body.studio_job_id, body.asset_id
    db.commit()
    db.refresh(shot)
    return shot
