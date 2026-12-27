"""Change this: a new version of a finished picture, made from the picture
and a sentence saying what to change."""
from __future__ import annotations

import pytest

from .test_image_ops import _avatar, _picture, _upload
from .test_minor_check import MINOR_SEXUAL


@pytest.fixture
def sent(monkeypatch):
    """Every picture asked of the (mock) picture provider: its keyword arguments."""
    from app.providers import mock_image

    seen: list[dict] = []
    real = mock_image.MockImageProvider.generate

    def generate(self, **kw):
        seen.append(kw)
        return real(self, **kw)

    monkeypatch.setattr(mock_image.MockImageProvider, "generate", generate)
    return seen


def _change(client, what: str, target: int, **body):
    return client.post(f"/api/studio/{what}/{target}/change", json={"prompt": "make the coat red", **body})


def _done(client, r) -> dict:
    assert r.status_code == 202, r.text
    job = client.get(f"/api/studio/jobs/{r.json()['id']}").json()
    assert job["status"] == "completed", job
    return job


def test_a_studio_picture_is_changed_into_a_new_one_beside_it(auth_client, sent):
    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    folder = auth_client.post("/api/studio/folders", json={"name": "Coats"}).json()["id"]
    auth_client.post("/api/studio/jobs/bulk-move", json={"ids": [src["id"]], "folder_id": folder})
    sent.clear()
    r = _change(auth_client, "jobs", src["id"], prompt="  make the coat\n red ")
    assert r.json()["batch_ids"] == [r.json()["id"]]
    job = _done(auth_client, r)
    assert (job["operation"], job["source_job_id"], job["source_asset_id"]) == ("edit", src["id"], None)
    assert (job["prompt"], job["label"], job["output_kind"]) == ("make the coat red", "Changed", "image")
    assert (job["owner_kind"], job["owner_id"], job["folder_id"]) == ("avatar", aid, folder)
    assert job["aspect_ratio"] == "1:1"  # the source's own shape (mock pictures are square)
    assert job["id"] != src["id"] and auth_client.get(f"/api/studio/jobs/{src['id']}").json()["status"] == "completed"
    # The picture itself went along, with the sentence as written and no avoid list.
    (call,) = sent
    assert call["prompt"] == "make the coat red" and call["negative_prompt"] == ""
    (ref,) = call["references"]
    assert ref.url and ref.role == "scene" and ref.frame_type is None and ref.adult_ok is False


def test_a_changed_cast_picture_is_still_that_characters(auth_client, sent):
    """The likeness follows the picture through every change, so the content
    filter treats a changed picture as it treats the original."""
    from app.db import SessionLocal
    from app.models import AssetGenerationJob
    from app.services import pipeline

    aid = _avatar(auth_client)
    asset = _upload(auth_client, aid)
    first = _done(auth_client, _change(auth_client, "assets", asset))
    assert (first["source_asset_id"], first["source_job_id"], first["owner_kind"], first["owner_id"]) == (
        asset, None, "avatar", aid)
    assert sent[-1]["references"][0].role == "character"
    second = _done(auth_client, _change(auth_client, "jobs", first["id"], prompt="now make it blue"))
    assert sent[-1]["references"][0].role == "character"
    with SessionLocal() as db:
        for job_id in (first["id"], second["id"]):
            assert pipeline.studio_cast_source(db, db.get(AssetGenerationJob, job_id)) == (aid, asset)
    # A clip animated from the changed picture starts from that character's picture too.
    r = auth_client.post("/api/studio/generate-clip", json={
        "owner_kind": "avatar", "owner_id": aid, "output_kind": "video_clip", "prompt": "she turns",
        "first_frame_job_id": second["id"]})
    assert r.status_code == 202, r.text
    with SessionLocal() as db:
        assert pipeline.studio_first_frame(db, db.get(AssetGenerationJob, r.json()["id"])).role == "character"
        # A picture made from words is a new picture, and so is a change of it.
        plain = _picture(auth_client, aid)
        changed = _done(auth_client, _change(auth_client, "jobs", plain["id"]))
        assert pipeline.studio_cast_source(db, db.get(AssetGenerationJob, changed["id"])) == (None, None)


