"""Settings, "Recently deleted": characters, scenes, styles and objects that
can still be put back (services/cast_bin.py)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models
from ..db import get_db
from ..services import cast_bin, thumbs
from .auth import require_auth

router = APIRouter(dependencies=[Depends(require_auth)])


class DeletedCastOut(BaseModel):
    id: int
    kind: str  # avatar | ingredient
    ref_id: int  # its id before, and again once it is put back
    ingredient_kind: str  # object | scene | style | prop; "" for a character
    name: str
    pictures: int
    projects: int  # how many it was in
    deleted_at: datetime
    gone_at: datetime  # deleted for good after this


def _get(db: Session, bin_id: int) -> models.DeletedCast:
    gone = cast_bin.locked(db, bin_id)
    if gone is None:
        raise HTTPException(404, "It isn't there any more: it was put back or deleted for good.")
    return gone


def _refuse_while_made(db: Session, project_ids: set[int]) -> None:
    """409 while one of these projects' video is being made: its clips are
    made with the cast it has now."""
    from .projects import refuse_while_busy

    Project = models.VideoProject
    for project in db.query(Project).filter(Project.id.in_(project_ids)).order_by(Project.id):
        refuse_while_busy(db, project, f"The cast of “{project.title or 'a project'}”")


def _projects(gone: models.DeletedCast) -> set[int]:
    links = gone.data_json["links"]
    return {*links["primary"], *(m["project_id"] for m in links["projects"])}


def delete_member(db: Session, kind: str, ref_id: int) -> None:
    """DELETE /avatars/{id} and /ingredients/{id}: into the bin. Refused
    while a video with it is being made, or a model or voice is trained from
    its pictures or recordings (both are paid for)."""
    owner = db.get(cast_bin.OWNERS[kind], ref_id)
    if owner is None:
        raise HTTPException(404, f"{kind} not found")
    Member, Project = models.ProjectCastMember, models.VideoProject
    used_by = {i for (i,) in db.query(Member.project_id).filter(
        Member.member_kind == kind, (Member.avatar_id if kind == "avatar" else Member.ingredient_id) == ref_id)}
    if kind == "avatar":
        used_by |= {i for (i,) in db.query(Project.id).filter(Project.primary_avatar_id == ref_id)}
    # A shot can start from its picture in a project it isn't in the cast of.
    Shot = models.VideoShot
    used_by |= {i for (i,) in db.query(Shot.project_id).filter(
        Shot.first_frame_asset_id.in_([a.id for a in owner.assets]))}
    _refuse_while_made(db, used_by)
    Model = models.CustomModel
    if db.query(Model.id).filter(Model.owner_kind == kind, Model.owner_id == ref_id,
                                 Model.status.in_(("pending", "training"))).first():
        raise HTTPException(409, f"{owner.name} is being trained. Wait until that is done, or cancel the training.")
    cast_bin.delete(db, kind, owner)


@router.get("/cast-bin", response_model=list[DeletedCastOut])
def list_deleted(db: Session = Depends(get_db)) -> list[DeletedCastOut]:
    D = models.DeletedCast
    return [DeletedCastOut(
        id=g.id, kind=g.kind, ref_id=g.ref_id, name=g.name, deleted_at=g.deleted_at,
        ingredient_kind=str(g.data_json["owner"].get("kind") or "") if g.kind == "ingredient" else "",
        pictures=len(cast_bin.pictures(g)),
        projects=len(_projects(g)),
        gone_at=g.deleted_at + timedelta(hours=cast_bin.CAST_BIN_HOURS),
    ) for g in db.query(D).order_by(D.id.desc())]


@router.get("/cast-bin/{bin_id}/picture")
def deleted_picture(bin_id: int, db: Session = Depends(get_db)) -> Response:
    """A small copy of its main picture."""
    gone = db.get(models.DeletedCast, bin_id)
    found = next((a for a in (cast_bin.pictures(gone) if gone else []) if Path(a["file_path"]).is_file()), None)
    db.close()  # making one can wait for its turn: not with a connection
    if found is None:
        raise HTTPException(404, "No picture")
    return thumbs.response(Path(found["file_path"]), "s", clip=False, media_type=found["mime_type"])


@router.post("/cast-bin/{bin_id}/restore", status_code=204)
def restore_deleted(bin_id: int, db: Session = Depends(get_db)) -> None:
    gone = _get(db, bin_id)
    Shot = models.VideoShot
    shots = [s for s, _ in gone.data_json["links"]["shots"]]
    _refuse_while_made(db, _projects(gone) | {i for (i,) in db.query(Shot.project_id).filter(Shot.id.in_(shots))})
    try:
        cast_bin.restore(db, gone)
    except cast_bin.Refused as e:
        db.rollback()
        raise HTTPException(409, str(e)) from e


@router.delete("/cast-bin/{bin_id}", status_code=204)
def delete_for_good(bin_id: int, db: Session = Depends(get_db)) -> None:
    cast_bin.forget(db, _get(db, bin_id))
