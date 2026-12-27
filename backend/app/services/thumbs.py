"""Small copies of stored pictures, and a still image of each clip, for the
pages that show many at once (Studio's tiles).

Each is a WebP kept in data/cache/thumbs, named by the stored file's path,
size and time, made once: in the background (fill_stored, a few seconds each
minute), or when a page asks for one first. The stored file is never changed."""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable, Literal, Optional

from fastapi import HTTPException, Response
from fastapi.responses import FileResponse
from PIL import Image, ImageOps

from ..config import get_settings
from .storage import open_image

log = logging.getLogger("avs.thumbs")

Size = Literal["s", "m"]
# The short side in pixels: a small tile and a large one, on a sharp screen.
SHORT_SIDE: dict[str, int] = {"s": 320, "m": 640}
_LONGEST = 4  # a very long picture: at most this many times the short side
_PICTURES = {".png", ".jpg", ".jpeg", ".webp"}
_VIDEOS = {".mp4", ".webm", ".mov"}
CLIP_TIMEOUT = 20.0

# Made one at a time in a process (a big picture takes hundreds of MB while it
# is read, a clip runs ffmpeg), about 0.2 s each. Requests wait their turn,
# but only so many: each holds one of the server's 40 threads.
_slot = threading.Lock()
MAX_WAITING = 12
_waiting = threading.BoundedSemaphore(MAX_WAITING)
WAIT_SECONDS = 8.0


def _dir() -> Path:
    return get_settings().data_path / "cache" / "thumbs"


