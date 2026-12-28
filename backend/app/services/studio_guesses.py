"""Studio results filed under a character or scene that nobody picked.

Until Studio could make things for nobody, a generation without a Cast
picture was filed under the first character or scene in the list. Those can
be told apart: a generation that used no Cast picture, made before that
change. What was made from only such results was filed the same way."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from .. import models
from .image_ops import NOBODY, STUDIO_DELETED

# When making things for nobody was released: from here on, who a result is
# for was picked, or follows from its pictures.
PICKED_SINCE = datetime(2026, 12, 23, 22, 37)


def _made_from(options: dict, *ids: int | None) -> list[int]:
    """The Studio results it was made from."""
    joined = options.get("job_ids")
    found = [*ids, options.get("continues_job_id"), *(joined if isinstance(joined, list) else [])]
    return [i for i in found if isinstance(i, int)]


def guessed_ids(db: Session) -> list[int]:
    """Those still kept with the one they were filed under, newest first.
    One that was saved as a picture of theirs since is left out."""
    Job, Asset = models.AssetGenerationJob, models.Asset
    saved = set(db.query(Asset.generation_job_id, Asset.avatar_id, Asset.ingredient_id)
                .filter(Asset.generation_job_id.is_not(None)))
    guessed: dict[int, tuple[str, int]] = {}  # job -> who it was filed under
    found: list[int] = []
    # Oldest first: what a result was made from has a lower id.
    for job in db.query(
        Job.id, Job.owner_kind, Job.owner_id, Job.operation, Job.options_json, Job.reference_asset_ids_json,
        Job.first_frame_asset_id, Job.source_asset_id, Job.first_frame_job_id, Job.source_job_id,
        Job.for_avatar_id, Job.for_ingredient_id, Job.status, Job.created_at, Job.binned_at,
    ).order_by(Job.id):
        owner = (job.owner_kind, job.owner_id)
        if job.owner_kind == NOBODY or job.reference_asset_ids_json or job.first_frame_asset_id or job.source_asset_id:
            continue
        sources = _made_from(job.options_json or {}, job.first_frame_job_id, job.source_job_id)
        if sources:
            if not all(s in guessed for s in sources) or owner not in [guessed[s] for s in sources]:
                continue
        elif job.operation or job.created_at >= PICKED_SINCE:
            continue  # an upload (its window asks who it is for), or picked
        guessed[job.id] = owner
        kept = ("avatar", job.for_avatar_id) if job.for_avatar_id else ("ingredient", job.for_ingredient_id)
        theirs = (job.id, job.for_avatar_id, job.for_ingredient_id)
        if job.status != STUDIO_DELETED and job.binned_at is None and kept == owner and theirs not in saved:
            found.append(job.id)
    return found[::-1]
