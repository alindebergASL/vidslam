"""Small copies of pictures and still images of clips, for Studio's tiles."""
from __future__ import annotations

import errno
import io
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from .test_image_ops import _avatar, _picture, _upload


def _open(r) -> Image.Image:
    assert r.status_code == 200, r.text
    return Image.open(io.BytesIO(r.content))


def _save(path: Path, size, mode="RGB", color=(200, 30, 30), **kw) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color).save(path, **kw)
    return path


def _clip(path: Path, size="360x640", seconds="1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=red:s={size}:d={seconds}:r=24",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def test_a_studio_picture_has_small_copies_and_keeps_its_own_file(auth_client):
    job = _picture(auth_client, _avatar(auth_client))
    before = Path(job["result_path"]).read_bytes()
    url = f"/api/studio/jobs/{job['id']}/preview"
    for size, side in (("s", 320), ("m", 640)):
        r = auth_client.get(f"{url}?thumb={size}")
        img = _open(r)
        assert (img.format, img.size) == ("WEBP", (side, side)) and len(r.content) < len(before)
        assert "max-age" in r.headers["cache-control"] and "private" in r.headers["cache-control"]
    assert auth_client.get(url).content == before == Path(job["result_path"]).read_bytes()
    assert auth_client.get(f"{url}?thumb=xl").status_code == 422


def test_a_cast_picture_too(auth_client):
    aid = _avatar(auth_client)
    asset = _upload(auth_client, aid, size=(1200, 900))
    token = next(a for a in auth_client.get(f"/api/avatars/{aid}/assets").json() if a["id"] == asset)["public_token"]
    assert _open(auth_client.get(f"/api/public-assets/{token}?thumb=s")).size in ((426, 320), (427, 320))
    assert _open(auth_client.get(f"/api/public-assets/{token}")).size == (1200, 900)


def test_the_shape_transparency_and_turn_are_kept(tmp_path):
    from app.services import thumbs

    def small(path: Path, size="s") -> Image.Image:
        out = thumbs.thumbnail(path, size)
        assert out is not None
        return Image.open(out)

    assert small(_save(tmp_path / "wide.png", (1920, 1080))).size == (569, 320)
    assert small(_save(tmp_path / "strip.png", (8000, 400)), "s").size == (1280, 64)  # very long: capped
    assert small(_save(tmp_path / "tiny.png", (40, 30))).size == (40, 30)  # never enlarged
    cut = small(_save(tmp_path / "cut.png", (800, 800), "RGBA", (0, 0, 255, 0)))
    assert cut.mode == "RGBA" and cut.getpixel((5, 5))[3] == 0
    exif = Image.Exif()
    exif[0x0112] = 6  # a phone's upright photo, stored on its side
    assert small(_save(tmp_path / "phone.jpg", (1000, 500), exif=exif)).size == (320, 640)


def test_a_clip_has_a_still_image(tmp_path):
    from app.services import thumbs

    out = thumbs.thumbnail(_clip(tmp_path / "a.mp4", "720x1280"), "s")
    img = Image.open(out).convert("RGB")
    assert img.size == (320, 569)
    r, g, b = img.getpixel((100, 100))
    assert r > 200 and g < 40 and b < 40
    # Shorter than the moment it is taken at.
    assert thumbs.thumbnail(_clip(tmp_path / "short.mp4", seconds="0.05"), "s") is not None
    assert not [p for p in (out.parent).iterdir() if p.name.startswith(".")]  # nothing left behind


def test_a_file_that_cannot_be_read_falls_back(auth_client, tmp_path):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob

    bad = {}
    for kind, name in (("image", "bad.png"), ("video_clip", "bad.mp4")):
        path = tmp_path / name
        path.write_bytes(b"not a picture")
        with SessionLocal() as db:
            job = AssetGenerationJob(owner_kind="none", owner_id=0, output_kind=kind, prompt="x", status="completed",
                                     result_path=str(path))
            db.add(job)
            db.commit()
            bad[kind] = job.id
    r = auth_client.get(f"/api/studio/jobs/{bad['image']}/preview?thumb=s")  # the stored file itself
    assert (r.status_code, r.content, r.headers["cache-control"]) == (200, b"not a picture", "no-store")
    r = auth_client.get(f"/api/studio/jobs/{bad['video_clip']}/preview?thumb=s")  # the page shows the clip
    assert (r.status_code, r.headers["cache-control"]) == (503, "no-store")
    webp = tmp_path / "bad.webp"
    webp.write_bytes(b"not a picture")
    with SessionLocal() as db:
        db.get(AssetGenerationJob, bad["image"]).result_path = str(webp)
        db.commit()
    r = auth_client.get(f"/api/studio/jobs/{bad['image']}/preview?thumb=s")
    assert (r.status_code, r.headers["content-type"]) == (200, "image/webp")


def test_too_many_at_once_get_the_stored_file(tmp_path, monkeypatch):
    """Requests never pile up behind a slow one: they hold a server thread each."""
    from app.services import thumbs

    n = thumbs.MAX_WAITING
    pics = [_save(tmp_path / f"{i}.png", (900, 900)) for i in range(n + 1)]
    go, busy = threading.Event(), threading.Event()
    real = thumbs._make

    def slow(path):
        busy.set()
        go.wait(10)
        real(path)

    monkeypatch.setattr(thumbs, "_make", slow)
    got: list = []
    threads = [threading.Thread(target=lambda p=p: got.append(thumbs.thumbnail(p, "s"))) for p in pics[:n]]
    for t in threads:
        t.start()
    assert busy.wait(5)
    until = time.monotonic() + 5
    while thumbs._waiting._value and time.monotonic() < until:  # all are in: one at work, the others waiting
        time.sleep(0.01)
    assert thumbs.thumbnail(pics[n], "s") is None  # answered at once
    go.set()
    for t in threads:
        t.join(20)
    assert len(got) == n and all(got)
    assert thumbs.thumbnail(pics[n], "s") is not None  # room again


def test_what_is_there_already_is_filled_in_and_goes_with_its_file(auth_client, tmp_path):
    from app.services import thumbs

    aid = _avatar(auth_client)
    jobs = [_picture(auth_client, aid) for _ in range(2)]
    _upload(auth_client, aid)
    assert thumbs.fill_stored(seconds=30) == 3
    assert thumbs.fill_stored(seconds=30) == 0  # nothing left to make
    path = Path(jobs[0]["result_path"])
    small = [thumbs.thumb_path(path, s) for s in ("s", "m")]
    assert all(p.exists() for p in small)
    assert auth_client.delete(f"/api/studio/jobs/{jobs[0]['id']}").status_code == 204
    assert not path.exists() and not any(p.exists() for p in small)
    # One that can't be read isn't tried each time, and the time given is kept to.
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"no")
    assert thumbs.fill([str(bad)], seconds=30) == 0 and thumbs._failed(bad).exists()
    assert thumbs.thumbnail(bad, "s") is None
    assert thumbs.fill([str(_save(tmp_path / "late.png", (900, 900)))], seconds=0) == 0