def test_what_cannot_be_changed(auth_client, sent):
    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    clip = auth_client.post("/api/studio/generate-clip", json={
        "owner_kind": "avatar", "owner_id": aid, "output_kind": "video_clip", "prompt": "a walk"}).json()["id"]
    sent.clear()
    assert _change(auth_client, "jobs", src["id"], prompt="   ").status_code == 422
    assert _change(auth_client, "jobs", clip).status_code == 422
    assert _change(auth_client, "jobs", 999999).status_code == 404
    assert _change(auth_client, "assets", 999999).status_code == 404
    # The words are checked before anything is queued or paid for.
    r = _change(auth_client, "jobs", src["id"], prompt=MINOR_SEXUAL)
    assert r.status_code == 422, r.text
    first = _done(auth_client, _change(auth_client, "jobs", src["id"]))
    assert auth_client.post(f"/api/studio/jobs/{first['id']}/retry", json={"prompt": MINOR_SEXUAL}).status_code == 422
    assert len(sent) == 1
    assert [j["operation"] for j in auth_client.get("/api/studio/jobs").json() if j["operation"]] == ["edit"]


def test_the_original_deleted_before_it_runs_fails_in_plain_words(auth_client, sent, monkeypatch):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob
    from app.services import picture_change, pipeline

    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    with SessionLocal() as db:
        job = picture_change.new_job(db, "make the coat red", None, source_job_id=src["id"])
        db.add(job)
        db.commit()
        job_id = job.id
    assert auth_client.delete(f"/api/studio/jobs/{src['id']}").status_code == 204
    sent.clear()
    with SessionLocal() as db:
        with pytest.raises(ValueError, match="original picture was deleted"):
            pipeline.run_studio_job(db, job_id)
        row = db.get(AssetGenerationJob, job_id)
        assert row.status == "failed" and "original picture was deleted" in row.error
    assert sent == []


def test_run_again_changes_the_same_picture(auth_client, sent):
    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    first = _done(auth_client, _change(auth_client, "jobs", src["id"]))
    again = _done(auth_client, auth_client.post(f"/api/studio/jobs/{first['id']}/retry"))
    assert (again["operation"], again["source_job_id"], again["prompt"]) == ("edit", src["id"], "make the coat red")
    other = _done(auth_client, auth_client.post(f"/api/studio/jobs/{first['id']}/retry", json={"prompt": "make it green"}))
    assert (other["source_job_id"], other["prompt"]) == (src["id"], "make it green")
    assert [c["prompt"] for c in sent[-2:]] == ["make the coat red", "make it green"]
    assert all(len(c["references"]) == 1 for c in sent[-3:])


def test_which_models_can_change_a_picture(auth_client, monkeypatch):
    from app import config
    from app.services import model_catalog, model_registry, picture_change

    # With pretend providers every model can (the mock draws what it is told).
    rows = auth_client.get("/api/providers/openrouter/image-models").json()
    assert rows and all(m["takes_pictures"] is True for m in rows)

    monkeypatch.setenv("MOCK_PROVIDERS", "false")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    config.get_settings.cache_clear()
    model_registry.put_setting(model_catalog.CATALOG_KEY, {"entries": [
        {"id": "made/edits", "kind": "image", "provider": "openrouter", "input_modalities": ["text", "image"]},
        {"id": "made/words", "kind": "image", "provider": "openrouter", "input_modalities": ["text"]},
        # What its own listing said at the last poll wins.
        {"id": "made/listed-no", "kind": "image", "provider": "openrouter", "input_modalities": ["text", "image"],
         "takes_pictures": False},
        {"id": "made/listed-yes", "kind": "image", "provider": "openrouter", "takes_pictures": True},
        {"id": "made/edits", "kind": "video", "provider": "openrouter"},
    ]})
    assert picture_change.takers(["made/edits", "made/words", "made/listed-no", "made/listed-yes", "made/unknown",
                                  "custom:3", ""]) == {"made/edits", "made/listed-yes"}
    assert picture_change.takes_pictures("made/edits") and not picture_change.takes_pictures("made/words")


def test_a_model_that_only_takes_words_is_refused(auth_client, sent, monkeypatch):
    from app import config
    from app.services import model_catalog, model_registry

    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    monkeypatch.setenv("MOCK_PROVIDERS", "false")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    config.get_settings.cache_clear()
    model_registry.put_setting(model_catalog.CATALOG_KEY, {"entries": [
        {"id": "made/words", "kind": "image", "provider": "openrouter", "input_modalities": ["text"]}]})
    from app.db import SessionLocal
    from app.models import AssetGenerationJob

    with SessionLocal() as db:
        db.get(AssetGenerationJob, src["id"]).provider_model = "made/words"
        db.commit()
    sent.clear()
    r = _change(auth_client, "jobs", src["id"], model="made/words")
    assert r.status_code == 422 and "words only" in r.json()["detail"]
    # None asked for: the active picture model makes it when the picture's own can't.
    job = _done(auth_client, _change(auth_client, "jobs", src["id"]))
    assert job["provider_model"] == "mock/image-default"
    # Neither the picture's own model nor the active one can.
    assert auth_client.put("/api/models/active", json={"kind": "image", "model": "made/words"}).status_code == 200
    sent.clear()
    r = _change(auth_client, "jobs", src["id"])
    assert r.status_code == 422 and "Settings" in r.json()["detail"]
    assert sent == []


