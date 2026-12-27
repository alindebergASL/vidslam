"""A clip that starts from a picture is checked with the words behind that
picture, as one request: "Animate this" in Studio, a storyboard shot, and
pictures saved to the Cast."""
from __future__ import annotations

import pytest

from .test_image_ops import _avatar, _upload
from .test_picture_change import POSE, TEEN, WOMAN, _change, _done, _made, sent  # noqa: F401 — fixture
from .test_shot_pictures import _choose, _make, _planned, _shot, submits  # noqa: F401 — fixture

CALM = "the camera drifts slowly"


def _scene(client) -> int:
    return client.post("/api/ingredients", json={"name": "Beach", "kind": "scene"}).json()["id"]


def _animate(client, prompt: str, **start):
    return client.post("/api/studio/generate-clip", json={
        "owner_kind": "none", "owner_id": 0, "output_kind": "video_clip", "prompt": prompt, **start})


def _save_to_scene(client, job_id: int, scene: int) -> int:
    r = client.post(f"/api/studio/jobs/{job_id}/save", json={"owner_kind": "ingredient", "owner_id": scene})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_animate_this_is_checked_with_the_pictures_own_words(auth_client, submits):  # noqa: F811
    aid = _avatar(auth_client)
    teen, woman = _made(auth_client, aid, TEEN), _made(auth_client, aid, WOMAN)
    r = _animate(auth_client, POSE, first_frame_job_id=teen["id"])
    assert r.status_code == 422 and "minor" in r.json()["detail"].lower(), r.text
    assert submits == []
    # The same words on a picture of an adult are an ordinary request.
    assert _animate(auth_client, POSE, first_frame_job_id=woman["id"]).status_code == 202
    assert submits[-1]["references"][0].cast_picture is False
    # A harmless clip of the first picture is made, with the provider's own content check on.
    r = _animate(auth_client, CALM, first_frame_job_id=teen["id"])
    assert r.status_code == 202, r.text
    ref = submits[-1]["references"][0]
    assert (ref.frame_type, ref.cast_picture, ref.adult_ok) == ("first_frame", True, False)
    # Run again with other words.
    assert auth_client.post(f"/api/studio/jobs/{r.json()['id']}/retry", json={"prompt": POSE}).status_code == 422
    assert len(submits) == 2


def test_a_queued_clip_is_checked_again_before_it_is_sent(auth_client, submits):  # noqa: F811
    from app.db import SessionLocal
    from app.models import AssetGenerationJob
    from app.services import pipeline
    from app.services.safety import UnsafeScriptError

    aid = _avatar(auth_client)
    teen = _made(auth_client, aid, TEEN)
    with SessionLocal() as db:
        clip = AssetGenerationJob(owner_kind="none", owner_id=0, output_kind="video_clip", prompt=POSE,
                                  first_frame_job_id=teen["id"], status="pending")
        db.add(clip)
        db.commit()
        with pytest.raises(UnsafeScriptError):
            pipeline.run_studio_job(db, clip.id)
        assert db.get(AssetGenerationJob, clip.id).status == "failed"
    assert submits == []


def test_a_picture_saved_to_a_scene_keeps_its_words(auth_client, sent, submits):  # noqa: F811
    """Also once the Studio result it was saved from is deleted."""
    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen, woman = _made(auth_client, aid, TEEN), _made(auth_client, aid, WOMAN)
    saved, adult = (_save_to_scene(auth_client, j["id"], scene) for j in (teen, woman))
    for deleted in (False, True):
        if deleted:
            assert auth_client.delete(f"/api/studio/jobs/{teen['id']}").status_code == 204
        assert _animate(auth_client, POSE, first_frame_asset_id=saved).status_code == 422
        assert _change(auth_client, "assets", saved, prompt=POSE).status_code == 422
    assert _animate(auth_client, POSE, first_frame_asset_id=adult).status_code == 202
    assert submits[-1]["references"][0].cast_picture is False
    _done(auth_client, _change(auth_client, "assets", saved, prompt="make the sky stormy"))
    assert sent[-1]["references"][0].cast_picture is True
    # An uploaded picture has no words of its own: the clip's alone are checked, as before.
    asset = _upload(auth_client, aid)
    assert _animate(auth_client, POSE, first_frame_asset_id=asset).status_code == 202


def test_a_storyboard_shot_is_checked_with_its_pictures_words(auth_client, submits):  # noqa: F811
    from app.db import SessionLocal
    from app.models import VideoShot
    from app.services import pipeline
    from app.services.safety import UnsafeScriptError

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    url = f"/api/projects/{pid}/shots/{shot['id']}"
    pic = _make(auth_client, pid, shot["id"], prompt=TEEN)
    assert _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"]).status_code == 200
    assert auth_client.patch(url, json={"prompt": POSE}).status_code == 200  # fine on its own
    for r in (auth_client.post(f"/api/projects/{pid}/generate-video?force=true"),
              auth_client.post(f"{url}/regenerate"),
              auth_client.post(f"/api/projects/{pid}/shots/regenerate-bulk", json={"shot_ids": [shot["id"]]})):
        assert r.status_code == 422 and f"Shot {shot['shot_order']}" in r.json()["detail"], r.text
    # Asked for another way (a waiting clip made again), it is refused as it is sent.
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        with pytest.raises(UnsafeScriptError):
            pipeline.submit_shot_clip(db, row.project, row)
    now = _shot(auth_client, pid)
    assert now["status"] == "failed" and now["error"] and submits == []


def test_a_picture_made_from_the_shots_own_words_adds_no_check(auth_client, monkeypatch):
    """The usual case: nothing more is asked of the check, and nothing is forced."""
    from app.db import SessionLocal
    from app.models import VideoShot
    from app.services import picture_change, pipeline

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        assert picture_change.whole_request(db, row) == shot["prompt"]
        assert pipeline.studio_first_frame(db, row).cast_picture is False


def test_a_continued_clip_is_checked_with_what_came_before(auth_client, submits):  # noqa: F811
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.services import picture_change, video_ops

    aid = _avatar(auth_client)
    teen = _made(auth_client, aid, TEEN)
    with SessionLocal() as db:
        first = Job(owner_kind="none", owner_id=0, output_kind="video_clip", prompt=CALM,
                    first_frame_job_id=teen["id"], status="completed")
        db.add(first)
        db.flush()
        frame = Job(owner_kind="none", owner_id=0, output_kind="image", prompt="Last frame", operation=video_ops.OP,
                    source_job_id=first.id, status="completed", result_path=teen["result_path"])
        db.add(frame)
        db.commit()
        frame_id = frame.id
        row = Job(output_kind="video_clip", prompt=POSE, first_frame_job_id=frame_id)
        assert picture_change.whole_request(db, row) == f"{TEEN}\n{CALM}\n{POSE}"
    assert _animate(auth_client, POSE, first_frame_job_id=frame_id).status_code == 422
    assert submits == []
