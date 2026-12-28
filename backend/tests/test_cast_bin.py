"""Settings, "Recently deleted": a deleted character or scene can be put
back for 48 hours; after that its picture files go too."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from .conftest import make_png_bytes


def _member(c, kind="avatar", name="Maya", pictures=1) -> tuple[int, list[dict]]:
    path = "avatars" if kind == "avatar" else "ingredients"
    body = {"name": name, "description": "A painter"} if kind == "avatar" else {"name": name, "kind": "scene"}
    i = c.post(f"/api/{path}", json=body).json()["id"]
    for n in range(pictures):
        r = c.post(f"/api/{path}/{i}/assets", files={"file": ("h.png", make_png_bytes(color=(n * 40, 9, 9)), "image/png")},
                   data={"asset_type": "hero" if n == 0 else "other", "rights_confirmed": "true"})
        assert r.status_code < 300, r.text
    return i, _assets(c, kind, i)


def _assets(c, kind, i) -> list[dict]:
    return c.get(f"/api/{'avatars' if kind == 'avatar' else 'ingredients'}/{i}/assets").json()


def _files(ids) -> list[Path]:
    from app.db import SessionLocal
    from app.models import Asset

    with SessionLocal() as db:
        return [Path(db.get(Asset, i).file_path) for i in ids]


def _bin(c) -> list[dict]:
    r = c.get("/api/cast-bin")
    assert r.status_code == 200, r.text
    return r.json()


def _purge(hours: float) -> int:
    from app.db import SessionLocal
    from app.services import cast_bin

    with SessionLocal() as db:
        return cast_bin.purge(db, datetime.utcnow() + timedelta(hours=hours))


@pytest.mark.parametrize("kind", ["avatar", "ingredient"])
def test_it_comes_back_as_it_was(auth_client, kind):
    c = auth_client
    path = "avatars" if kind == "avatar" else "ingredients"
    key = "avatar_id" if kind == "avatar" else "ingredient_id"
    i, pics = _member(c, kind, pictures=2)
    host, _ = _member(c, "avatar", "Host")
    cast = [{"member_kind": kind, key: i, "role": "lead"}, {"member_kind": "avatar", "avatar_id": host, "role": "host"}]
    pid = c.post("/api/projects", json={"title": "Lake", "original_script": "one two three", "cast": cast,
                                        "primary_avatar_id": i if kind == "avatar" else host}).json()["id"]
    job = c.post("/api/studio/generate-image", json={"owner_kind": kind, "owner_id": i, "prompt": "a lake"}).json()["id"]
    assert c.post(f"/api/studio/jobs/{job}/save", json={}).status_code < 300
    kept = c.post("/api/studio/generate-image", json={"owner_kind": "none", "owner_id": 0, "prompt": "x"}).json()["id"]
    c.post("/api/studio/jobs/bulk-assign", json={"ids": [kept], "for_kind": kind, "for_id": i})
    member, pics = c.get(f"/api/{path}/{i}").json(), _assets(c, kind, i)
    files = _files([p["id"] for p in pics])
    project, jobs = c.get(f"/api/projects/{pid}").json(), [c.get(f"/api/studio/jobs/{j}").json() for j in (job, kept)]
    assert len(pics) == 3 and all(f.is_file() for f in files)

    assert c.delete(f"/api/{path}/{i}").status_code == 204
    assert c.get(f"/api/{path}/{i}").status_code == 404 and i not in [x["id"] for x in c.get(f"/api/{path}").json()
                                                                       ] and all(f.is_file() for f in files)
    assert c.get(f"/api/public-assets/{pics[0]['public_token']}").status_code == 404
    (gone,) = _bin(c)
    assert (gone["kind"], gone["ref_id"], gone["name"], gone["pictures"], gone["projects"]) == (kind, i, "Maya", 3, 1)
    assert gone["ingredient_kind"] == ("" if kind == "avatar" else "scene")
    left = datetime.fromisoformat(gone["gone_at"]) - datetime.fromisoformat(gone["deleted_at"])
    assert left == timedelta(hours=48)
    assert c.get(f"/api/cast-bin/{gone['id']}/picture").headers["content-type"].startswith("image/")

    assert c.post(f"/api/cast-bin/{gone['id']}/restore").status_code == 204
    assert _bin(c) == [] and c.get(f"/api/{path}/{i}").json() == member and _assets(c, kind, i) == pics
    again = c.get(f"/api/projects/{pid}").json()
    who = lambda p: sorted((m["member_kind"], m["avatar_id"], m["ingredient_id"], m["role"])  # noqa: E731
                           for m in p["cast_members"])
    assert who(again) == who(project) and again["primary_avatar_id"] == project["primary_avatar_id"]
    for was in jobs:
        now = c.get(f"/api/studio/jobs/{was['id']}").json()
        assert {k: (v, now[k]) for k, v in was.items() if now[k] != v and k != "updated_at"} == {}
    assert c.get(f"/api/public-assets/{pics[0]['public_token']}").status_code == 200
    assert c.post(f"/api/cast-bin/{gone['id']}/restore").status_code == 404


def test_what_was_changed_since_wins(auth_client):
    c = auth_client
    a, _ = _member(c)
    b, _ = _member(c, name="Zoe")
    pid = c.post("/api/projects", json={"title": "Lake", "original_script": "one two", "primary_avatar_id": a,
                                        "cast": [{"member_kind": "avatar", "avatar_id": a, "role": "host"}]}).json()["id"]
    gone_project = c.post("/api/projects", json={"title": "Old", "original_script": "one two", "cast": [
        {"member_kind": "avatar", "avatar_id": a, "role": "host"}]}).json()["id"]
    job = c.post("/api/studio/generate-image", json={"owner_kind": "none", "owner_id": 0, "prompt": "x"}).json()["id"]
    c.post("/api/studio/jobs/bulk-assign", json={"ids": [job], "for_kind": "avatar", "for_id": a})
    c.delete(f"/api/avatars/{a}")
    assert c.patch(f"/api/projects/{pid}", json={"primary_avatar_id": b}).status_code == 200
    assert c.delete(f"/api/projects/{gone_project}").status_code == 204
    c.post("/api/studio/jobs/bulk-assign", json={"ids": [job], "for_kind": "avatar", "for_id": b})
    assert c.post(f"/api/cast-bin/{_bin(c)[0]['id']}/restore").status_code == 204
    assert c.get(f"/api/projects/{pid}").json()["primary_avatar_id"] == b
    assert c.get(f"/api/studio/jobs/{job}").json()["for_avatar_id"] == b


def test_after_48_hours_the_files_go_but_for_what_is_still_used(auth_client):
    from app.db import SessionLocal
    from app.models import Asset, AssetGenerationJob
    from app.services import sweepers, thumbs

    c = auth_client
    a, pics = _member(c, pictures=3)
    other, theirs = _member(c, name="Zoe")
    own, shared, results = _files([p["id"] for p in pics])
    # Pictures saved from Studio long ago share their file.
    with SessionLocal() as db:
        db.get(Asset, theirs[0]["id"]).file_path = str(shared)
        db.add(AssetGenerationJob(owner_kind="none", owner_id=0, prompt="x", status="completed",
                                  result_path=str(results)))
        db.commit()
    small = thumbs.thumbnail(own, "s")
    c.delete(f"/api/avatars/{a}")
    assert _purge(47.9) == 0 and own.exists() and len(_bin(c)) == 1
    assert sweepers.run_once(now=datetime.utcnow() + timedelta(hours=48.1))["deleted_cast_gone"] == 1
    assert _bin(c) == [] and not own.exists() and small and not small.exists()
    assert shared.exists() and results.exists()


def test_a_shared_file_stays_while_something_in_the_bin_needs_it(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob

    c = auth_client
    a, pics = _member(c)
    (path,) = _files([pics[0]["id"]])
    with SessionLocal() as db:
        job = AssetGenerationJob(owner_kind="none", owner_id=0, prompt="x", status="completed", result_path=str(path))
        db.add(job)
        db.commit()
        job_id = job.id
    c.delete(f"/api/avatars/{a}")
    assert c.delete(f"/api/studio/jobs/{job_id}").status_code == 204
    assert path.exists()
    c.post(f"/api/cast-bin/{_bin(c)[0]['id']}/restore")
    assert c.get(f"/api/public-assets/{pics[0]['public_token']}").status_code == 200


def test_delete_now(auth_client):
    c = auth_client
    a, pics = _member(c, "ingredient", "Lake")
    (path,) = _files([pics[0]["id"]])
    c.delete(f"/api/ingredients/{a}")
    i = _bin(c)[0]["id"]
    assert c.delete(f"/api/cast-bin/{i}").status_code == 204 and not path.exists() and _bin(c) == []
    assert c.delete(f"/api/cast-bin/{i}").status_code == c.get(f"/api/cast-bin/{i}/picture").status_code == 404


def test_a_storyboard_shot_starts_from_its_picture_again(auth_client):
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot

    c = auth_client
    a, pics = _member(c)
    with SessionLocal() as db:
        db.add(VideoProject(id=900, title="Film"))
        db.add(VideoShot(id=901, project_id=900, prompt="a lake", first_frame_asset_id=pics[0]["id"]))
        db.commit()

    def start():
        with SessionLocal() as db:
            return db.get(VideoShot, 901).first_frame_asset_id

    c.delete(f"/api/avatars/{a}")
    assert start() == -pics[0]["id"]
    c.post(f"/api/cast-bin/{_bin(c)[0]['id']}/restore")
    assert start() == pics[0]["id"]


def test_not_while_a_video_with_it_is_being_made(auth_client):
    from app.db import SessionLocal
    from app.models import VideoProject

    c = auth_client
    a, _ = _member(c)
    pid = c.post("/api/projects", json={"title": "Lake", "original_script": "one two",
                                        "cast": [{"member_kind": "avatar", "avatar_id": a, "role": "host"}]}).json()["id"]
    with SessionLocal() as db:
        db.get(VideoProject, pid).status = "generating"
        db.commit()
    r = c.delete(f"/api/avatars/{a}")
    assert r.status_code == 409 and "Lake" in r.json()["detail"]
    assert c.get(f"/api/avatars/{a}").status_code == 200 and _bin(c) == []

    # Nor is it put back into one that is being made without it.
    def status(to):
        with SessionLocal() as db:
            db.get(VideoProject, pid).status = to
            db.commit()

    status("draft")
    assert c.delete(f"/api/avatars/{a}").status_code == 204
    status("generating")
    i = _bin(c)[0]["id"]
    r = c.post(f"/api/cast-bin/{i}/restore")
    assert r.status_code == 409 and "Lake" in r.json()["detail"] and len(_bin(c)) == 1
    status("draft")
    assert c.post(f"/api/cast-bin/{i}/restore").status_code == 204


def test_nor_while_a_video_with_only_its_picture_is_being_made(auth_client):
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot

    c = auth_client
    a, pics = _member(c)
    with SessionLocal() as db:
        db.add(VideoProject(id=900, title="Film", status="generating"))
        db.add(VideoShot(id=901, project_id=900, prompt="a lake", first_frame_asset_id=pics[0]["id"]))
        db.commit()

    def busy(on):
        with SessionLocal() as db:
            db.get(VideoProject, 900).status = "generating" if on else "draft"
            db.commit()

    assert c.delete(f"/api/avatars/{a}").status_code == 409 and _bin(c) == []
    busy(False)
    assert c.delete(f"/api/avatars/{a}").status_code == 204
    i = _bin(c)[0]["id"]
    busy(True)
    assert c.post(f"/api/cast-bin/{i}/restore").status_code == 409 and len(_bin(c)) == 1
    busy(False)
    assert c.post(f"/api/cast-bin/{i}/restore").status_code == 204


def test_not_while_a_model_is_trained_from_it(auth_client):
    from app.db import SessionLocal
    from app.models import CustomModel

    c = auth_client
    a, _ = _member(c)
    with SessionLocal() as db:
        db.add(CustomModel(id=70, name="Maya's voice", kind="voice_clone", owner_kind="avatar", owner_id=a,
                           status="training"))
        db.commit()
    assert c.delete(f"/api/avatars/{a}").status_code == 409 and _bin(c) == []
    with SessionLocal() as db:
        db.get(CustomModel, 70).status = "completed"
        db.commit()
    assert c.delete(f"/api/avatars/{a}").status_code == 204


def test_what_was_made_from_its_picture_is_linked_to_it_again(auth_client):
    c = auth_client
    a, pics = _member(c)
    r = c.post(f"/api/studio/assets/{pics[0]['id']}/upscale", json={"factor": 2})
    assert r.status_code < 300, r.text
    job = r.json()["id"]
    c.delete(f"/api/avatars/{a}")
    assert c.get(f"/api/studio/jobs/{job}").json()["source_asset_id"] is None
    c.post(f"/api/cast-bin/{_bin(c)[0]['id']}/restore")
    assert c.get(f"/api/studio/jobs/{job}").json()["source_asset_id"] == pics[0]["id"]


def test_the_adult_mark_does_not_come_back(auth_client, monkeypatch):
    from app.services import content_mode

    seen: list = []
    monkeypatch.setattr(content_mode, "set_avatar_adult_ok", lambda i, ok, **k: seen.append((i, ok)))
    a, _ = _member(auth_client)
    auth_client.delete(f"/api/avatars/{a}")
    auth_client.post(f"/api/cast-bin/{_bin(auth_client)[0]['id']}/restore")
    assert seen == [(a, False)]
