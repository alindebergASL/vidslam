"""Recently deleted characters, scenes, styles and objects (Settings).

Deleting one takes it out of the database at once, so nothing can find or
use it and the content filter treats what was made with it as a deleted
character's. A copy of its rows waits here for CAST_BIN_HOURS with its
picture files still on disk: restore() puts it back under the same ids, and
purge() deletes the files for good."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import DateTime
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from .. import models
from . import storage, studio_bin, thumbs

log = logging.getLogger(__name__)

CAST_BIN_HOURS = 48  # counted from each deletion
OWNERS: dict[str, Any] = {"avatar": models.Avatar, "ingredient": models.Ingredient}


class Refused(Exception):
    """It can't be put back; the message says why."""


def _copy(row: Any) -> dict:
    out = {}
    for attr in sa_inspect(type(row)).column_attrs:
        value = getattr(row, attr.key)
        out[attr.key] = value.isoformat() if isinstance(value, datetime) else value
    return out


def _again(model: Any, data: dict) -> Any:
    """A row from its copy. A column added since takes its default."""
    known = {a.key: a.columns[0] for a in sa_inspect(model).column_attrs}
    return model(**{k: datetime.fromisoformat(v) if v and isinstance(known[k].type, DateTime) else v
                    for k, v in data.items() if k in known})


def delete(db: Session, kind: str, owner: Any) -> models.DeletedCast:
    """Take `owner` (a character or an ingredient) out and keep its copy.
    Commits."""
    from . import content_mode
    from .pipeline import disown_results, release_saved_results, remember_deleted_pictures

    Job, Member, Project, Shot = (models.AssetGenerationJob, models.ProjectCastMember, models.VideoProject,
                                  models.VideoShot)
    owner_id, assets = owner.id, list(owner.assets)
    ids = [a.id for a in assets]
    member_of = Member.avatar_id if kind == "avatar" else Member.ingredient_id
    kept_with = Job.for_avatar_id if kind == "avatar" else Job.for_ingredient_id
    mine = db.query(Member).filter(Member.member_kind == kind, member_of == owner_id)
    primary = db.query(Project).filter(Project.primary_avatar_id == owner_id) if kind == "avatar" else None
    links = {
        "projects": [{"project_id": m.project_id, "role": m.role} for m in mine.order_by(Member.id)],
        "primary": [p.id for p in primary] if primary is not None else [],
        "made": ([i for (i,) in db.query(Job.id).filter(Job.owner_kind == "avatar", Job.owner_id == owner_id)]
                 if kind == "avatar" else []),
        "kept": [i for (i,) in db.query(Job.id).filter(kept_with == owner_id)],
        "saved": [[j, a] for j, a in db.query(Job.id, Job.result_asset_id).filter(Job.result_asset_id.in_(ids))],
        "sources": [[j, a] for j, a in db.query(Job.id, Job.source_asset_id).filter(Job.source_asset_id.in_(ids))],
        "shots": [[s, a] for s, a in db.query(Shot.id, Shot.first_frame_asset_id)
                  .filter(Shot.first_frame_asset_id.in_(ids))],
    }
    gone = models.DeletedCast(kind=kind, ref_id=owner_id, name=owner.name, data_json={
        "owner": _copy(owner), "assets": [_copy(a) for a in assets], "links": links})
    db.add(gone)
    # Projects never point at a deleted one.
    mine.delete(synchronize_session=False)
    if primary is not None:
        primary.update({Project.primary_avatar_id: None}, synchronize_session=False)
    # Its pictures go with it: clips made from them remember whose they were.
    remember_deleted_pictures(db, assets)
    release_saved_results(db, ids)
    if kind == "avatar":
        disown_results(db, owner_id)
    db.delete(owner)
    db.commit()
    if kind == "avatar":
        content_mode.set_avatar_adult_ok(owner_id, False)  # neither a reused id nor a restored one has the mark
    return gone


def locked(db: Session, bin_id: int) -> Optional[models.DeletedCast]:
    """The copy, held until the transaction ends: a restore and the
    emptying never both have it."""
    D = models.DeletedCast
    return db.query(D).filter(D.id == bin_id).with_for_update().populate_existing().one_or_none()


