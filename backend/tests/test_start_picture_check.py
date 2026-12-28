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

AVOID = "blurry, crowds, text overlays, " * 20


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


@pytest.fixture
def judged(monkeypatch, client):
    """What the check's model is shown; it answers as the pretend one does.
    In adult mode, where it is asked about every picture and clip."""
    from app.services import content_mode, minor_check

    content_mode.set_adult_mode(True)

    shown: list[str] = []
    real = minor_check._classify

    def classify(prompt, negative="", context=""):
        shown.append(minor_check.classifier_text(prompt, negative, context))
        return real(prompt, negative, context)

    monkeypatch.setattr(minor_check, "_classify", classify)
    return shown


def test_a_long_history_is_read_in_full_and_not_refused_for_its_length(auth_client, submits, judged):  # noqa: F811
    from app.db import SessionLocal
    from app.services import minor_check

    aid = _avatar(auth_client)
    lake, teen = _made(auth_client, aid, "a lake at dawn"), _made(auth_client, aid, TEEN)
    with SessionLocal() as db:
        steps = [_long(i) for i in range(12)]
        calm = _chain(db, lake["id"], steps, lake["result_path"])
        with_teen = _chain(db, teen["id"], steps, teen["result_path"])
        in_the_middle = _chain(db, lake["id"], steps[:8] + [TEEN] + steps[8:], lake["result_path"])
    judged.clear()
    r = _animate(auth_client, POSE, first_frame_job_id=calm, negative_prompt=AVOID)
    assert r.status_code == 202, r.text  # no "Shorten it"
    assert submits[-1]["references"][0].cast_picture is True  # not judged in one look
    windows = [t for t in judged if "part " in t]
    assert len(windows) > 1 and all(len(t) <= minor_check.JUDGE_WINDOW for t in windows)
    # Every step was shown, each window with who is in the picture and what is asked.
    assert all(any(f"part {i}:" in t for t in windows) for i in range(12))
    assert all("a lake at dawn" in t and POSE in t for t in windows)
    submits.clear()
    for frame in (with_teen, in_the_middle):
        assert _animate(auth_client, POSE, first_frame_job_id=frame).status_code == 422
    assert submits == []


def _nearly_full(end: str = "") -> str:
    """A picture's prompt as long as the check reads with the Settings avoid list, ending in `end`."""
    from app.services import minor_check
    from app.services.prompting import effective_negative

    room = minor_check.JUDGE_WINDOW - len(minor_check.classifier_text(end, effective_negative("image", ""))) - 40
    return (_long(1) * 12)[:room] + end


def test_the_model_reads_the_end_of_one_long_picture_prompt(auth_client, submits, judged, monkeypatch):  # noqa: F811
    """One long prompt is enough to be longer than one look. What matters at
    its end is judged though no word rule knows it."""
    from app.services import minor_check

    aid = _avatar(auth_client)
    plain, marked = _made(auth_client, aid, _nearly_full()), _made(auth_client, aid, _nearly_full(" the girl from class seven"))
    real = minor_check._classify
    monkeypatch.setattr(minor_check, "_classify", lambda prompt, negative="", context="": (
        (True, "a pupil", "m") if "class seven" in prompt and POSE in prompt else real(prompt, negative, context)))
    judged.clear()
    assert _animate(auth_client, POSE, first_frame_job_id=plain["id"], negative_prompt=AVOID).status_code == 202
    assert len([t for t in judged if "part 1:" in t]) == 2  # more than one look
    submits.clear()
    r = _animate(auth_client, POSE, first_frame_job_id=marked["id"], negative_prompt=AVOID)
    assert r.status_code == 422 and "count too" in r.json()["detail"]
    assert submits == []


def test_what_the_model_cannot_read_is_never_taken_as_judged(auth_client, submits, judged, monkeypatch):  # noqa: F811
    from app.services import minor_check, picture_change

    aid = _avatar(auth_client)
    pic = _made(auth_client, aid, _nearly_full())["id"]
    fits_alone = POSE + ", " + "soft light on the water, " * 200
    assert len(minor_check.classifier_text(fits_alone)) < minor_check.JUDGE_WINDOW
    # Its own words leave no room for the picture's: they can be shortened.
    r = _animate(auth_client, fits_alone, first_frame_job_id=pic)
    assert r.status_code == 422 and r.json()["detail"] == picture_change.SHORTEN, r.text
    # More to read than is read.
    monkeypatch.setattr(picture_change, "MAX_WINDOWS", 1)
    r = _animate(auth_client, POSE, first_frame_job_id=pic, negative_prompt=AVOID)
    assert r.status_code == 422 and r.json()["detail"] == picture_change.TOO_FAR_BACK
    assert submits == []
    # The model can't answer: it waits, as a sexual prompt does.
    monkeypatch.setattr(picture_change, "MAX_WINDOWS", 12)

    def down(*a, **k):
        raise minor_check.CheckUnavailable("down")

    monkeypatch.setattr(minor_check, "_classify", down)
    minor_check._lru.clear()
    r = _animate(auth_client, POSE + " now", first_frame_job_id=pic, negative_prompt=AVOID)
    assert r.status_code == 422 and submits == []


