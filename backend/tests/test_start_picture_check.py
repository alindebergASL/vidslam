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
    from app.services import minor_check, picture_change, pipeline

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"])
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    asked: list[str] = []
    monkeypatch.setattr(minor_check, "check_generation", lambda prompt, *a, **k: asked.append(prompt))
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        assert picture_change.whole_request(db, row) == shot["prompt"]
        pipeline.check_start_picture(db, row)
        assert asked == []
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


def test_the_render_precheck_reads_the_pictures_words(auth_client, submits):  # noqa: F811
    """Before the voiceover is paid for, whoever asks for the render."""
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot
    from app.schemas.storyboard import StoryboardPlan
    from app.services import pipeline
    from app.services.safety import UnsafeScriptError

    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    pic = _make(auth_client, pid, shot["id"], prompt=TEEN)
    _choose(auth_client, pid, shot["id"], studio_job_id=pic["id"])
    with SessionLocal() as db:
        project = db.get(VideoProject, pid)
        plan = StoryboardPlan.model_validate(project.generated_plan_json)
        pipeline.precheck_render(db, project, plan)  # its own calm words: fine
        db.get(VideoShot, shot["id"]).prompt = POSE
        db.commit()
        with pytest.raises(UnsafeScriptError, match="starting picture was made from count too"):
            pipeline.precheck_render(db, project, plan)


# ---------- the picture deleted from the Cast ----------


@pytest.mark.parametrize("whole_scene", [False, True])
def test_the_words_outlive_the_cast_picture_and_the_studio_result(auth_client, submits, whole_scene):  # noqa: F811
    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen, woman = _made(auth_client, aid, TEEN), _made(auth_client, aid, WOMAN)
    results = {}
    for name, job in (("teen", teen), ("woman", woman)):
        saved = _save_to_scene(auth_client, job["id"], scene)
        results[name] = [
            _done(auth_client, _change(auth_client, "assets", saved, prompt="make the sky stormy"))["id"],
            _done(auth_client, auth_client.post(f"/api/studio/assets/{saved}/remove-background"))["id"]]
        clip = _animate(auth_client, CALM, first_frame_asset_id=saved).json()["id"]
        assert auth_client.get(f"/api/studio/jobs/{clip}").json()["status"] == "completed"
        frame = auth_client.post(f"/api/studio/jobs/{clip}/frame-to-picture", json={"at": "last"})
        assert frame.status_code == 201, frame.text
        results[name].append(frame.json()["id"])
        if not whole_scene:
            assert auth_client.delete(f"/api/assets/{saved}").status_code == 204
        assert auth_client.delete(f"/api/studio/jobs/{job['id']}").status_code == 204
    if whole_scene:
        assert auth_client.delete(f"/api/ingredients/{scene}").status_code == 204
    submits.clear()
    for job_id in results["teen"]:
        assert _animate(auth_client, POSE, first_frame_job_id=job_id).status_code == 422
        r = _change(auth_client, "jobs", job_id, prompt=POSE)
        # (What belonged to a deleted scene can't be changed at all: its owner is gone.)
        assert r.status_code == 422 or (whole_scene and r.json()["detail"] == "owner not found"), r.text
    assert submits == []
    for job_id in results["woman"]:  # known to be an adult: as before, nothing refused or forced
        assert _animate(auth_client, POSE, first_frame_job_id=job_id).status_code == 202
        assert submits[-1]["references"][0].cast_picture is False


def test_a_source_nobody_noted_keeps_the_filter_on(auth_client, submits):  # noqa: F811
    """Deleted before its result was noted: what the picture shows isn't known."""
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.services import picture_change

    aid = _avatar(auth_client)
    base = _made(auth_client, aid, WOMAN)
    with SessionLocal() as db:
        rows = [Job(owner_kind="none", owner_id=0, output_kind="image", prompt="make it night", operation=op,
                    status="completed", result_path=base["result_path"]) for op in ("edit", "remove_background", "upscale")]
        clip = Job(owner_kind="none", owner_id=0, output_kind="video_clip", prompt=CALM, status="completed",
                   first_frame_asset_id=987654)
        db.add_all([*rows, clip])
        db.commit()
        assert all(picture_change.history(db, r)[1] is False for r in [*rows, clip])
        # A frame of an uploaded video never had a source: nothing is missing.
        upload = Job(owner_kind="none", owner_id=0, output_kind="image", prompt="Frame", operation="extract_frame",
                     status="completed")
        db.add(upload)
        db.commit()
        assert picture_change.history(db, upload) == ([], True)
        job_id = rows[0].id
    assert _animate(auth_client, CALM, first_frame_job_id=job_id).status_code == 202
    assert submits[-1]["references"][0].cast_picture is True


