"""Download as: the stored file stays as it is, and a picture can also be
had as a JPG or PNG."""
from __future__ import annotations

import io
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image, ImageCms

from .test_studio_folders import _made


def _bytes(img: Image.Image, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def _picture(client, raw: bytes, ext: str, **values) -> int:
    from app import models
    from app.db import SessionLocal
    from app.services import storage

    job = _made(client)
    with SessionLocal() as db:
        j = db.get(models.AssetGenerationJob, job)
        j.result_path = str(storage.save_generated_bytes(raw, extension=ext, subdir_name="t"))
        for k, v in values.items():
            setattr(j, k, v)
        db.commit()
    return job


def _get(client, job: int, ext: str = ""):
    return client.get(f"/api/studio/jobs/{job}/preview" + (f"?as={ext}" if ext else ""))


def test_a_webp_can_be_had_as_it_is_or_as_jpg_or_png(auth_client):
    raw = _bytes(Image.new("RGB", (90, 160), (200, 40, 30)), "WEBP", lossless=True)
    job = _picture(auth_client, raw, "webp")
    r = _get(auth_client, job)
    assert (r.content, r.headers["content-type"]) == (raw, "image/webp")
    for ext, mime, fmt in (("jpg", "image/jpeg", "JPEG"), ("png", "image/png", "PNG")):
        r = _get(auth_client, job, ext)
        assert (r.status_code, r.headers["content-type"]) == (200, mime)
        img = Image.open(io.BytesIO(r.content))
        assert (img.format, img.size) == (fmt, (90, 160))
        assert all(abs(a - b) <= 3 for a, b in zip(img.convert("RGB").getpixel((40, 80)), (200, 40, 30), strict=True))
    assert _get(auth_client, job).content == raw, "converting leaves the stored file alone"


def test_the_type_it_already_is_is_the_stored_file(auth_client):
    raw = _bytes(Image.new("RGB", (40, 30), "blue"), "JPEG", quality=60)
    job = _picture(auth_client, raw, "jpg")
    assert _get(auth_client, job, "jpg").content == raw


def test_see_through_stays_in_a_png_and_is_white_in_a_jpg(auth_client):
    img = Image.new("RGBA", (40, 30), (0, 0, 0, 0))
    img.paste((10, 200, 10, 255), (0, 0, 20, 30))
    job = _picture(auth_client, _bytes(img, "WEBP", lossless=True), "webp")
    png = Image.open(io.BytesIO(_get(auth_client, job, "png").content))
    assert png.mode == "RGBA" and png.getpixel((30, 10))[3] == 0 and png.getpixel((5, 10)) == (10, 200, 10, 255)
    jpg = Image.open(io.BytesIO(_get(auth_client, job, "jpg").content))
    assert min(jpg.getpixel((35, 10))) >= 250


def test_a_colour_profile_is_kept(auth_client):
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw = _bytes(Image.new("RGB", (40, 30), "red"), "WEBP", icc_profile=profile)
    job = _picture(auth_client, raw, "webp")
    for ext in ("jpg", "png"):
        assert Image.open(io.BytesIO(_get(auth_client, job, ext).content)).info["icc_profile"] == profile


@pytest.mark.parametrize("mode", ["L", "P", "CMYK"])
def test_other_kinds_of_picture_convert(auth_client, mode):
    fmt, ext, to = ("JPEG", "jpg", "png") if mode == "CMYK" else ("PNG", "png", "jpg")
    job = _picture(auth_client, _bytes(Image.new("RGB", (40, 30), "white").convert(mode), fmt), ext)
    r = _get(auth_client, job, to)
    assert r.status_code == 200 and min(Image.open(io.BytesIO(r.content)).convert("RGB").getpixel((5, 5))) >= 250


def test_what_cannot_be_converted_says_so(auth_client):
    clip = _picture(auth_client, b"\0" * 64, "mp4", output_kind="video")
    r = _get(auth_client, clip, "jpg")
    assert (r.status_code, r.json()["detail"]) == (400, "Only pictures can be converted")
    whole = _bytes(Image.effect_noise((200, 200), 60), "PNG")
    for raw in (b"not a picture", whole[: len(whole) // 2]):
        assert _get(auth_client, _picture(auth_client, raw, "png"), "jpg").status_code == 400
    assert _get(auth_client, clip, "gif").status_code == 422
    assert _get(auth_client, 999, "jpg").status_code == 404


def test_pictures_are_converted_one_at_a_time(tmp_path, monkeypatch):
    from app.services import pictures

    path = tmp_path / "a.webp"
    path.write_bytes(_bytes(Image.new("RGB", (40, 30), "blue"), "WEBP"))
    now, most, opened = [], [], pictures.open_image

    def slow(raw):
        now.append(1)
        most.append(len(now))
        time.sleep(0.03)
        try:
            return opened(raw)
        finally:
            now.pop()

    monkeypatch.setattr(pictures, "open_image", slow)
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda _: pictures.converted_image(path, "png")[1], range(4)))
    assert (done, max(most)) == (["image/png"] * 4, 1)
    # A picture that can't be converted doesn't block the next one.
    bad = tmp_path / "bad.webp"
    bad.write_bytes(b"no")
    with pytest.raises(pictures.UploadError):
        pictures.converted_image(bad, "png")
    assert pictures.converted_image(path, "jpg")[1] == "image/jpeg"


def test_a_cast_picture_too(auth_client):
    bob = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    raw = _bytes(Image.new("RGB", (64, 48), "green"), "WEBP")
    a = auth_client.post(f"/api/avatars/{bob}/assets", data={"rights_confirmed": "true"},
                         files={"file": ("a.webp", raw, "image/webp")}).json()
    url = f"/api/assets/{a['id']}/preview"
    assert auth_client.get(url).headers["content-type"] == "image/webp"
    r = auth_client.get(f"{url}?as=png")
    assert r.headers["content-type"] == "image/png" and Image.open(io.BytesIO(r.content)).size == (64, 48)
    auth_client.cookies.clear()
    assert auth_client.get(f"{url}?as=png").status_code == 401
