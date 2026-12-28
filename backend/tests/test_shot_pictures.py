"""A still picture of a storyboard shot, made and chosen before its clip is
paid for: the clip starts from exactly that picture."""
from __future__ import annotations

import pytest

from .conftest import make_png_bytes


@pytest.fixture
def submits(monkeypatch):
    """Every clip sent to the (mock) video provider: its keyword arguments."""
    from app.providers import mock_video

    seen: list[dict] = []
    real = mock_video.MockVideoProvider.submit

    def submit(self, **kw):
        seen.append(kw)
        return real(self, **kw)

    monkeypatch.setattr(mock_video.MockVideoProvider, "submit", submit)
    return seen


def _planned(client, title="Lake film") -> tuple[int, int]:
    """(project, Cast picture)"""
    aid = client.post("/api/avatars", json={"name": "Maya"}).json()["id"]
    asset = client.post(
        f"/api/avatars/{aid}/assets", files={"file": ("h.png", make_png_bytes(), "image/png")},
        data={"asset_type": "hero", "rights_confirmed": "true"}).json()["id"]
    pid = client.post("/api/projects", json={
        "title": title, "original_script": "one two three four five", "cta_text": "Go",
        "cast": [{"member_kind": "avatar", "avatar_id": aid, "role": "host"}]}).json()["id"]
    assert client.post(f"/api/projects/{pid}/generate-plan").status_code == 202
    return pid, asset


def _shots(client, pid) -> list[dict]:
    return client.get(f"/api/projects/{pid}").json()["shots"]


def _shot(client, pid) -> dict:
    return next(s for s in _shots(client, pid) if s["shot_type"] not in ("talking_head", "end_card"))


def _make(client, pid, sid, **body) -> dict:
    r = client.post(f"/api/projects/{pid}/shots/{sid}/pictures", json=body)
    assert r.status_code == 202, r.text
    return client.get(f"/api/studio/jobs/{r.json()['id']}").json()


def _choose(client, pid, sid, **body):
    return client.put(f"/api/projects/{pid}/shots/{sid}/picture", json=body)


def _sent_for(submits, shot) -> list[dict]:
    return [k for k in submits if k["prompt"] == shot["prompt"]]


def test_the_clip_starts_from_the_chosen_picture(auth_client, submits):
    pid, asset = _planned(auth_client)
    shot = _shot(auth_client, pid)
    first = _make(auth_client, pid, shot["id"])
    assert first["status"] == "completed" and first["label"] == f"Shot {shot['shot_order']}"
    assert first["prompt"] == shot["prompt"] and first["aspect_ratio"] == "9:16"
    assert first["reference_asset_ids"] == [asset]  # the character is in the picture
    second = _make(auth_client, pid, shot["id"], prompt="The lake, at dusk")
    assert second["prompt"] == "The lake, at dusk"
    listed = auth_client.get(f"/api/projects/{pid}/shots/{shot['id']}/pictures").json()
    assert [j["id"] for j in listed] == [second["id"], first["id"]]
    assert submits == [] and _shot(auth_client, pid)["start_picture"] is None  # nothing chosen, no clip bought

    out = _choose(auth_client, pid, shot["id"], studio_job_id=second["id"]).json()
    assert out["start_picture"] == {"kind": "studio", "id": second["id"], "missing": False,
                                    "url": f"/api/studio/jobs/{second['id']}/preview"}
    assert out["prompt"] == shot["prompt"]
    assert auth_client.post(f"/api/projects/{pid}/generate-video").status_code == 202
    (sent,) = _sent_for(submits, shot)
    assert sent["reference_strategy"] == "frame_images"
    (ref,) = sent["references"]
    assert ref.frame_type == "first_frame" and ref.url
    others = [k for k in submits if k is not sent]
    assert others and all(k["reference_strategy"] != "frame_images" or
                          not any(r.name == "first frame" for r in k["references"]) for k in others)
    done = _shot(auth_client, pid)
    assert done["status"] == "completed" and done["clip_stale"] is False


def test_changing_the_picture_makes_the_clip_out_of_date_and_back(auth_client, submits):
    pid, asset = _planned(auth_client)
    shot = _shot(auth_client, pid)
    assert auth_client.post(f"/api/projects/{pid}/generate-video").status_code == 202
    assert _shot(auth_client, pid)["clip_stale"] is False
    pic = _make(auth_client, pid, shot["id"])
    assert _shot(auth_client, pid)["clip_stale"] is False  # made, not chosen
    assert _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"]).json()["clip_stale"] is True
    row = next(r for r in auth_client.get(f"/api/projects/{pid}/render-plan").json()["shots"] if r["id"] == shot["id"])
    assert row["action"] == "generate"
    assert _choose(auth_client, pid, shot["id"]).json()["clip_stale"] is False  # without it again: the clip fits
    assert _choose(auth_client, pid, shot["id"], asset_id=asset).json()["start_picture"]["kind"] == "asset"

    before = len(submits)
    assert auth_client.post(f"/api/projects/{pid}/shots/{shot['id']}/regenerate").status_code == 202
    (sent,) = submits[before:]
    assert [r.role for r in sent["references"]] == ["character"]  # a Cast picture stays that character's
    assert _shot(auth_client, pid)["clip_stale"] is False


