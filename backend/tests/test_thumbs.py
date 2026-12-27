"""Small copies of pictures and still images of clips, for Studio's tiles."""
from __future__ import annotations

import io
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
    # One that can't be read is tried once, and the time given is kept to.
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
