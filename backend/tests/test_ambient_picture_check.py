"""An ambient scene made from a Studio or Cast picture is checked with the
words behind that picture, as "Animate this" is."""
from __future__ import annotations

import pytest

from .test_ambient_picture import _scene, make_png_bytes
from .test_image_ops import _avatar
from .test_picture_change import POSE, TEEN, WOMAN, _made
from .test_shot_pictures import submits  # noqa: F401 — fixture
from .test_start_picture_check import _save_to_scene
from .test_start_picture_check import _scene as _place


def _use(client, sid: int, **picture) -> None:
    r = client.post(f"/api/ambient/{sid}/picture/from", json=picture)
    assert r.status_code == 200, r.text


def _loop(client, sid: int):
    return client.post(f"/api/ambient/{sid}/generate-loop")


def _sent_marks(submits) -> set:  # noqa: F811
    return {(r.cast_picture, r.adult_ok) for s in submits for r in s["references"]}


def _set(sid: int, **state) -> None:
    from app.db import SessionLocal
    from app.models import VideoProject

    with SessionLocal() as db:
        p = db.get(VideoProject, sid)
        p.ambient_config_json = {**p.ambient_config_json, **state}
        db.commit()


@pytest.mark.parametrize("via", ["studio", "cast"])
def test_a_scene_made_from_a_picture_is_checked_with_its_words(auth_client, submits, via):  # noqa: F811
    aid, place = _avatar(auth_client), _place(auth_client)
    pics = {}
    for name, words in (("teen", TEEN), ("woman", WOMAN)):
        job = _made(auth_client, aid, words)["id"]
        pics[name] = {"studio_job_id": job} if via == "studio" else {"asset_id": _save_to_scene(auth_client, job, place)}
    sid = _scene(auth_client, scene_prompt=POSE)
    _use(auth_client, sid, **pics["teen"])
    r = _loop(auth_client, sid)
    assert r.status_code == 422 and "count too" in r.json()["detail"], r.text
    # Deleted since: the scene's own copy still has those words behind it.
    url = f"/api/studio/jobs/{pics['teen']['studio_job_id']}" if via == "studio" else f"/api/assets/{pics['teen']['asset_id']}"
    assert auth_client.delete(url).status_code == 204
    assert _loop(auth_client, sid).status_code == 422
    assert submits == []
    # The same scene from a picture of an adult is an ordinary request.
    _use(auth_client, sid, **pics["woman"])
    assert _loop(auth_client, sid).status_code == 202
    assert submits and _sent_marks(submits) == {(False, False)}


def test_a_harmless_scene_of_such_a_picture_keeps_the_filter_on(auth_client, submits):  # noqa: F811
    aid = _avatar(auth_client)
    sid = _scene(auth_client, scene_prompt="waves on a beach", variety="day_night", variations=2)
    _use(auth_client, sid, studio_job_id=_made(auth_client, aid, TEEN)["id"])
    assert _loop(auth_client, sid).status_code == 202
    assert len(submits) >= 2 and _sent_marks(submits) == {(True, False)}
    # An upload has no words behind it.
    submits.clear()
    r = auth_client.post(f"/api/ambient/{sid}/picture?discard_loop=true", files={"file": ("p.png", make_png_bytes((1920, 1080)), "image/png")})
    assert r.status_code == 200
    assert _loop(auth_client, sid).status_code == 202
    assert submits and _sent_marks(submits) == {(False, False)}


def test_a_picture_chosen_before_its_source_was_kept(auth_client, submits):  # noqa: F811
    """A Cast picture that is still there says what is behind it; any other
    isn't known, so the filter stays on until it is chosen again."""
    from app.db import SessionLocal
    from app.models import VideoProject
    from app.services import ambient

    aid, place = _avatar(auth_client), _place(auth_client)
    job = _made(auth_client, aid, WOMAN)["id"]
    asset = _save_to_scene(auth_client, job, place)
    sid = _scene(auth_client, scene_prompt="waves on a beach")

    def source() -> tuple:
        with SessionLocal() as db:
            return ambient._picture_source(db, db.get(VideoProject, sid))

    _use(auth_client, sid, studio_job_id=job)
    assert source() == (job, True)
    _set(sid, _picture_cast={"avatar_id": None, "asset_id": None})
    assert source() == (None, False)
    assert _loop(auth_client, sid).status_code == 202
    assert _sent_marks(submits) == {(True, False)}
    _set(sid, picture_origin="asset", _picture_cast={"avatar_id": aid, "asset_id": asset})
    assert source() == (job, True)