@pytest.mark.parametrize("busy", [False, True])
def test_filling_runs_once_at_a_time(monkeypatch, busy):
    from app.services import thumbs

    done = threading.Event()
    monkeypatch.setattr(thumbs, "fill_stored", lambda **kw: done.set())
    if busy:
        assert thumbs._filling.acquire(blocking=False)
        try:
            assert thumbs.start_filling() is False
        finally:
            thumbs._filling.release()
    else:
        assert thumbs.start_filling() is True and done.wait(5)


@pytest.fixture
def quiet(client, monkeypatch):
    """thumbs with nothing remembered from other tests."""
    from app.services import thumbs

    monkeypatch.setattr(thumbs, "_later", {})
    monkeypatch.setattr(thumbs, "_complete", set())
    return thumbs


@pytest.mark.parametrize("problem", [TimeoutError("slow"), MemoryError(), OSError(errno.ENOSPC, "disk full")])
def test_a_passing_problem_is_not_held_against_a_file(quiet, tmp_path, monkeypatch, problem):
    pic = _save(tmp_path / "a.png", (900, 900))
    real = quiet._make

    def fails(path):
        raise problem

    monkeypatch.setattr(quiet, "_make", fails)
    assert quiet.fill([str(pic)], seconds=30) == 0
    assert not quiet._failed(pic).exists()
    monkeypatch.setattr(quiet, "_make", real)
    assert quiet.fill([str(pic)], seconds=30) == 0  # left alone for a few minutes, so others get their turn
    quiet._later[str(pic)] = 0.0
    assert quiet.fill([str(pic)], seconds=30) == 1


