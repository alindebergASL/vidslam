"""Studio results made for nobody (owner_kind "none", owner_id 0): anything
can be made without a character or scene, worked on, and saved to someone
later; the content filter stays on where it can't be known whose picture
it is; a deleted character's results become nobody's."""
from __future__ import annotations

from datetime import datetime

import pytest

from .test_clip_cast_link import FORCED, NEW_PICTURE, _continued, _seen, _uploaded
from .test_frame_to_picture import _animated_from, _clip_row, _frame_of, _source

NOBODY = {"owner_kind": "none", "owner_id": 0}


def _job(client, job_id: int) -> dict:
    return client.get(f"/api/studio/jobs/{job_id}").json()


def _owner(job: dict) -> tuple:
    return job["owner_kind"], job["owner_id"]


def _made(client, kind="image", **body) -> dict:
    r = client.post(f"/api/studio/generate-{kind}", json={"owner_kind": "none", "prompt": "a quiet beach", **body})
    assert r.status_code == 202, r.text
    job = _job(client, r.json()["id"])
    assert job["status"] == "completed", job
    return job


def test_pictures_and_clips_need_no_cast(auth_client):
    """An empty Cast: a picture and a clip are made, listed under nobody,
    and run again for nobody."""
    assert auth_client.get("/api/avatars").json() == []
    picture, clip = _made(auth_client), _made(auth_client, "clip")
    for job in (picture, clip):
        assert _owner(job) == ("none", 0)
        again = auth_client.post(f"/api/studio/jobs/{job['id']}/retry", json={})
        assert again.status_code == 202, again.text
        assert _owner(again.json()) == ("none", 0)
    listed = auth_client.get("/api/studio/jobs", params=NOBODY).json()
    assert len(listed) == 4 and {_owner(j) for j in listed} == {("none", 0)}


def test_nobody_has_no_id(auth_client):
    r = auth_client.post("/api/studio/generate-image", json={"owner_kind": "none", "owner_id": 7, "prompt": "x"})
    assert r.status_code == 404
    r = auth_client.post("/api/studio/generate-image", json={"owner_kind": "avatar", "prompt": "x"})
    assert r.status_code == 404


@pytest.mark.parametrize("kind,shape", [("none", "9:16"), ("avatar", "9:16"), ("ingredient", "16:9")])
def test_the_automatic_shape(auth_client, monkeypatch, kind, shape):
    from app.services import image_settings

    owner = 0
    if kind == "avatar":
        owner = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    elif kind == "ingredient":
        owner = auth_client.post("/api/ingredients", json={"name": "Beach", "kind": "scene"}).json()["id"]
    asked = []
    real = image_settings.best_image_settings
    monkeypatch.setattr(image_settings, "best_image_settings",
                        lambda model, aspect: asked.append(aspect) or real(model, aspect))
    _made(auth_client, owner_kind=kind, owner_id=owner)
    assert asked == [shape]


def test_a_result_for_nobody_is_saved_to_someone_picked(auth_client):
    job = _made(auth_client)
    r = auth_client.post(f"/api/studio/jobs/{job['id']}/save", json={})
    assert r.status_code == 422 and "Pick a character or scene" in r.json()["detail"]
    assert _job(auth_client, job["id"])["status"] == "completed"
    bob = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    beach = auth_client.post("/api/ingredients", json={"name": "Beach", "kind": "scene"}).json()["id"]
    for kind, owner in (("avatar", bob), ("ingredient", beach)):
        r = auth_client.post(f"/api/studio/jobs/{job['id']}/save", json={"owner_kind": kind, "owner_id": owner})
        assert r.status_code == 200, r.text
    r = auth_client.post("/api/studio/jobs/bulk-save", json={"ids": [job["id"]], **NOBODY})
    assert r.status_code == 422
    # Saving makes a copy: the result itself is still nobody's.
    assert _owner(_job(auth_client, job["id"])) == ("none", 0)


def test_what_is_made_from_nobodys_video_is_nobodys_and_filtered(auth_client, tmp_path):
    up = _uploaded(auth_client, tmp_path, 0, "none")
    assert _owner(up) == ("none", 0)
    frame = _frame_of(auth_client, up["id"])
    joined = auth_client.post("/api/studio/join-clips", json={"job_ids": [up["id"], _clip_row(tmp_path, 0, owner_kind="none")]})
    assert joined.status_code == 202, joined.text
    ref, cont = _continued(auth_client, up["id"])
    assert _seen(ref) == FORCED
    for job_id in (frame, joined.json()["id"], cont["id"], cont["options"]["join_job_id"]):
        assert _owner(_job(auth_client, job_id)) == ("none", 0)
    assert _seen(_animated_from(auth_client, frame, 0, "none")) == FORCED
    assert _seen(_animated_from(auth_client, _made(auth_client)["id"], 0, "none")) == NEW_PICTURE


def test_a_deleted_characters_results_become_nobodys(auth_client, tmp_path):
    """They could no longer be run again, and on SQLite the next character
    got the id and the results with it. The filter sees them as before."""
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline

    bob = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    anna = auth_client.post("/api/avatars", json={"name": "Anna"}).json()["id"]
    picture = _made(auth_client, owner_kind="avatar", owner_id=bob)
    hers = _made(auth_client, owner_kind="avatar", owner_id=anna)
    up = _uploaded(auth_client, tmp_path, bob)
    frame = _frame_of(auth_client, up["id"])
    assert _source(frame) == (bob, None)
    then = datetime(2026, 1, 2, 3, 4, 5)
    with SessionLocal() as db:
        db.query(models.AssetGenerationJob).update({models.AssetGenerationJob.updated_at: then})
        db.commit()
    assert auth_client.delete(f"/api/avatars/{bob}").status_code == 204
    for job_id in (picture["id"], up["id"], frame):
        assert _owner(_job(auth_client, job_id)) == ("none", 0)
        with SessionLocal() as db:
            assert db.get(models.AssetGenerationJob, job_id).updated_at == then
    assert _owner(_job(auth_client, hers["id"])) == ("avatar", anna)
    assert _source(frame) == (pipeline.UNKNOWN_CAST, None)
    assert auth_client.post(f"/api/studio/jobs/{picture['id']}/retry", json={}).status_code == 202
