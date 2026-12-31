"""Studio's "Upload photos": a photo from the owner's device kept as a
Studio picture, for nobody unless someone is named, once the picture
safety check has seen it."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from .test_image_ops import _avatar, _open

JOBS = "/api/studio/jobs"


def _photo(size=(90, 60), fmt="JPEG", color=(200, 80, 40), **kw) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt, **kw)
    return buf.getvalue()


def _upload(client, data: bytes = b"", name="beach.jpg", content_type="image/jpeg", **fields):
    return client.post("/api/studio/upload-photo", files={"file": (name, data or _photo(), content_type)}, data=fields)


def _count() -> int:
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        return db.query(models.AssetGenerationJob).count()


def _files() -> int:
    from app.config import get_settings

    return len(list((get_settings().data_path / "studio" / "images").glob("*")))


def test_a_photo_for_nobody_is_an_unsorted_studio_picture(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.providers import mock_chat

    exif = Image.Exif()
    exif[0x010F] = "Phone maker"
    exif[0x0112] = 6  # turned: shown upright
    r = _upload(auth_client, _photo(exif=exif))
    assert r.status_code == 201, r.text
    job = r.json()
    assert (job["status"], job["output_kind"], job["operation"]) == ("completed", "image", "upload_image")
    assert (job["owner_kind"], job["owner_id"], job["folder_id"]) == ("none", 0, None)
    assert (job["label"], job["prompt"], job["options"]) == ("beach.jpg", "", {"upload": "beach.jpg"})
    assert job["batch_ids"] == [job["id"]] and job["cost_usd"] is None
    img = _open(job["result_path"])
    assert img.format == "JPEG" and img.size == (60, 90) and not dict(img.getexif())
    assert (job["result_width"], job["result_height"]) == (60, 90)
    assert mock_chat.PICTURE_CALLS == [0] and mock_chat.PICTURE_EXPLICIT_CALLS == []
    # Found by its name, listed as unsorted, shown, and no "ready" message.
    assert [j["id"] for j in auth_client.get(JOBS, params={"q": "beach"}).json()] == [job["id"]]
    assert [j["id"] for j in auth_client.get(JOBS, params={"unsorted": True}).json()] == [job["id"]]
    assert auth_client.get(f"{JOBS}/{job['id']}/preview").status_code == 200
    with SessionLocal() as db:
        assert db.query(models.Event).filter(models.Event.entity_type == "studio_job").count() == 0
    r = auth_client.post(f"{JOBS}/{job['id']}/retry")
    assert r.status_code == 409 and "upload it again" in r.json()["detail"]


def test_it_goes_to_the_folder_and_the_one_it_is_for(auth_client):
    aid = _avatar(auth_client)
    folder = auth_client.post("/api/studio/folders", json={"name": "Trip"}).json()["id"]
    job = _upload(auth_client, owner_kind="avatar", owner_id=str(aid), folder_id=str(folder)).json()
    assert (job["owner_kind"], job["owner_id"], job["folder_id"]) == ("avatar", aid, folder)
    assert _upload(auth_client, folder_id="999").status_code == 404
    assert _upload(auth_client, owner_kind="avatar", owner_id="999").status_code == 404
    assert _count() == 1


def test_it_can_be_changed_animated_enlarged_and_saved(auth_client):
    aid = _avatar(auth_client)
    pid = _upload(auth_client).json()["id"]
    r = auth_client.post(f"{JOBS}/{pid}/upscale", json={"factor": 2})
    assert r.status_code == 202, r.text
    assert auth_client.get(f"{JOBS}/{r.json()['id']}").json()["status"] == "completed"
    r = auth_client.post(f"{JOBS}/{pid}/save", json={"owner_kind": "avatar", "owner_id": aid})
    assert r.status_code in (200, 201), r.text
    r = auth_client.post("/api/studio/generate-clip", json={
        "owner_kind": "none", "prompt": "waves roll in", "first_frame_job_id": pid})
    assert r.status_code == 202, r.text
    r = auth_client.post(f"{JOBS}/{pid}/change", json={"prompt": "make the sky orange"})
    assert r.status_code == 202, r.text


def test_it_keeps_the_content_filter_as_a_frame_of_an_uploaded_video_does(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline

    aid = _avatar(auth_client)
    nobody = _upload(auth_client).json()["id"]
    theirs = _upload(auth_client, owner_kind="avatar", owner_id=str(aid)).json()["id"]
    with SessionLocal() as db:
        for jid, who in ((nobody, pipeline.UNKNOWN_CAST), (theirs, aid)):
            source = pipeline.studio_cast_source(db, db.get(models.AssetGenerationJob, jid))
            assert source == (who, None)
            assert pipeline.avatar_adult_ok(*source, {aid: frozenset({1})}) is False


@pytest.mark.parametrize("reply, status, says", [
    ({"minor": True, "reason": "A child."}, 422, "under 18"),
    ("declined", 422, "declined"),
    (RuntimeError("down"), 503, "couldn't look at this photo"),
    ({"minor": None, "reason": "no picture"}, 503, "couldn't look at this photo"),
])
def test_refused_or_unchecked_photos_are_not_kept(auth_client, reply, status, says):
    from app.providers import mock_chat
    from app.providers.openrouter_chat import ModelDeclined

    before = _files()
    mock_chat.PICTURE_REPLY = ModelDeclined("no") if reply == "declined" else reply
    r = _upload(auth_client)
    assert r.status_code == status and says in r.json()["detail"], r.text
    assert "frame" not in r.json()["detail"] and "video" not in r.json()["detail"]
    assert _count() == 0 and _files() == before


def test_clean_deployment_also_asks_whether_it_is_explicit(auth_client, monkeypatch):
    from app.providers import mock_chat

    from .test_adult_features_off import _clean

    _clean(monkeypatch)
    assert _upload(auth_client).status_code == 201
    assert len(mock_chat.PICTURE_EXPLICIT_CALLS) == 1
    for reply, status, says in (({"explicit": True, "reason": "Nudity."}, 422, "This photo was refused"),
                                (RuntimeError("down"), 503, "couldn't look at this photo")):
        mock_chat.PICTURE_EXPLICIT_REPLY = reply
        r = _upload(auth_client, _photo(color=(1, 2, 3)))
        assert r.status_code == status and says in r.json()["detail"], r.text
    assert _count() == 1


def test_only_pictures_and_nothing_is_asked_about_the_rest(auth_client):
    from app.providers import mock_chat

    assert _upload(auth_client, b"hello", "notes.txt", "text/plain").status_code == 400
    assert _upload(auth_client, b"hello", "fake.jpg").status_code == 400
    assert _upload(auth_client, b"\0\0\0\x18ftypmp42", "clip.mp4", "video/mp4").status_code == 400
    assert mock_chat.PICTURE_CALLS == [] and _count() == 0


def test_past_the_budget_nothing_is_read_or_checked(auth_client, monkeypatch):
    from fastapi import HTTPException

    from app.api import studio
    from app.providers import mock_chat

    def guard():
        raise HTTPException(402, "Monthly budget reached")

    monkeypatch.setattr(studio, "budget_guard", guard)
    assert _upload(auth_client).status_code == 402
    assert mock_chat.PICTURE_CALLS == [] and _count() == 0


def test_a_days_photos_fit_in_the_limit_without_using_up_the_one_for_generating(auth_client, monkeypatch):
    from app import config

    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    config.get_settings.cache_clear()
    data = _photo(size=(8, 8))
    codes = [_upload(auth_client, data).status_code for _ in range(30)]
    assert set(codes) == {201}
    r = auth_client.post("/api/studio/generate-image", json={"owner_kind": "none", "prompt": "a lake"})
    assert r.status_code == 202, r.text


def test_an_iphone_photo_becomes_a_jpeg(auth_client):
    pillow_heif = pytest.importorskip("pillow_heif")

    buf = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (64, 48), (10, 120, 200))).save(buf, format="HEIF")
    r = _upload(auth_client, buf.getvalue(), "IMG_0001.HEIC", "image/heic")
    assert r.status_code == 201, r.text
    assert Path(r.json()["result_path"]).suffix == ".jpg" and _open(r.json()["result_path"]).size == (64, 48)