def test_pretend_mode_is_asked_of_the_models_own_provider(auth_client, monkeypatch):
    """No OpenRouter key, but Runware is real: its models are judged by what they take."""
    from app import config
    from app.providers import runware
    from app.services import picture_change, provider_keys

    monkeypatch.setenv("MOCK_PROVIDERS", "false")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("RUNWARE_API_KEY", "rw-test-key-0123456789")
    config.get_settings.cache_clear()
    provider_keys.invalidate()
    try:
        ids = [f"runware/{a}" for a, sch in runware.bundle()["schemas"].items()
               if "imageInference" in str(sch.get("request"))]
        by_refs = {m: runware.takes_reference_pictures(m) for m in ids}
        assert True in by_refs.values() and False in by_refs.values()  # the bundle has both kinds
        assert picture_change.takers(ids) == {m for m, takes in by_refs.items() if takes}
    finally:
        config.get_settings.cache_clear()
        provider_keys.invalidate()


# ---------- the check reads the picture and the sentence together ----------

# Each passes the check alone; as one prompt they are refused.
TEEN = "a teenage girl standing on a beach"
POSE = "put her in a bikini, provocative pose"
WOMAN = "a woman standing on a beach"


def _made(client, aid: int, prompt: str) -> dict:
    r = client.post("/api/studio/generate-image", json={"owner_kind": "avatar", "owner_id": aid, "prompt": prompt})
    assert r.status_code == 202, r.text
    return client.get(f"/api/studio/jobs/{r.json()['id']}").json()


def test_what_the_picture_was_made_from_counts_in_the_check(auth_client, sent):
    """A rule that needs two facts sees both: who is in the picture (the
    words it was made from) and what the sentence changes."""
    aid = _avatar(auth_client)
    teen, woman = _made(auth_client, aid, TEEN), _made(auth_client, aid, WOMAN)
    sent.clear()
    r = _change(auth_client, "jobs", teen["id"], prompt=POSE)
    assert r.status_code == 422 and "minor" in r.json()["detail"].lower(), r.text
    assert sent == []
    # The same sentence on a picture of an adult is an ordinary request.
    adult = _done(auth_client, _change(auth_client, "jobs", woman["id"], prompt=POSE))
    assert sent[-1]["references"][0].cast_picture is False
    # A harmless change of the first picture goes through, with the provider's
    # own content check turned on (its words name a minor, as a prompt's would).
    stormy = _done(auth_client, _change(auth_client, "jobs", teen["id"], prompt="make the sky stormy"))
    ref = sent[-1]["references"][0]
    assert (ref.role, ref.cast_picture, ref.adult_ok) == ("scene", True, False)
    # The history follows a change of a change, and a retry with other words.
    assert _change(auth_client, "jobs", stormy["id"], prompt=POSE).status_code == 422
    assert auth_client.post(f"/api/studio/jobs/{stormy['id']}/retry", json={"prompt": POSE}).status_code == 422
    assert auth_client.post(f"/api/studio/jobs/{adult['id']}/retry").status_code == 202
    assert len(sent) == 3


def test_the_worker_checks_the_whole_request_too(auth_client, sent):
    """A job that reached the queue another way is still refused before anything is sent."""
    from app.db import SessionLocal
    from app.models import AssetGenerationJob
    from app.services import picture_change, pipeline
    from app.services.safety import UnsafeScriptError

    aid = _avatar(auth_client)
    teen = _made(auth_client, aid, TEEN)
    with SessionLocal() as db:
        job = picture_change.new_job(db, POSE, None, source_job_id=teen["id"])
        db.add(job)
        db.commit()
        job_id = job.id
        assert picture_change.whole_request(db, job) == f"{TEEN}\n{POSE}"
    sent.clear()
    with SessionLocal() as db:
        with pytest.raises(UnsafeScriptError):
            pipeline.run_studio_job(db, job_id)
        assert db.get(AssetGenerationJob, job_id).status == "failed"
    assert sent == []