def test_the_worker_checks_before_anything_is_paid_for(auth_client, submits, monkeypatch):  # noqa: F811
    """The scene's request passed (or the scene came another way): the loop
    is refused before a still or a clip, and each clip again as it is sent."""
    from app.db import SessionLocal
    from app.models import VideoProject
    from app.providers import mock_image
    from app.services import ambient
    from app.services.safety import UnsafeScriptError

    aid = _avatar(auth_client)
    teen = _made(auth_client, aid, TEEN)["id"]
    stills: list = []
    real = mock_image.MockImageProvider.generate
    monkeypatch.setattr(mock_image.MockImageProvider, "generate",
                        lambda self, **kw: stills.append(kw) or real(self, **kw))
    for cfg in ({}, {"source": "image_drift", "variety": "day_night", "variations": 2}):
        sid = _scene(auth_client, scene_prompt=POSE, **cfg)
        _use(auth_client, sid, studio_job_id=teen)
        with SessionLocal() as db:
            project = db.get(VideoProject, sid)
            conf = ambient._config_of(project)
            with pytest.raises(UnsafeScriptError):
                ambient.precheck(db, project, conf, ambient.plan_loop(conf))
    # The picture's words count when a clip is sent, whatever was asked before.
    sid = _scene(auth_client, scene_prompt=POSE)
    _use(auth_client, sid, studio_job_id=teen)
    monkeypatch.setattr(ambient, "check_picture_prompts", lambda *a, **k: None)
    assert _loop(auth_client, sid).status_code == 202
    out = auth_client.get(f"/api/ambient/{sid}").json()
    assert out["loop_status"] == "failed", out["loop_status"]
    assert submits == [] and stills == []


def test_a_picture_the_scene_made_keeps_the_words_it_was_made_from(auth_client, submits, monkeypatch):  # noqa: F811
    """The description may say something else by the time the loop is made."""
    from app.services import picture_change

    asked: list = []
    real = picture_change.check_request
    monkeypatch.setattr(picture_change, "check_request", lambda *a, **k: asked.append(a) or real(*a, **k))
    sid = _scene(auth_client, scene_prompt=TEEN, look="watercolor")
    assert auth_client.post(f"/api/ambient/{sid}/picture/generate").status_code == 200

    def describe(words: str) -> None:
        cfg = auth_client.get(f"/api/ambient/{sid}").json()["config"]
        r = auth_client.patch(f"/api/ambient/{sid}?discard_loop=true", json={"config": {**cfg, "scene_prompt": words}})
        assert r.status_code == 200, r.text

    describe(POSE)
    r = _loop(auth_client, sid)
    assert r.status_code == 422 and "count too" in r.json()["detail"], r.text
    assert submits == []
    describe("waves on a beach")
    assert _loop(auth_client, sid).status_code == 202
    assert _sent_marks(submits) == {(True, False)}
    # Made from the description as it is: nothing more is checked.
    asked.clear()
    submits.clear()
    sid = _scene(auth_client, scene_prompt="waves on a beach", look="watercolor")
    assert auth_client.post(f"/api/ambient/{sid}/picture/generate").status_code == 200
    assert _loop(auth_client, sid).status_code == 202
    assert asked == [] and _sent_marks(submits) == {(False, False)}
    # Made before its words were kept: not known, so the filter stays on.
    submits.clear()
    _set(sid, _picture_cast={"avatar_id": None, "asset_id": None})
    assert _loop(auth_client, sid).status_code == 202
    assert asked == [] and _sent_marks(submits) == {(True, False)}