def test_a_shot_without_a_picture_keeps_its_old_fingerprint(auth_client):
    """Clips made before shots had pictures aren't bought again."""
    from app.db import SessionLocal
    from app.models import VideoShot
    from app.services import fingerprints

    pid, _ = _planned(auth_client)
    sid = _shot(auth_client, pid)["id"]
    with SessionLocal() as db:
        shot = db.get(VideoShot, sid)
        assert fingerprints.video_fingerprint(shot.project, shot) == fingerprints._digest({
            "kind": "video", "prompt": shot.prompt, "avoid": shot.negative_prompt or "",
            "references": fingerprints.reference_ids(shot.project, shot), "strategy": shot.reference_strategy,
            "model": "", "duration": round(float(shot.duration_seconds), 3)})


def test_a_deleted_picture_stops_the_video_before_anything_is_paid(auth_client, submits):
    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    assert auth_client.delete(f"/api/studio/jobs/{pic['id']}").status_code == 204
    assert _shot(auth_client, pid)["start_picture"]["missing"] is True
    assert auth_client.get(f"/api/projects/{pid}/shots/{shot['id']}/pictures").json() == []
    said = f"Shot {shot['shot_order']}'s picture was deleted"
    for path in ("generate-video?force=true", f"shots/{shot['id']}/regenerate"):
        r = auth_client.post(f"/api/projects/{pid}/{path}")
        assert r.status_code == 409 and said in r.json()["detail"], r.text
    r = auth_client.post(f"/api/projects/{pid}/shots/regenerate-bulk", json={"shot_ids": [shot["id"]]})
    assert r.status_code == 409 and said in r.json()["detail"]
    assert submits == []
    _choose(auth_client, pid, shot["id"])
    assert auth_client.post(f"/api/projects/{pid}/generate-video").status_code == 202


def test_a_clip_made_from_a_picture_deleted_since_is_kept(auth_client, submits):
    pid, asset = _planned(auth_client)
    shot = _shot(auth_client, pid)
    _choose(auth_client, pid, shot["id"], asset_id=asset)
    assert auth_client.post(f"/api/projects/{pid}/generate-video").status_code == 202
    bought = len(_sent_for(submits, shot))
    assert auth_client.delete(f"/api/assets/{asset}").status_code == 204
    now = _shot(auth_client, pid)
    assert now["start_picture"] == {"kind": "asset", "id": asset, "missing": True, "url": ""}
    assert now["clip_stale"] is False
    # A new picture that gets the old one's number isn't taken for it.
    aid = auth_client.get("/api/avatars").json()[0]["id"]
    auth_client.post(f"/api/avatars/{aid}/assets", files={"file": ("n.png", make_png_bytes(), "image/png")},
                     data={"asset_type": "hero", "rights_confirmed": "true"})
    assert _shot(auth_client, pid)["start_picture"]["missing"] is True
    assert len(_sent_for(submits, shot)) == bought


def test_a_picture_deleted_after_the_check_fails_that_shot_in_plain_words(auth_client, submits):
    from app.db import SessionLocal
    from app.models import VideoShot
    from app.services import pipeline

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    auth_client.delete(f"/api/studio/jobs/{pic['id']}")
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        with pytest.raises(ValueError, match="picture was deleted"):
            pipeline.submit_shot_clip(db, row.project, row)
    now = _shot(auth_client, pid)
    assert now["status"] == "failed" and "picture was deleted" in now["error"] and submits == []


def test_a_model_that_cannot_start_from_a_picture_is_refused(auth_client, monkeypatch, submits):
    from app import providers
    from app.providers.base import VideoCapabilities

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    monkeypatch.setattr(providers, "video_capabilities", lambda m: VideoCapabilities(durations=[5], first_frame=False))
    r = auth_client.post(f"/api/projects/{pid}/generate-video")
    assert r.status_code == 409 and "Choose another model for the shot" in r.json()["detail"]
    _choose(auth_client, pid, shot["id"])
    r = _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    assert r.status_code == 422 and "can't start from a picture" in r.json()["detail"]
    assert submits == []


def test_a_waiting_clip_whose_shot_got_such_a_model_is_not_sent(auth_client, monkeypatch, submits):
    """Its clip waited for credit, so no check ran when the model was changed."""
    from app import providers
    from app.db import SessionLocal
    from app.models import VideoJob, VideoShot
    from app.providers.base import VideoCapabilities
    from app.services import pipeline

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    monkeypatch.setattr(providers, "video_capabilities", lambda m: VideoCapabilities(durations=[5], first_frame=False))
    with SessionLocal() as db:
        # As the credit check leaves it before asking for the clip again.
        old = VideoJob(project_id=pid, ref_id=shot["id"], purpose="shot", provider="openrouter", status="failed",
                       context_json={"after": "none", "fingerprint": "before the model was changed"})
        db.add(old)
        db.commit()
        pipeline.make_waiting_clip_again(db, old, {})
    now = _shot(auth_client, pid)
    assert now["status"] == "failed" and "Choose another model for the shot" in now["error"]
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        with pytest.raises(ValueError, match="starts from a picture"):
            pipeline.submit_shot_clip(db, row.project, row)
    assert submits == []