# ---------- a reference picture the clip really opens on ----------


def _caps(monkeypatch, **kw) -> None:
    from app import providers
    from app.providers.base import VideoCapabilities

    monkeypatch.setattr(providers, "video_capabilities",
                        lambda m="": VideoCapabilities(durations=[5], first_frame=True, **kw))


def _only_from_a_picture(monkeypatch) -> None:
    _caps(monkeypatch, needs_first_frame=True)


def test_which_reference_pictures_a_clip_opens_on(auth_client, monkeypatch):
    from app.db import SessionLocal
    from app.services import picture_change

    aid = _avatar(auth_client)
    a, b, c = (_upload(auth_client, aid) for _ in range(3))
    with SessionLocal() as db:
        def opens(strategy, ids):
            return picture_change.opening_assets(db, "m", strategy, ids)

        assert opens("input_references", [a, b]) == [] and opens("frame_images", []) == []
        _caps(monkeypatch, last_frame=True)
        assert opens("frame_images", [c, 999999, a, a, b]) == [c, a]  # its first and its last frame
        _caps(monkeypatch, last_frame=False)
        assert opens("frame_images", [c, a]) == [c]  # it can't end on a picture: the second isn't sent
        _caps(monkeypatch, known=False)
        assert opens("frame_images", [c, a]) == [c, a]  # not known: both count
        _only_from_a_picture(monkeypatch)
        assert opens("input_references", [999999, b, a]) == [b]


def test_a_studio_clip_that_opens_on_its_reference(auth_client, submits, monkeypatch):  # noqa: F811
    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen = _save_to_scene(auth_client, _made(auth_client, aid, TEEN)["id"], scene)
    woman = _save_to_scene(auth_client, _made(auth_client, aid, WOMAN)["id"], scene)
    # A model that takes it as a loose reference: unchanged.
    assert _animate(auth_client, POSE, reference_asset_ids=[teen]).status_code == 202
    assert submits[-1]["references"][0].cast_picture is False
    _only_from_a_picture(monkeypatch)
    submits.clear()
    assert _animate(auth_client, POSE, reference_asset_ids=[teen, woman]).status_code == 422
    assert submits == []
    assert _animate(auth_client, POSE, reference_asset_ids=[woman, teen]).status_code == 202  # opens on the woman
    assert [r.cast_picture for r in submits[-1]["references"]] == [False, False]
    assert _animate(auth_client, CALM, reference_asset_ids=[teen, woman]).status_code == 202
    assert [r.cast_picture for r in submits[-1]["references"]] == [True, False]


def test_a_shot_planned_to_open_on_its_references(auth_client, submits):  # noqa: F811
    from app.db import SessionLocal
    from app.models import VideoShot
    from app.services import pipeline
    from app.services.safety import UnsafeScriptError

    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen = _save_to_scene(auth_client, _made(auth_client, aid, TEEN)["id"], scene)
    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)

    def plan(prompt: str, strategy: str) -> None:
        with SessionLocal() as db:
            row = db.get(VideoShot, shot["id"])
            row.prompt, row.reference_strategy, row.reference_asset_ids_json = prompt, strategy, [teen]
            db.commit()

    url = f"/api/projects/{pid}/shots/{shot['id']}/regenerate"
    plan(POSE, "frame_images")
    assert auth_client.post(url).status_code == 422
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        with pytest.raises(UnsafeScriptError):
            pipeline.submit_shot_clip(db, row.project, row)
    assert submits == []
    plan(CALM, "frame_images")
    assert auth_client.post(url).status_code == 202
    assert submits[-1]["references"][0].cast_picture is True
    plan(CALM, "input_references")  # a loose reference: unchanged
    assert auth_client.post(url).status_code == 202
    assert submits[-1]["references"][0].cast_picture is False


def test_the_reference_an_earlier_clip_opened_on_is_deleted(auth_client, monkeypatch):
    """Its words are read as before the delete; the next reference is never
    taken for it, and a delete nobody noted isn't "complete"."""
    from app.db import SessionLocal
    from app.models import Asset
    from app.models import AssetGenerationJob as Job
    from app.services import picture_change

    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen = _save_to_scene(auth_client, _made(auth_client, aid, TEEN)["id"], scene)
    woman = _save_to_scene(auth_client, _made(auth_client, aid, WOMAN)["id"], scene)
    _only_from_a_picture(monkeypatch)
    with SessionLocal() as db:
        clips = [Job(owner_kind="none", owner_id=0, output_kind="video_clip", prompt=CALM, status="completed",
                     provider_model="m", reference_asset_ids_json=ids) for ids in ([teen], [teen, woman], [woman, teen])]
        db.add_all(clips)
        db.commit()
        ids = [c.id for c in clips]

    def read() -> list:
        with SessionLocal() as db:
            return [picture_change.history(db, db.get(Job, i)) for i in ids]

    before = read()
    assert before == [([TEEN, CALM], True), ([TEEN, CALM], True), ([WOMAN, CALM], True)]
    assert auth_client.delete(f"/api/assets/{teen}").status_code == 204
    assert read() == before
    # The same delete without the note, as before results were noted.
    with SessionLocal() as db:
        for i in ids:
            db.get(Job, i).options_json = {}
        db.commit()
        assert db.get(Asset, teen) is None
    assert read() == [([CALM], False), ([WOMAN, CALM], False), ([WOMAN, CALM], True)]


