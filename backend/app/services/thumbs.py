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
    names = {size: thumb_path(path, size) for size in SHORT_SIDE}  # type: ignore[arg-type]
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
                dst = names[size]
                tmp = dst.with_name(f".{uuid.uuid4().hex}.tmp")
                try:
                    img.save(tmp, format="WEBP", quality=80, method=2,
                             **({"icc_profile": profile} if profile else {}))
                    tmp.replace(dst)
                finally:
                    tmp.unlink(missing_ok=True)
            if not path.exists():  # deleted meanwhile (see delete): its copies go too
                for dst in names.values():
                    dst.unlink(missing_ok=True)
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
        if path.suffix.lower() not in _PICTURES | _VIDEOS or _given_up(path) or not _waiting.acquire(blocking=False):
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
        _note_failure(path, e)
        return None
    finally:
        _waiting.release()


def response(path: Path, size: Size, *, clip: bool, media_type: Optional[str] = None) -> Response:
    """A page's small copy. When there is none right now: the stored picture
    itself (of `media_type`), or for a clip a 503 (the page shows the clip); neither is kept
    by the browser, so the next look asks again."""
    small = thumbnail(path, size)
    if small is not None:
        # The file behind a result or a Cast picture never changes.
        return FileResponse(small, media_type="image/webp", headers={"Cache-Control": "private, max-age=604800"})
    if clip:
        raise HTTPException(503, "No still image of this clip yet", headers={"Cache-Control": "no-store"})
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


def delete(path: Path) -> None:
    """Delete the stored file `path` and its small copies. The file goes
    first: a copy being made right now then finds it gone and removes
    itself (_make)."""
    path = Path(path)
    try:
        # Their name needs the file's size and time: worked out while it is there.
        copies = [thumb_path(path, size) for size in SHORT_SIDE]  # type: ignore[arg-type]
        copies += [c.with_suffix(".failed") for c in copies]
    except OSError:
        copies = []
    for p in [path, *copies]:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


# A file that can't be read is left alone for a day; one that only couldn't
# be right now (no time, memory or disk space) for a few minutes, so it
# doesn't take the time of the others.
FAILED_SECONDS = 24 * 3600.0
RETRY_SECONDS = 600.0
_later: dict[str, float] = {}


def _failed(path: Path) -> Path:
    """The empty file that says `path` couldn't be read, as of its time."""
    return thumb_path(path, "s").with_suffix(".failed")


def _given_up(path: Path) -> bool:
    """Whether `path` isn't to be tried now."""
    if time.monotonic() < _later.get(str(path), 0.0):
        return True
    try:
        return time.time() - _failed(path).stat().st_mtime < FAILED_SECONDS
    except FileNotFoundError:
        return False


def _note_failure(path: Path, e: Exception) -> None:
    log.info("no small copy of %s: %s", path.name, str(e)[:200])
    # An OSError with a number is the disk's; Pillow's own (a broken picture) have none.
    if isinstance(e, (MemoryError, TimeoutError)) or (isinstance(e, OSError) and e.errno):
        _later[str(path)] = time.monotonic() + RETRY_SECONDS
        return
    try:
        marker = _failed(path)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass  # deleted meanwhile, or the disk is full


# Files that were found to have every copy: not looked at again until the
# next daily tidy (a stat or three for each file, each minute, adds up).
_complete: set[str] = set()


def fill(paths: Iterable[str], *, seconds: float) -> int:
    """Make the missing small copies of these files for up to `seconds`,
    the first ones first. Returns how many files got theirs."""
    until = time.monotonic() + seconds
    made = 0
    for p in paths:
        if p in _complete:
            continue
        if time.monotonic() >= until:
            break
        path = Path(p)
        try:
            if path.suffix.lower() not in _PICTURES | _VIDEOS or not path.exists():
                continue
            if not _missing(path):
                _complete.add(p)
                continue
            if _given_up(path):
                continue
            with _slot:  # one at a time with what a page asks for
                try:
                    if _missing(path):
                        _make(path)
                        made += 1
                except Exception as e:  # noqa: BLE001
                    _note_failure(path, e)
        except OSError:
            continue
    return made


TIDY_SECONDS = 24 * 3600.0
_LEFTOVER_SECONDS = 3600.0  # younger files may still be at work


def tidy(paths: Iterable[str]) -> int:
    """Once a day: delete the copies (and markers) of files that aren't
    among `paths` any more, and what a restart left half made. Returns how
    many files were deleted. One asked for again is made again."""
    out = _dir()
    stamp = out / ".tidied"
    try:
        if time.time() - stamp.stat().st_mtime < TIDY_SECONDS:
            return 0
    except OSError:
        pass
    if not out.is_dir():
        return 0
    _complete.clear()
    known = {stamp.name}
    for p in paths:
        try:
            known |= {thumb_path(Path(p), s).name for s in SHORT_SIDE}  # type: ignore[arg-type]
            known.add(_failed(Path(p)).name)
        except OSError:
            continue
    gone = 0
    for f in out.iterdir():
        try:
            if f.name not in known and time.time() - f.stat().st_mtime > _LEFTOVER_SECONDS:
                f.unlink(missing_ok=True)
                gone += 1
        except OSError:
            continue
    stamp.touch()
    return gone


FILL_SECONDS = 20.0  # of each minute, while there is something to make
_filling = threading.Lock()


def fill_stored(*, seconds: float = FILL_SECONDS) -> int:
    """Small copies for the Studio results and Cast pictures that have none
    yet, the newest first: so Studio opens fast also for what was made
    before there were any."""
    from .. import models
    from ..db import SessionLocal
    from .previews import _flock

    Job, Asset = models.AssetGenerationJob, models.Asset
    db = SessionLocal()
    try:
        paths = [p for (p,) in db.query(Job.result_path)
                 .filter(Job.status.in_(("completed", "saved")), Job.result_path != "").order_by(Job.id.desc())]
        paths += [p for (p,) in db.query(Asset.file_path)
                  .filter(Asset.mime_type.like("image/%")).order_by(Asset.id.desc())]
    finally:
        db.close()  # no connection is held while they are made
    lock = _dir().parent / "thumbs.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _flock(lock) as mine:
        if not mine:
            return 0  # another process of the app is at it
        tidy(paths)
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