def test_a_file_that_could_not_be_read_is_tried_again_after_a_day(quiet, tmp_path):
    pic = tmp_path / "a.png"
    pic.write_bytes(b"no")
    assert quiet.thumbnail(pic, "s") is None  # a page's request leaves the marker too
    marker = quiet._failed(pic)
    assert marker.exists() and quiet._given_up(pic)
    old = time.time() - quiet.FAILED_SECONDS - 60
    os.utime(marker, (old, old))
    assert not quiet._given_up(pic)
    assert quiet.fill([str(pic)], seconds=30) == 0 and quiet._given_up(pic)  # still broken: another day


def test_a_clip_that_takes_too_long_is_a_passing_problem(tmp_path, monkeypatch):
    """Reading its colours counts towards the time too."""
    from app.services import renderer

    given: list = []

    def run(cmd, timeout=None, *a, **k):
        given.append((cmd[0], timeout))
        return -1, "timed out"

    monkeypatch.setattr(renderer, "_run", run)
    with pytest.raises(TimeoutError):
        renderer.still_frame(tmp_path / "a.mp4", tmp_path / "a.jpg", timeout=5)
    assert [c for c, _ in given] == ["ffprobe", "ffmpeg"] and all(t is not None and t <= 5 for _, t in given)


@pytest.mark.parametrize("during", [True, False])
def test_a_file_deleted_while_its_copy_is_made_leaves_none(quiet, tmp_path, monkeypatch, during):
    pic = _save(tmp_path / "a.png", (900, 900))
    copies = [quiet.thumb_path(pic, s) for s in ("s", "m")]
    real = Image.Image.save

    def save(self, fp, *a, **k):
        if during and pic.exists():
            quiet.delete(pic)
        return real(self, fp, *a, **k)

    monkeypatch.setattr(Image.Image, "save", save)
    quiet.thumbnail(pic, "s")
    if not during:
        assert all(c.exists() for c in copies)
        quiet.delete(pic)
    assert not pic.exists() and not any(c.exists() for c in copies)


def test_what_belongs_to_no_file_is_tidied_once_a_day(quiet, tmp_path):
    kept, gone = (_save(tmp_path / f"{n}.png", (900, 900)) for n in ("kept", "gone"))
    assert quiet.fill([str(kept), str(gone)], seconds=30) == 2
    out = quiet._dir()
    half, fresh = out / ".half.tmp", out / ".fresh.tmp"
    half.touch()
    fresh.touch()
    old = time.time() - 7200
    for f in out.iterdir():
        if f != fresh:
            os.utime(f, (old, old))
    assert quiet.tidy([str(kept)]) == 3  # the two copies, and the half-made file
    assert fresh.exists() and not half.exists()
    assert all(quiet.thumb_path(kept, s).exists() and not quiet.thumb_path(gone, s).exists() for s in ("s", "m"))
    os.utime(fresh, (old, old))
    assert quiet.tidy([str(kept)]) == 0 and fresh.exists()  # not again today


def test_two_processes_do_not_fill_at_the_same_time(quiet, tmp_path, auth_client):
    from app.services.previews import _flock

    _picture(auth_client, _avatar(auth_client))
    lock = quiet._dir().parent / "thumbs.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _flock(lock) as got:  # as another process would
        assert got and quiet.fill_stored(seconds=30) == 0
    assert quiet.fill_stored(seconds=30) == 1