def test_a_lip_synced_shot_is_not_checked_against_pictures_it_does_not_use(  # noqa: F811
        auth_client, submits, monkeypatch):  # noqa: F811
    from app import providers
    from app.db import SessionLocal
    from app.models import VideoProject, VideoShot
    from app.services import pipeline
    from app.services.safety import UnsafeScriptError

    aid, scene = _avatar(auth_client), _scene(auth_client)
    teen = _save_to_scene(auth_client, _made(auth_client, aid, TEEN)["id"], scene)
    pid, _ = _planned(auth_client)
    shot = _shot(auth_client, pid)
    with SessionLocal() as db:
        row = db.get(VideoShot, shot["id"])
        row.shot_type, row.prompt = "talking_head", POSE
        row.reference_strategy, row.reference_asset_ids_json = "frame_images", [teen]
        db.commit()
        project = db.get(VideoProject, pid)
        assert pipeline._hero_portrait(db, project) is not None
        with pytest.raises(UnsafeScriptError):  # no lip-sync model: it is made as an ordinary clip
            pipeline.check_shot_start(db, project, row, "")
        monkeypatch.setattr(providers, "get_avatar", lambda: object())
        pipeline.check_shot_start(db, project, row, "")  # its lip-sync uses the portrait only
        with pytest.raises(UnsafeScriptError):  # made as an ordinary clip after all
            pipeline.submit_shot_clip(db, project, row)
    assert submits == []


# ---------- a long history ----------


def _chain(db, first: int, words: list[str], result_path: str) -> int:
    """Clips, each continuing the one before from its last frame; the last frame of the last one."""
    from app.models import AssetGenerationJob as Job
    from app.services import video_ops

    frame = first
    for w in words:
        clip = Job(owner_kind="none", owner_id=0, output_kind="video_clip", prompt=w, first_frame_job_id=frame,
                   status="completed")
        db.add(clip)
        db.flush()
        shot = Job(owner_kind="none", owner_id=0, output_kind="image", prompt="Last frame", operation=video_ops.OP,
                   source_job_id=clip.id, status="completed", result_path=result_path)
        db.add(shot)
        db.flush()
        frame = shot.id
    db.commit()
    return frame


def _long(i: int) -> str:
    return f"part {i}: " + "the boat drifts past the reeds while the light slowly changes, " * 10


def test_a_long_history_is_judged_not_refused_for_its_length(auth_client, submits, monkeypatch):  # noqa: F811
    from app.db import SessionLocal
    from app.services import minor_check

    aid = _avatar(auth_client)
    lake, teen = _made(auth_client, aid, "a lake at dawn"), _made(auth_client, aid, TEEN)
    with SessionLocal() as db:
        calm = _chain(db, lake["id"], [_long(i) for i in range(12)], lake["result_path"])
        with_teen = _chain(db, teen["id"], [_long(i) for i in range(12)], teen["result_path"])
        # The word that matters sits in the middle, where the model doesn't read.
        hidden = _chain(db, lake["id"], [_long(i) for i in range(8)] + [TEEN] + [_long(i) for i in range(8, 12)],
                        lake["result_path"])
    read: list[str] = []
    real = minor_check.check_generation

    def watch(prompt, negative="", *, kind):
        read.append(minor_check.classifier_text(prompt, negative))
        return real(prompt, negative, kind=kind)

    monkeypatch.setattr(minor_check, "check_generation", watch)
    avoid = "blurry, crowds, text overlays, " * 20
    r = _animate(auth_client, POSE, first_frame_job_id=calm, negative_prompt=avoid)
    assert r.status_code == 202, r.text  # no "Shorten it"
    assert submits[-1]["references"][0].cast_picture is True  # not all of it was judged
    whole = max(read, key=len)
    assert len(whole) <= minor_check.JUDGE_WINDOW and "a lake at dawn" in whole and POSE in whole
    submits.clear()
    for frame in (with_teen, hidden):
        assert _animate(auth_client, POSE, first_frame_job_id=frame).status_code == 422
    assert submits == []