def thumb_path(path: Path, size: Size) -> Path:
    """Where the small copy of `path` (as it is now) is kept."""
    st = path.stat()
    key = hashlib.sha256(f"{path.resolve()}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:32]
    return _dir() / f"{key}-{size}.webp"


def _missing(path: Path) -> list[Size]:
    return [s for s in SHORT_SIDE if not thumb_path(path, s).exists()]  # type: ignore[misc]


def _make(path: Path) -> None:
    """Every size of the small copy of `path`. Raises when it can't be read."""
    out = _dir()
    out.mkdir(parents=True, exist_ok=True)
    frame: Optional[Path] = None
    try:
        source = path
        if path.suffix.lower() in _VIDEOS:
            from .renderer import still_frame

            frame = out / f".{uuid.uuid4().hex}.jpg"
            still_frame(path, frame, timeout=CLIP_TIMEOUT)
            source = frame
        img = open_image(source.read_bytes())
        try:
            img.draft("RGB", (SHORT_SIDE["m"] * _LONGEST,) * 2)  # a JPEG: read at a smaller scale when it can be
            img = ImageOps.exif_transpose(img)
            profile = img.info.get("icc_profile") if img.mode in ("RGB", "RGBA") else None
            see_through = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            img = img.convert("RGBA" if see_through else "RGB")
            for size in sorted(SHORT_SIDE, key=lambda s: -SHORT_SIDE[s]):  # the smaller from the larger
                want = SHORT_SIDE[size]
                scale = min(want / min(img.size), want * _LONGEST / max(img.size), 1.0)
                if scale < 1.0:
                    img = img.resize((max(round(img.width * scale), 1), max(round(img.height * scale), 1)),
                                     Image.LANCZOS)
                dst = thumb_path(path, size)  # type: ignore[arg-type]
                tmp = dst.with_name(f".{uuid.uuid4().hex}.tmp")
                try:
                    img.save(tmp, format="WEBP", quality=80, method=2,
                             **({"icc_profile": profile} if profile else {}))
                    tmp.replace(dst)
                finally:
                    tmp.unlink(missing_ok=True)
        finally:
            img.close()
    finally:
        if frame is not None:
            frame.unlink(missing_ok=True)


def thumbnail(path: Path, size: Size) -> Optional[Path]:
    """The small copy of the stored picture or clip `path`, made now when it
    isn't there. None when it can't be made, or when too many are being
    asked for at once (the caller answers with the stored file)."""
    try:
        out = thumb_path(path, size)
        if out.exists():
            return out
        if path.suffix.lower() not in _PICTURES | _VIDEOS or _failed(path).exists() or not _waiting.acquire(blocking=False):
            return None
    except OSError:
        return None
    try:
        if not _slot.acquire(timeout=WAIT_SECONDS):
            return None
        try:
            if not out.exists():  # made while this one waited
                _make(path)
            return out if out.exists() else None
        finally:
            _slot.release()
    except Exception as e:  # noqa: BLE001 — a small copy is only for show
        log.info("no small copy of %s: %s", path.name, str(e)[:200])
        return None
    finally:
        _waiting.release()


def response(path: Path, size: Size, *, clip: bool) -> Response:
    """A page's small copy. When there is none right now: the stored picture
    itself, or for a clip a 503 (the page shows the clip); neither is kept
    by the browser, so the next look asks again."""
    small = thumbnail(path, size)
    if small is not None:
        # The file behind a result or a Cast picture never changes.
        return FileResponse(small, media_type="image/webp", headers={"Cache-Control": "private, max-age=604800"})
    if clip:
        raise HTTPException(503, "No still image of this clip yet", headers={"Cache-Control": "no-store"})
    return FileResponse(path, headers={"Cache-Control": "no-store"})


def drop(path: Path) -> None:
    """Delete the small copies of `path` (call before the file itself is
    deleted: their name needs its size and time)."""
    for size in SHORT_SIDE:
        try:
            out = thumb_path(Path(path), size)  # type: ignore[arg-type]
            out.unlink(missing_ok=True)
            out.with_suffix(".failed").unlink(missing_ok=True)
        except OSError:
            pass


def _failed(path: Path) -> Path:
    """The empty file that says `path` can't be read: it isn't tried again."""
    return thumb_path(path, "s").with_suffix(".failed")


def fill(paths: Iterable[str], *, seconds: float) -> int:
    """Make the missing small copies of these files for up to `seconds`,
    the first ones first. Returns how many files got theirs. One that can't
    be made is passed over for good (an empty marker), not tried each time."""
    until = time.monotonic() + seconds
    made = 0
    for p in paths:
        if time.monotonic() >= until:
            break
        path = Path(p)
        try:
            if (path.suffix.lower() not in _PICTURES | _VIDEOS or not path.exists() or not _missing(path)
                    or _failed(path).exists()):
                continue
            with _slot:  # one at a time with what a page asks for
                try:
                    if _missing(path):
                        _make(path)
                        made += 1
                except Exception as e:  # noqa: BLE001
                    log.info("no small copy of %s: %s", path.name, str(e)[:200])
                    _failed(path).parent.mkdir(parents=True, exist_ok=True)
                    _failed(path).touch()
        except OSError:
            continue
    return made


FILL_SECONDS = 20.0  # of each minute, while there is something to make
_filling = threading.Lock()


def fill_stored(*, seconds: float = FILL_SECONDS) -> int:
    """Small copies for the Studio results and Cast pictures that have none
    yet, the newest first: so Studio opens fast also for what was made
    before there were any."""
    from .. import models
    from ..db import SessionLocal

    Job, Asset = models.AssetGenerationJob, models.Asset
    db = SessionLocal()
    try:
        paths = [p for (p,) in db.query(Job.result_path)
                 .filter(Job.status.in_(("completed", "saved")), Job.result_path != "").order_by(Job.id.desc())]
        paths += [p for (p,) in db.query(Asset.file_path)
                  .filter(Asset.mime_type.like("image/%")).order_by(Asset.id.desc())]
    finally:
        db.close()  # no connection is held while they are made
    return fill(paths, seconds=seconds)


def start_filling() -> bool:
    """fill_stored on its own thread; False when one is still at it."""
    if not _filling.acquire(blocking=False):
        return False

    def run() -> None:
        try:
            fill_stored()
        except Exception:  # noqa: BLE001 — a small copy is only for show
            log.exception("making small copies failed")
        finally:
            _filling.release()

    threading.Thread(target=run, name="thumbs", daemon=True).start()
    return True