def restore(db: Session, gone: models.DeletedCast) -> None:
    """Put it back as it was: its pictures, the projects it was in, its
    Studio results. What was changed since wins: a project with another
    main character keeps that one. "Adult content allowed" stays off.
    Commits."""
    Job, Member, Project, Shot = (models.AssetGenerationJob, models.ProjectCastMember, models.VideoProject,
                                  models.VideoShot)
    model, data = OWNERS[gone.kind], gone.data_json
    links, kind, owner_id = data["links"], gone.kind, gone.ref_id
    asset_ids = [a["id"] for a in data["assets"]]
    if db.get(model, owner_id) is not None or db.query(models.Asset.id).filter(models.Asset.id.in_(asset_ids)).first():
        raise Refused("Something new has its place, so it can't be put back.")  # SQLite reuses ids
    db.add(_again(model, data["owner"]))
    db.flush()
    jobs = {j.id: j for j in studio_bin.lock_live(db, {
        *links["made"], *links["kept"], *(j for j, _ in links["saved"]), *(j for j, _ in links["sources"]),
        *(a["generation_job_id"] for a in data["assets"] if a["generation_job_id"])}).values()}
    there = {i for (i,) in db.query(Job.id).filter(Job.id.in_([a["generation_job_id"] or 0 for a in data["assets"]]))}
    for a in data["assets"]:
        db.add(_again(models.Asset, {**a, "generation_job_id": a["generation_job_id"]
                                     if a["generation_job_id"] in there else None}))
    db.flush()

    def note(ids: list[int], values: dict) -> None:
        # `updated_at` is kept: the sweepers read it as activity.
        db.query(Job).filter(Job.id.in_(ids)).update({**values, "updated_at": Job.updated_at},
                                                     synchronize_session=False)

    note([i for i in links["made"] if i in jobs and (jobs[i].owner_kind, jobs[i].owner_id) == ("none", 0)],
         {"owner_kind": kind, "owner_id": owner_id})
    note([i for i in links["kept"] if i in jobs and not jobs[i].for_avatar_id and not jobs[i].for_ingredient_id],
         {"for_avatar_id" if kind == "avatar" else "for_ingredient_id": owner_id})
    for job_id, asset_id in links["saved"]:
        if job_id in jobs and jobs[job_id].status == "completed" and jobs[job_id].result_asset_id is None:
            note([job_id], {"status": "saved", "result_asset_id": asset_id})
    for job_id, asset_id in links["sources"]:
        # What a change, a cutout or an upscale was made from (the delete cleared it).
        if job_id in jobs and jobs[job_id].source_asset_id is None and jobs[job_id].source_job_id is None:
            note([job_id], {"source_asset_id": asset_id})
    projects = {p.id: p for p in db.query(Project).filter(
        Project.id.in_([*links["primary"], *(m["project_id"] for m in links["projects"])]))}
    for m in links["projects"]:
        if m["project_id"] in projects:
            db.add(Member(project_id=m["project_id"], member_kind=kind, role=m["role"],
                          **{"avatar_id" if kind == "avatar" else "ingredient_id": owner_id}))
    for i in links["primary"]:
        if i in projects and projects[i].primary_avatar_id is None:
            projects[i].primary_avatar_id = owner_id
    for shot_id, asset_id in links["shots"]:
        db.query(Shot).filter(Shot.id == shot_id, Shot.first_frame_asset_id == -asset_id).update(
            {Shot.first_frame_asset_id: asset_id}, synchronize_session=False)
    db.delete(gone)
    db.commit()


def pictures(gone: models.DeletedCast) -> list[dict]:
    """Its pictures (their rows' copies), the main one first."""
    return sorted((a for a in gone.data_json["assets"] if (a["mime_type"] or "").startswith("image/")),
                  key=lambda a: (a["asset_type"] != "hero", a["id"]))


def holds(db: Session, path: str) -> bool:
    """Whether something in the bin still needs the file `path`."""
    return any(a["file_path"] == path for (data,) in db.query(models.DeletedCast.data_json) for a in data["assets"])


def forget(db: Session, gone: models.DeletedCast) -> None:
    """Delete it for good, its picture files too, but for a file that
    something else still uses. Commits."""
    Asset, Job = models.Asset, models.AssetGenerationJob
    paths = dict.fromkeys(a["file_path"] for a in gone.data_json["assets"] if a["file_path"])
    db.delete(gone)
    db.commit()  # first: a file is never gone while its copy can still be restored
    for path in paths:
        if (db.query(Asset.id).filter(Asset.file_path == path).first()
                or db.query(Job.id).filter(Job.result_path == path).first() or holds(db, path)):
            continue
        storage.drop_reference_copy(Path(path))
        thumbs.delete(Path(path))


def purge(db: Session, now: Optional[datetime] = None) -> int:
    """Delete for good what was deleted CAST_BIN_HOURS ago (a step of every
    sweep, so the hours are kept to). One being restored right now is left alone."""
    D, count = models.DeletedCast, 0
    while True:
        gone = (db.query(D).filter(D.deleted_at < (now or datetime.utcnow()) - timedelta(hours=CAST_BIN_HOURS))
                .order_by(D.id).with_for_update(skip_locked=True).first())
        if gone is None:
            db.rollback()
            return count
        forget(db, gone)
        count += 1