def test_the_words_behind_a_picture(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.services import picture_change, video_ops

    aid = _avatar(auth_client)
    asset = _upload(auth_client, aid)
    first = _made(auth_client, aid, "a lake at dawn")
    changed = _done(auth_client, _change(auth_client, "jobs", first["id"], prompt="add a red boat"))
    again = _done(auth_client, auth_client.post(f"/api/studio/jobs/{changed['id']}/retry"))
    cut = _done(auth_client, auth_client.post(f"/api/studio/jobs/{changed['id']}/remove-background"))
    from_cast = _done(auth_client, _change(auth_client, "assets", asset, prompt="give him a hat"))
    with SessionLocal() as db:
        def words(job_id: int) -> list[str]:
            return picture_change.words_behind(db, db.get(Job, job_id))

        assert words(first["id"]) == ["a lake at dawn"]
        assert words(changed["id"]) == words(again["id"]) == ["a lake at dawn", "add a red boat"]
        assert words(cut["id"]) == ["a lake at dawn", "add a red boat"]  # a cutout adds no words
        assert words(from_cast["id"]) == ["give him a hat"]  # a Cast picture has none
        # A frame of a clip: the picture the clip started from, then the clip's own words.
        clip = Job(owner_kind="avatar", owner_id=aid, output_kind="video_clip", prompt="the boat drifts",
                   first_frame_job_id=changed["id"], status="completed")
        db.add(clip)
        db.flush()
        nxt = Job(owner_kind="avatar", owner_id=aid, output_kind="video_clip", prompt="it reaches the shore",
                  status="completed", options_json={video_ops.CONTINUES: clip.id})
        db.add(nxt)
        db.flush()
        frame = Job(owner_kind="avatar", owner_id=aid, output_kind="image", prompt="Frame of a clip",
                    operation=video_ops.OP, source_job_id=nxt.id, status="completed")
        joined = Job(owner_kind="avatar", owner_id=aid, output_kind="video_clip", prompt="Joined clips",
                     operation=video_ops.JOIN_OP, status="completed", options_json={"job_ids": [clip.id, nxt.id]})
        db.add_all([frame, joined])
        db.commit()
        assert words(frame.id) == ["a lake at dawn", "add a red boat", "the boat drifts", "it reaches the shore"]
        assert set(words(joined.id)) == set(words(frame.id))
        assert words(999999) == [] and picture_change.words_behind(db, None) == []


def test_a_history_too_long_to_read_keeps_the_filter_on(auth_client, sent):
    """The walk reads the newest steps: what it leaves unread is the oldest
    part, which says who is in the picture."""
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job
    from app.services import picture_change, pipeline

    aid = _avatar(auth_client)
    first = _made(auth_client, aid, WOMAN)

    def chain(db, steps: int) -> int:
        """`steps` changes, one after another, from the first picture; the last one's id."""
        last = first["id"]
        for i in range(steps):
            row = Job(owner_kind="avatar", owner_id=aid, output_kind="image", prompt=f"change {i}",
                      operation=picture_change.OP, source_job_id=last, status="completed",
                      result_path=first["result_path"])
            db.add(row)
            db.flush()
            last = row.id
        db.commit()
        return last

    def run(db, source: int):
        job = picture_change.new_job(db, "make the sky stormy", None, source_job_id=source)
        db.add(job)
        db.commit()
        pipeline.run_studio_job(db, job.id)
        return sent[-1]["references"][0]

    with SessionLocal() as db:
        # The bound counts the first picture too: one step fewer is read to its start.
        whole = chain(db, picture_change.HISTORY_JOBS - 1)
        words, complete = picture_change.history(db, db.get(Job, whole))
        assert complete and words[0] == WOMAN and len(words) == picture_change.HISTORY_JOBS
        assert run(db, whole).cast_picture is False
        longer = chain(db, picture_change.HISTORY_JOBS)
        words, complete = picture_change.history(db, db.get(Job, longer))
        assert not complete and WOMAN not in words
        ref = run(db, longer)
        assert (ref.cast_picture, ref.adult_ok) == (True, False)


def test_over_the_cap_nothing_is_checked_or_queued(auth_client, sent, monkeypatch):
    from fastapi import HTTPException

    from app.api import studio

    aid = _avatar(auth_client)
    src = _picture(auth_client, aid)
    checked: list[str] = []

    def over():
        raise HTTPException(402, "over the monthly cap")

    monkeypatch.setattr(studio, "budget_guard", over)
    monkeypatch.setattr(studio, "_check_safety", lambda prompt, *a, **k: checked.append(prompt))
    sent.clear()
    assert _change(auth_client, "jobs", src["id"]).status_code == 402
    assert checked == [] and sent == []


# ---------- which models, and the shape ----------

# Two real OpenRouter listings (GET /images/models/{id}/endpoints, Dec 2026), trimmed.
RECRAFT_V2 = {"endpoints": [{"provider_name": "Recraft", "supported_parameters": {
    "aspect_ratio": {"type": "enum", "values": ["1:1", "2:1", "1:2", "3:2", "2:3", "4:3", "3:4", "5:4", "4:5",
                                                 "16:9", "9:16", "auto"]},
    "n": {"type": "range", "min": 1, "max": 6}},
    "pricing": [{"billable": "output_image", "unit": "image", "cost_usd": 0.022}]}]}
SEEDREAM_FLASH = {"endpoints": [{"provider_name": "Seed", "supported_parameters": {
    "resolution": {"type": "enum", "values": ["1K", "1.5K", "2K"]},
    "aspect_ratio": {"type": "enum", "values": ["1:1", "1:2", "2:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4",
                                                 "9:16", "16:9", "9:19.5", "19.5:9", "9:20", "20:9", "9:21", "21:9",
                                                 "auto"]},
    "n": {"type": "range", "min": 1, "max": 1},
    "input_references": {"type": "range", "min": 0, "max": 14}},
    "pricing": [{"billable": "output_image", "unit": "image", "cost_usd": 0.018},
                {"billable": "input_image", "unit": "image", "cost_usd": 0}]}]}


def test_openrouters_own_listing_says_which_models_take_a_picture(auth_client, monkeypatch):
    import httpx
    import respx

    from app.services import picture_change

    from .test_models_catalog import GEM, GEMINI_MODELS, OR, VIDEOS, _real

    _real(monkeypatch)
    listings = {"recraft/recraft-v2": RECRAFT_V2, "bytedance-seed/seedream-5-0-flash": SEEDREAM_FLASH}
    with respx.mock:
        # Both say they read pictures in the general list: only the listing knows which can be sent one.
        respx.get(f"{OR}/models").mock(return_value=httpx.Response(200, json={"data": [
            {"id": i, "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["image"]}}
            for i in listings]}))
        respx.get(f"{OR}/images/models").mock(return_value=httpx.Response(200, json={"data": [{"id": i} for i in listings]}))
        respx.get(f"{OR}/videos/models").mock(return_value=httpx.Response(200, json=VIDEOS))
        respx.get(f"{GEM}/models").mock(return_value=httpx.Response(200, json=GEMINI_MODELS))
        for i, listing in listings.items():
            respx.get(f"{OR}/images/models/{i}/endpoints").mock(return_value=httpx.Response(200, json=listing))
        assert auth_client.post("/api/models/refresh").status_code == 200
    assert picture_change.takers(listings) == {"bytedance-seed/seedream-5-0-flash"}
    rows = {m["id"]: m["takes_pictures"] for m in auth_client.get("/api/providers/openrouter/image-models").json()}
    assert (rows["recraft/recraft-v2"], rows["bytedance-seed/seedream-5-0-flash"]) == (False, True)


def test_a_runware_model_not_read_yet_goes_by_the_index(monkeypatch):
    from app.providers import runware

    monkeypatch.setattr(runware, "index_rows", lambda: [
        {"air": "made:1@1", "caps": ["edit", "image-to-image"]},
        {"air": "made:2@1", "caps": ["image-to-image", "text-to-image"]}])
    monkeypatch.setattr(runware, "schema", lambda model, fetch=True: None)
    assert runware.takes_reference_pictures("runware/made:1@1") is True
    assert runware.takes_reference_pictures("runware/made:2@1") is False
    assert runware.takes_reference_pictures("runware/made:3@1") is False


def test_the_changed_picture_keeps_the_originals_shape_where_the_model_can(monkeypatch):
    from app.services import image_settings

    listed = {"aspect_ratio": {"type": "enum", "values": ["1:1", "3:4", "4:3", "9:16", "16:9", "auto"]}}
    monkeypatch.setattr(image_settings, "_fetch_parameters", lambda model: listed if model == "made/listed" else None)
    near = image_settings.nearest_listed_aspect
    assert near("made/listed", 768, 1024) == "3:4" and near("made/listed", 1024, 768) == "4:3"
    assert near("made/listed", 1000, 1000) == "1:1" and near("made/listed", 1080, 1920) == "9:16"
    assert near("made/listed", 3000, 1000) == "16:9"  # the nearest it has
    # Unknown size, a model without a list, or one that keeps the shape itself: the caller's own.
    assert near("made/listed", 0, 0) is None and near("made/other", 768, 1024) is None
    assert near("sogni/x", 768, 1024) is None and near("runware/a:1@1", 768, 1024) is None
