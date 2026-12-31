"""Studio's "Upload photos": a picture from the owner's device kept as a
finished Studio picture (operation "upload_image", provider "local", free),
for nobody or for someone in the Cast, so it can be filed, changed,
animated, enlarged or saved to a character like any other.

It is stored as a Cast upload is (storage.normalize_uploaded_image: PNG,
JPEG, WebP or HEIC, no EXIF, the long side at most MAX_IMAGE_SIDE).

Checks: those of a frame of an uploaded video, for the same reason (it
comes from outside the app), before anything is stored: the picture minors
check and, on a clean deployment, the explicit picture check
(video_ops.check_uploaded_frames; a yes and no answer both refuse it). From
then on it counts as such a frame too (pipeline.studio_cast_source): a
picture of its owner with no card picture behind it, or of nobody known, so
the providers' content filter stays on wherever it is used next; one for a
scene is a new picture. Saved to a character it is a picture of theirs like
any other."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import BinaryIO, Optional

from sqlalchemy.orm import Session

from .. import models
from . import storage, video_ops
from .image_ops import kept_with
from .video_ops import OpError

OP = "upload_image"
MODEL = "local/upload"


def photo_from_upload(db: Session, *, owner_kind: str, owner_id: int, file: BinaryIO, filename: str,
                      content_type: str, folder_id: Optional[int] = None) -> models.AssetGenerationJob:
    """Keep an uploaded picture as a finished Studio picture once it passed
    the checks. OpError for a file that isn't a picture (400), too large
    (413), refused (422), or when the check can't run (503)."""
    name = Path(filename or "photo").name[:60] or "photo"
    try:
        storage.check_upload_type(content_type, filename)
        data, ext, _mime, width, height = storage.normalize_uploaded_image(storage.read_upload(file))
    except storage.UploadError as e:
        raise OpError(e.status_code, str(e)) from e
    db.commit()  # no database connection is held while the check runs
    with tempfile.TemporaryDirectory(prefix="photo-") as tmp:
        photo = Path(tmp) / f"photo.{ext}"
        photo.write_bytes(data)
        video_ops.check_uploaded_frames([(photo, data)], name, of="photo")
    if not video_ops.owner_exists(db, owner_kind, owner_id):
        raise OpError(404, "owner not found")  # deleted while it was checked
    path = storage.save_generated_bytes(data, extension=ext, subdir_name="images")
    # Finished as it is made, and no "picture ready" event: whoever uploads
    # twenty is looking at them.
    job = models.AssetGenerationJob(
        owner_kind=owner_kind, owner_id=owner_id, output_kind="image", prompt="", negative_prompt="",
        reference_asset_ids_json=[], provider=video_ops.PROVIDER, provider_model=MODEL, label=name, operation=OP,
        options_json={"upload": name}, result_path=str(path), result_width=width, result_height=height,
        folder_id=video_ops.live_folder(db, folder_id), **kept_with(owner_kind, owner_id), status="completed",
    )
    try:
        db.add(job)
        db.commit()
    except Exception:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    db.refresh(job)
    return job