def test_which_shots_and_pictures_are_allowed(auth_client, monkeypatch):
    pid, asset = _planned(auth_client)
    shot = _shot(auth_client, pid)
    talking = auth_client.post(f"/api/projects/{pid}/shots", json={"shot_type": "talking_head", "prompt": "She talks"}
                               ).json()["shot"]
    r = _choose(auth_client, pid, talking["id"], asset_id=asset)
    assert r.status_code == 409 and "talking shot" in r.json()["detail"]
    end = next((s for s in _shots(auth_client, pid) if s["shot_type"] == "end_card"), None)
    if end:
        assert auth_client.post(f"/api/projects/{pid}/shots/{end['id']}/pictures", json={}).status_code == 409
    assert _choose(auth_client, pid, shot["id"], asset_id=asset, studio_job_id=1).status_code == 422
    assert _choose(auth_client, pid, shot["id"], studio_job_id=9999).status_code == 404
    clip = auth_client.post("/api/studio/generate-clip", json={"owner_kind": "none", "prompt": "a lake"}).json()["id"]
    assert _choose(auth_client, pid, shot["id"], studio_job_id=clip).status_code == 422
    assert auth_client.post(f"/api/projects/{pid}/shots/{shot['id']}/pictures", json={"prompt": "  "}
                            ).status_code == 422
    assert auth_client.get(f"/api/projects/{pid + 1}/shots/{shot['id']}/pictures").status_code == 404

    from app.services import pipeline

    monkeypatch.setattr(pipeline, "busy_reason", lambda db, p: "Wait.")
    r = _choose(auth_client, pid, shot["id"], asset_id=asset)
    assert r.status_code == 409 and r.json()["detail"].startswith("A shot's picture can't be changed")


def test_the_tries_go_in_a_folder_named_after_the_video(auth_client):
    from app.services import minor_check
    from app.services.safety import UnsafeScriptError

    pid, _ = _planned(auth_client, title="Lake   film")
    shot = _shot(auth_client, pid)

    def refuse(*a, **kw):
        raise UnsafeScriptError("no")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(minor_check, "check_generation", refuse)
        r = auth_client.post(f"/api/projects/{pid}/shots/{shot['id']}/pictures", json={})
    assert r.status_code == 422
    assert auth_client.get("/api/studio/folders").json()["folders"] == []  # refused: no picture, no folder
    a, b = _make(auth_client, pid, shot["id"]), _make(auth_client, pid, shot["id"])
    out = auth_client.get("/api/studio/folders").json()
    assert [(f["name"], f["count"]) for f in out["folders"]] == [("Lake film", 2)] and out["unsorted"] == 0
    assert a["folder_id"] == b["folder_id"] == out["folders"][0]["id"]


def test_a_copy_of_the_shot_keeps_its_picture(auth_client):
    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    copy = auth_client.post(f"/api/projects/{pid}/shots/{shot['id']}/duplicate").json()["shot"]
    assert copy["start_picture"]["id"] == pic["id"]
    assert [j["id"] for j in auth_client.get(f"/api/projects/{pid}/shots/{copy['id']}/pictures").json()] == [pic["id"]]


def test_migration_0016_adds_the_picture_and_goes_back(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import inspect, text

    from app import config
    from app import db as dbmod

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    dbmod.reset_engine(url)
    cfg = dbmod._alembic_config()
    command.upgrade(cfg, "head")
    from app import models

    with dbmod.SessionLocal() as db:
        db.add(models.VideoProject(id=1, title="Old"))
        db.add(models.VideoShot(id=1, project_id=1, prompt="a lake", first_frame_job_id=3))
        db.commit()
    command.downgrade(cfg, "0015")
    new = {"first_frame_job_id", "first_frame_asset_id", "picture_job_ids_json"}
    assert not new & {c["name"] for c in inspect(dbmod.engine).get_columns("video_shots")}
    command.upgrade(cfg, "head")
    with dbmod.engine.begin() as conn:
        assert conn.execute(text("SELECT prompt, first_frame_job_id FROM video_shots")).all() == [("a lake", None)]


def test_a_picture_chosen_from_studios_bin_leaves_it(auth_client):
    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    job = _make(auth_client, pid, shot["id"])["id"]
    auth_client.post("/api/studio/jobs/bulk-bin", json={"ids": [job], "binned": True})
    assert _choose(auth_client, pid, shot["id"], studio_job_id=job).status_code == 200
    assert auth_client.get(f"/api/studio/jobs/{job}").json()["binned_at"] is None