def test_outside_adult_mode_a_long_history_asks_no_more_than_one_prompt(auth_client, submits, judged):  # noqa: F811
    from app.services import content_mode

    content_mode.set_adult_mode(False)
    aid = _avatar(auth_client)
    pic, teen = (_made(auth_client, aid, w)["id"] for w in (_long(1) * 12, TEEN + ", " + _long(1) * 12))
    judged.clear()
    assert _animate(auth_client, POSE, first_frame_job_id=pic).status_code == 202
    assert judged == []  # nothing in it is asked about
    assert _animate(auth_client, POSE, first_frame_job_id=teen).status_code == 422  # by the words
    # Named a minor, harmless: asked about, and made with the filter on.
    assert _animate(auth_client, CALM, first_frame_job_id=teen).status_code == 202
    assert len(judged) > 1 and submits[-1]["references"][0].cast_picture is True


def _outage(monkeypatch, fails) -> list[str]:
    """The model answers "fine", or not at all where `fails(text, how many so far)`."""
    from app.services import minor_check

    asked: list[str] = []

    def classify(prompt, negative="", context=""):
        asked.append(prompt)
        if fails(prompt, len(asked)):
            raise minor_check.CheckUnavailable("down")
        return False, "", "m"

    monkeypatch.setattr(minor_check, "_classify", classify)
    return asked


def test_a_window_without_a_verdict_is_decided_by_the_whole_request(auth_client, monkeypatch):
    """Outside adult mode, a request that waits when the check can't run also
    waits when only one window (with nothing in it) couldn't be read."""
    from types import SimpleNamespace

    from app.db import SessionLocal
    from app.services import minor_check, picture_change
    from app.services.safety import UnsafePromptError

    aid = _avatar(auth_client)
    pic = _made(auth_client, aid, "a lake at dawn")
    steps = [_long(i) * 2 for i in range(12)]  # more than two windows
    with SessionLocal() as db:
        waits = _chain(db, pic["id"], ["a lingerie shoot by the lake, " + _long(20), *steps], pic["result_path"])
        goes = _chain(db, pic["id"], ["a child runs along the shore, " + _long(20), *steps], pic["result_path"])

        def check(frame: int, words: str) -> None:
            picture_change.check_request(db, SimpleNamespace(prompt=words, first_frame_job_id=frame), "", kind="video")

        asked = _outage(monkeypatch, lambda text, n: "part 11:" in text)
        with pytest.raises(UnsafePromptError) as e:
            check(waits, "the boat turns")
        assert str(e.value) == minor_check.UNAVAILABLE
        asked = _outage(monkeypatch, lambda text, n: True)
        with pytest.raises(UnsafePromptError):
            check(waits, "the boat turns back")
        assert len(asked) == 1  # stopped at the first, each asked about once
        # One that goes ahead without a verdict in one prompt goes ahead here
        # too, but one window missed never hides what the next would refuse.
        asked = _outage(monkeypatch, lambda text, n: True)
        check(goes, "the boat turns")
        assert len(asked) == 2
        asked = _outage(monkeypatch, lambda text, n: n == 1)
        check(goes, "the boat slows")
        assert len(asked) > 2 and len(asked) == len(set(asked))
        # After two missed the others aren't asked about, but a refusal given
        # before for one of them still stands.
        whole = picture_change.whole_request(db, SimpleNamespace(prompt="the boat stops", first_frame_job_id=goes))
        windows = picture_change._windows(minor_check.quote_marks(whole[: -len("the boat stops")].strip()),
                                          "the boat stops", "")
        minor_check._store(minor_check.text_hash(windows[-1], ""), "minor_sexual", minor_check._identity(), "test")
        asked = _outage(monkeypatch, lambda text, n: True)
        with pytest.raises(UnsafePromptError) as e:
            check(goes, "the boat stops")
        assert str(e.value).startswith(minor_check.REFUSED) and len(asked) == 2 < len(windows)


def test_windows_are_cut_between_words_and_fit(client, monkeypatch):
    from app.services import content_mode, explicit_check, minor_check, picture_change

    before = "a woman aged 24 " * 700
    for size in (0, 3000, 4900):
        own = "soft light " * (size // 11)
        for w in picture_change._windows(before, own, "") or []:
            head = w.split("\n…\n")[0] if "…" in w else ""
            assert set(head.split()) <= {"a", "woman", "aged", "24"}
            assert len(minor_check.classifier_text(w, "")) <= minor_check.JUDGE_WINDOW
    # Just under the least room: the answer is to shorten; at it, every window fits.
    base = picture_change._room("", "")
    for room in range(picture_change.MIN_WINDOW - 5, picture_change.MIN_WINDOW + 120, 7):
        windows = picture_change._windows(before, "x" * (base - room), "")
        assert (windows is None) == (room < picture_change.MIN_WINDOW)
        assert all(picture_change._fits(w, "") for w in windows or [])
    # A clean deployment's explicit check reads each window whole as well.
    monkeypatch.setattr(content_mode, "features", lambda: False)
    assert explicit_check.active()
    windows = picture_change._windows(before, "she turns", "")
    assert len(windows) > 1 and all(len(w) <= explicit_check.PART for w in windows)
