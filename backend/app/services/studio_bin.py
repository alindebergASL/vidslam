"""Studio's bin: results put aside, deleted for good after BIN_DAYS
(api/studio.purge_bin). Choosing a result for anything takes it out."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import models
from .pipeline import STUDIO_DELETED

BIN_DAYS = 30  # how long the bin keeps a result before it is deleted


def lock_live(db: Session, ids: Iterable[int]) -> dict[int, models.AssetGenerationJob]:
    """These results as they are now, without the deleted ones, held until
    the transaction ends: a delete or a move by someone else comes before
    or after, never in between. Always in the same order, so that two
    requests can't wait for each other."""
    Job = models.AssetGenerationJob
    rows = db.query(Job).filter(Job.id.in_(list(ids))).order_by(Job.id).with_for_update().populate_existing().all()
    return {j.id: j for j in rows if j.status != STUDIO_DELETED}


def take_out(db: Session, ids: Iterable[int]) -> None:
    """These were chosen for something: they leave the bin if they are in
    it (the caller commits). `updated_at` is kept: sweepers read it."""
    Job = models.AssetGenerationJob
    live = lock_live(db, ids)
    db.query(Job).filter(Job.id.in_(list(live)), Job.binned_at.is_not(None)).update(
        {"binned_at": None, "updated_at": Job.updated_at}, synchronize_session=False)


def _story_pictures(db: Session) -> set[int]:
    """The results that story videos show: a story's next video starts from
    the pictures of its last one, read again by their id."""
    P = models.VideoProject
    found: set[int] = set()
    for (cfg,) in db.query(P.story_config_json).filter(P.story_config_json.is_not(None)):
        for p in (cfg or {}).get("pictures") or []:
            if isinstance(p, dict) and p.get("kind") == "studio" and str(p.get("id")).isdigit():
                found.add(int(p["id"]))
    return found


def in_use(db: Session) -> list[int]:
    """What is in the bin while a storyboard shot starts from it or a story
    shows it."""
    Job, Shot = models.AssetGenerationJob, models.VideoShot
    binned = {i for (i,) in db.query(Job.id).filter(Job.binned_at.is_not(None), Job.status != STUDIO_DELETED)}
    shots = {i for (i,) in db.query(Shot.first_frame_job_id).filter(Shot.first_frame_job_id.is_not(None))}
    return sorted(binned & (shots | _story_pictures(db)))


def picked(db: Session) -> list[int]:
    """What is in the bin with a star or a name."""
    Job = models.AssetGenerationJob
    return [i for (i,) in db.query(Job.id).filter(Job.binned_at.is_not(None), Job.status != STUDIO_DELETED,
                                                  or_(Job.favorite.is_(True), Job.name != "")).order_by(Job.id)]


def _free(db: Session, limit: int, *which) -> list[models.AssetGenerationJob]:
    """The next ones in the bin that nothing uses, held until the transaction
    ends. One that someone is changing right now is left for the next time."""
    Job, Shot = models.AssetGenerationJob, models.VideoShot
    used = db.query(Shot.first_frame_job_id).filter(Shot.first_frame_job_id.is_not(None))
    return (db.query(Job)
            .filter(Job.status != STUDIO_DELETED, Job.id.not_in(used), Job.id.not_in(_story_pictures(db)), *which)
            .order_by(Job.id).limit(limit).with_for_update(skip_locked=True).populate_existing().all())


def due(db: Session, now: Optional[datetime], limit: int) -> list[models.AssetGenerationJob]:
    """The next ones whose days are over. One with a star or a name has no
    last day: only its owner deletes it."""
    Job = models.AssetGenerationJob
    return _free(db, limit, Job.binned_at < (now or datetime.utcnow()) - timedelta(days=BIN_DAYS),
                 Job.favorite.is_(False), Job.name == "")


def put_in_by(db: Session, until: datetime, limit: int) -> list[models.AssetGenerationJob]:
    """The next ones that went in at `until` or before, to empty the bin by hand."""
    return _free(db, limit, models.AssetGenerationJob.binned_at <= until)


def restart(db: Session, ids: list[int], now: Optional[datetime] = None) -> None:
    """Their days in the bin start again (the caller commits)."""
    Job = models.AssetGenerationJob
    live = lock_live(db, ids)
    db.query(Job).filter(Job.id.in_(list(live)), Job.binned_at.is_not(None)).update(
        {"binned_at": now or datetime.utcnow(), "updated_at": Job.updated_at}, synchronize_session=False)
