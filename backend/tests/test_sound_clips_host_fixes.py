"""Sound Studio PR3 host review fixes: Resume takes the task it resumes,
Delete removes a story's audio and waits for a clip in flight, voice ids
are validated (and, with adult features on, must be listed voices that
aren't labelled as a child's), a failed QA retry keeps the paid first take,
one in-flight check for Generate, Resume, Preview, Regenerate and Delete,
a voice that reads something else is never kept, request errors as 4xx,
Cancel during a regenerate or preview lock, and estimates that count a
repeated clip once."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from . import test_sound_clips as _clip_tests
from .test_adult_features_off import _clean, _reset
from .test_sound_clips import SMALL, _clips, _generate, _spend_rows
from .test_sound_clips_fixes import _fails_once_for, _mp3, _progress
from .test_sound_scripts import _cancel_during, _db, _new, _story

calls = _clip_tests.calls  # the fixture: every paid mock voice and sound call


def _adult(monkeypatch) -> None:  # noqa: ANN001
    """Adult features on (the default), whatever the run's environment says."""
    monkeypatch.delenv("ADULT_FEATURES", raising=False)
    _reset()


def _set(sid: int, **fields) -> None:  # noqa: ANN003
    from app import models

    db = _db()
    try:
        db.query(models.SoundStory).filter(models.SoundStory.id == sid).update(fields, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _cancel(sid: int) -> None:
    from app import models
    from app.services import sound_studio

    db = _db()
    try:
        sound_studio.cancel(db, db.get(models.SoundStory, sid))
    finally:
        db.close()


# ---------- item 1: Resume resumes only the task it names ----------


def _both_resumable(auth_client, calls, monkeypatch) -> int:  # noqa: ANN001
    """A Write cancelled after two chapters, then a clips run cancelled
    after its first clip: both the writer and the clips can be resumed."""
    from app.providers.mock_chat import MockChatProvider

    s = _new(auth_client)
    real = _cancel_during(1, monkeypatch)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    monkeypatch.setattr(MockChatProvider, "story_chapter", real)
    got = _story(auth_client, s["id"])
    assert got["status"] == "cancelled" and got["writer"]["chapters_done"] == 2

    def hook(kind, n):  # noqa: ANN001
        if kind == "tts" and n == 1:
            _cancel(s["id"])

    calls["hook"] = hook
    _generate(auth_client, s["id"])
    calls["hook"] = None
    got = _story(auth_client, s["id"])
    assert got["status"] == "cancelled" and got["clips"]["can_resume"] and got["can_resume"]
    return s["id"]


def test_resume_writer_resumes_the_writer_and_never_starts_a_clips_run(auth_client, calls, monkeypatch):
    from app.providers import mock_chat

    sid = _both_resumable(auth_client, calls, monkeypatch)
    paid = (len(calls["tts"]), len(calls["sfx"]))
    # No task while both could go: refused, nothing claimed or paid.
    r = auth_client.post(f"/api/sound/stories/{sid}/resume")
    assert r.status_code == 422 and _story(auth_client, sid)["status"] == "cancelled"
    mock_chat.STORY_CALLS.clear()
    r = auth_client.post(f"/api/sound/stories/{sid}/resume", json={"task": "writer"})
    assert r.status_code == 202, r.text
    assert r.json()["price"]["calls"] == 4
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and got["writer"]["finished"]
    assert [k for k, _ in mock_chat.STORY_CALLS] == ["chapter"] * 4
    # No clip was made, nothing spent on voices or sounds.
    assert (len(calls["tts"]), len(calls["sfx"])) == paid


def test_resume_clips_resumes_the_clips_and_never_the_writer(auth_client, calls, monkeypatch):
    from app.providers import mock_chat

    sid = _both_resumable(auth_client, calls, monkeypatch)
    before = _story(auth_client, sid)["script_text"]
    mock_chat.STORY_CALLS.clear()
    n = len(calls["tts"])
    r = auth_client.post(f"/api/sound/stories/{sid}/resume", json={"task": "clips"})
    assert r.status_code == 202, r.text
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and got["clips"]["finished"]
    assert len(calls["tts"]) > n and mock_chat.STORY_CALLS == []
    assert got["script_text"] == before and not got["writer"]["finished"]


def test_resume_refuses_a_task_that_cant_be_resumed(auth_client, calls):
    s = _new(auth_client, script_text=SMALL)

    def hook(kind, n):  # noqa: ANN001
        if kind == "tts" and n == 1:
            _cancel(s["id"])

    calls["hook"] = hook
    _generate(auth_client, s["id"])
    calls["hook"] = None
    # Only the clips stopped: the writer has nothing to resume.
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "writer"}).status_code == 409
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "nope"}).status_code == 422
    assert len(calls["tts"]) == 1
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "clips"}).status_code == 202
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "clips"}).status_code == 409


# ---------- item 2 / item 5: Delete removes the audio, waits for a clip in flight ----------


def _story_folder(sid: int) -> Path:
    from app.config import get_settings

    return get_settings().data_path / "sound" / "stories" / str(sid)


def test_delete_removes_the_story_audio_and_doesnt_make_the_folder(auth_client, calls):
    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    assert auth_client.post(f"/api/sound/stories/{s['id']}/preview", json={"chapter": 1}).status_code == 200
    folder = _story_folder(s["id"])
    takes = [t["url"] for b in _clips(auth_client, s["id"])["clips"] for t in b["takes"]]
    assert folder.is_dir() and any(folder.rglob("*.wav")) and any(folder.glob("preview-*.mp3")) and takes
    assert auth_client.delete(f"/api/sound/stories/{s['id']}").status_code == 204
    assert not folder.exists()
    # A story that never made a clip: nothing to remove, and nothing made.
    t = _new(auth_client, title="Empty", script_text=SMALL)
    assert auth_client.delete(f"/api/sound/stories/{t['id']}").status_code == 204
    assert not _story_folder(t["id"]).exists()


def test_delete_waits_for_a_clip_in_flight(auth_client, calls, monkeypatch):
    from app.workers import queue

    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    folder = _story_folder(s["id"])
    # A cancelled clips job whose clip is still being made...
    _set(s["id"], status="cancelled", claim_token="run:job", queue_job_id="rq-7",
         progress_json={"task": "clips", "previous": "ready"})
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "alive")
    assert auth_client.delete(f"/api/sound/stories/{s['id']}").status_code == 409
    # ...or a cancelled regenerate or preview (no queue entry, a fresh heartbeat).
    _set(s["id"], claim_token="run:lock", queue_job_id="", heartbeat_at=datetime.utcnow())
    assert auth_client.delete(f"/api/sound/stories/{s['id']}").status_code == 409
    assert _story(auth_client, s["id"])["id"] == s["id"] and folder.is_dir()
    # Once it is done (the heartbeat aged out), the delete goes through.
    _set(s["id"], heartbeat_at=datetime.utcnow() - timedelta(hours=1))
    assert auth_client.delete(f"/api/sound/stories/{s['id']}").status_code == 204
    assert not folder.exists()


def test_preview_regenerate_and_generate_wait_for_a_cancelled_lock_in_flight(auth_client, calls):
    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    block = next(b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice")
    n = (len(calls["tts"]), len(_spend_rows()))
    # Right after a Cancel of a regenerate: the story is back to ready, the
    # request's clip still in flight (its generation, no queue entry).
    _set(s["id"], status="ready", claim_token="run:lock", queue_job_id="", heartbeat_at=datetime.utcnow())
    assert auth_client.post(f"/api/sound/stories/{s['id']}/preview", json={"chapter": 1}).status_code == 409
    r = auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate", json={"cue_key": block["key"]})
    assert r.status_code == 409
    assert _generate(auth_client, s["id"], ok=False).status_code == 409
    assert (len(calls["tts"]), len(_spend_rows())) == n
    _set(s["id"], heartbeat_at=datetime.utcnow() - timedelta(hours=1))
    r = auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate", json={"cue_key": block["key"]})
    assert r.status_code == 200, r.text


# ---------- item 6: Cancel during a regenerate or preview lock ----------


def test_cancel_during_a_regenerate_gives_back_the_task_and_error_and_lets_go(auth_client, calls):
    from app import models
    from app.services import sound_clips

    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    block = next(b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice")
    # A clips run that stopped on the budget, then a new take of one clip.
    _set(s["id"], status="failed", error=sound_clips.BUDGET_REACHED,
         progress_json={**_progress(s["id"]), "task": "clips", "previous": "ready"})
    seen = {}

    def hook(kind, n):  # noqa: ANN001
        _cancel(s["id"])
        db = _db()
        try:
            story = db.get(models.SoundStory, s["id"])
            seen["in_flight"] = sound_clips.in_flight(story)
            seen["status"], seen["error"] = story.status, story.error
            seen["progress"] = dict(story.progress_json or {})
        finally:
            db.close()

    calls["hook"] = hook
    r = auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate", json={"cue_key": block["key"]})
    calls["hook"] = None
    assert r.status_code == 200, r.text  # the take in flight is paid for and kept
    # While the clip was in flight: the story was back to what it was, its
    # error and task kept, and it counted as in flight.
    assert seen["in_flight"] is True
    assert seen["status"] == "failed" and seen["error"] == sound_clips.BUDGET_REACHED
    assert seen["progress"]["task"] == "clips" and "held_from" not in seen["progress"]
    got = _story(auth_client, s["id"])
    assert got["status"] == "failed" and got["error"] == sound_clips.BUDGET_REACHED and got["clips"]["can_resume"]
    db = _db()
    try:
        story = db.get(models.SoundStory, s["id"])
        assert story.claim_token == "" and not sound_clips.in_flight(story)
    finally:
        db.close()
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "clips"}).status_code == 202


def test_a_regenerate_keeps_the_story_error(auth_client, calls):
    from app.services import sound_clips

    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    block = next(b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice")
    _set(s["id"], status="failed", error=sound_clips.BUDGET_REACHED,
         progress_json={**_progress(s["id"]), "task": "clips", "previous": "ready"})
    r = auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate", json={"cue_key": block["key"]})
    assert r.status_code == 200, r.text
    got = _story(auth_client, s["id"])
    assert got["status"] == "failed" and got["error"] == sound_clips.BUDGET_REACHED


# ---------- item 3: voice ids ----------


@pytest.mark.parametrize("bad", ["../voices", "a b", "x/y", "v?x=1", "é", "v" * 65])
def test_a_malformed_voice_id_is_refused(auth_client, bad):
    s = _new(auth_client, script_text=SMALL)
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": bad}}})
    assert r.status_code == 422


@respx.mock
def test_the_voice_id_is_quoted_in_the_elevenlabs_url_and_labels_are_kept(client, monkeypatch):
    from app.providers.elevenlabs_tts import ElevenLabsTTSProvider

    from .test_models_catalog import _real

    _real(monkeypatch)
    route = respx.post(url__regex=r".*/text-to-speech/.*").mock(return_value=httpx.Response(200, content=b"x"))
    ElevenLabsTTSProvider(api_key="k").synthesize(text="Hi.", voice_id="a/../b?c")
    assert route.calls[0].request.url.raw_path.decode().split("?")[0].endswith("/text-to-speech/a%2F..%2Fb%3Fc")
    respx.get(url__regex=r".*/voices$").mock(return_value=httpx.Response(200, json={"voices": [
        {"voice_id": "v1", "name": "Ava", "labels": {"age": "middle_aged", "gender": "female"}}]}))
    (v,) = ElevenLabsTTSProvider(api_key="k").list_voices()
    assert v["voice_id"] == "v1" and v["labels"] == {"age": "middle_aged", "gender": "female"}


VOICES = [
    {"voice_id": "kid-voice", "name": "Timmy", "labels": {"age": "child", "gender": "male"}},
    {"voice_id": "teen_voice", "name": "Skater", "labels": {"age": "teenager"}},
    {"voice_id": "young-voice", "name": "Lena", "labels": {"age": "young", "accent": "british"}},
    {"voice_id": "girl-voice", "name": "Pip", "description": "a bright young girl", "labels": {"age": "young"}},
    {"voice_id": "little-one", "name": "Little Bea", "labels": {}},
    {"voice_id": "Kiddo1", "name": "Kiddo voice", "labels": {}},
    {"voice_id": "adult-voice", "name": "Ava", "labels": {"age": "middle_aged", "gender": "female"}},
]


@pytest.mark.parametrize("vid", ["kid-voice", "teen_voice", "girl-voice", "little-one"])
def test_a_child_labelled_voice_is_refused_on_an_adult_cast(auth_client, calls, monkeypatch, vid):
    from app.providers.mock_tts import MockTTSProvider

    _adult(monkeypatch)
    monkeypatch.setattr(MockTTSProvider, "list_voices", lambda self: [dict(v) for v in VOICES])
    s = _new(auth_client, script_text=SMALL)  # MARA: an adult woman in her thirties
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": vid}}})
    assert r.status_code == 422 and "child's voice" in r.json()["detail"]
    ok = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "adult-voice"}}})
    assert ok.status_code == 200, ok.text
    # Saved before (or by another path): refused again before anything is paid.
    _set(s["id"], cast_json={"MARA": {"voice_id": vid}})
    assert _generate(auth_client, s["id"], ok=False).status_code == 422
    assert auth_client.post(f"/api/sound/stories/{s['id']}/preview", json={"chapter": 1}).status_code == 422
    assert calls["tts"] == [] and _spend_rows() == []
    assert _story(auth_client, s["id"])["status"] == "ready"


def test_a_young_adult_voice_is_allowed_on_an_adult_cast(auth_client, calls, monkeypatch):
    """ElevenLabs' age label "young" means a young adult: not refused on its
    own (the owner's call), while "a young girl" is (girl-voice above)."""
    from app.providers.mock_tts import MockTTSProvider

    _adult(monkeypatch)
    monkeypatch.setattr(MockTTSProvider, "list_voices", lambda self: [dict(v) for v in VOICES])
    s = _new(auth_client, script_text=SMALL)
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "young-voice"}}})
    assert r.status_code == 200, r.text


def test_the_story_job_refuses_a_child_voice_too(auth_client, calls, monkeypatch):
    from app import models
    from app.providers.mock_tts import MockTTSProvider
    from app.services import sound_studio
    from app.workers.jobs import story_clips_job

    _adult(monkeypatch)
    monkeypatch.setattr(MockTTSProvider, "list_voices", lambda self: [dict(v) for v in VOICES])
    s = _new(auth_client, script_text=SMALL)
    _set(s["id"], cast_json={"NARRATOR": {"voice_id": "Kiddo1"}})
    db = _db()
    try:
        token, _ = sound_studio.claim(db, db.get(models.SoundStory, s["id"]), sound_studio.CLIPS_KEY,
                                      status="generating")
    finally:
        db.close()
    story_clips_job(s["id"], claim_token=token)
    got = _story(auth_client, s["id"])
    assert got["status"] == "failed" and "child's voice" in got["error"] and calls["tts"] == []


class _Listed:
    """A real (not mock) voice provider's list."""

    def list_voices(self):  # noqa: ANN201
        return [dict(v) for v in VOICES]


def test_with_adult_features_only_listed_voices_are_taken(auth_client, calls, monkeypatch):
    from app.providers import registry

    _adult(monkeypatch)
    monkeypatch.setattr(registry, "get_tts_for", lambda provider="", model="", voice="": _Listed())
    s = _new(auth_client, script_text=SMALL)
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "made-up"}}})
    assert r.status_code == 422 and "isn't one of the" in r.json()["detail"]
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "adult-voice"}}})
    assert r.status_code == 200, r.text

    class _Down:
        def list_voices(self):  # noqa: ANN201
            raise httpx.ConnectError("down")

    monkeypatch.setattr(registry, "get_tts_for", lambda provider="", model="", voice="": _Down())
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "adult-voice"}}})
    assert r.status_code == 502


def test_on_a_clean_deployment_voice_ids_are_only_validated(auth_client, calls, monkeypatch):
    from app.providers import registry

    _clean(monkeypatch)

    def never(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("the voice list isn't asked for")

    monkeypatch.setattr(registry, "get_tts_for", never)
    s = _new(auth_client, script_text=SMALL)
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"Mara": {"voice_id": "any-voice"}}})
    assert r.status_code == 200, r.text
    assert auth_client.patch(f"/api/sound/stories/{s['id']}",
                             json={"cast": {"Mara": {"voice_id": "a b"}}}).status_code == 422


def test_child_voice_words():
    from app.services import sound_clips

    # A bare "young" age label (Lena) is a young adult, not a child.
    assert [sound_clips.child_voice(v) for v in VOICES] == [True, True, False, True, True, True, False]
    assert not sound_clips.child_voice({"name": "Kidman", "labels": {"description": "warm, mature"}})


# ---------- item 4: a failed QA retry keeps the paid first take ----------


def test_a_voice_retry_that_errors_keeps_the_paid_first_take_flagged(auth_client, calls, monkeypatch):
    _fails_once_for(monkeypatch, "pine")  # the pine clip fails its check every time

    def hook(kind, n):  # noqa: ANN001
        pine = [c for c in calls["tts"] if "pine" in c["text"]]
        if kind == "tts" and "pine" in calls["tts"][-1]["text"] and len(pine) == 2:
            raise httpx.ReadTimeout("the retry timed out")

    calls["hook"] = hook
    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    calls["hook"] = None
    got = _story(auth_client, s["id"])
    assert got["status"] == "ready", got["error"]
    first = next(b for b in _clips(auth_client, s["id"])["clips"] if "pine" in (b.get("text") or ""))
    assert first["state"] == "flagged" and first["takes"][0]["error"].startswith("too fast")
    assert "retry failed" in first["takes"][0]["error"] and first["takes"][0]["attempts"] == 1
    # Generate and Resume never pay for it again.
    n = len(calls["tts"])
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()["generate"]
    assert est["missing"] == 0
    _generate(auth_client, s["id"], ok=False)
    assert len(calls["tts"]) == n


def test_a_sound_retry_that_errors_keeps_the_first_take_and_never_caches_it(auth_client, calls, monkeypatch,
                                                                            tmp_path):
    from app import models
    from app.providers.sound import MockSoundProvider

    silent = _mp3(tmp_path / "silent.mp3", src="anullsrc=r=44100:cl=mono", seconds=4).read_bytes()
    recorded = MockSoundProvider.generate
    n = {"calls": 0}

    def gen(self, *, prompt, duration_seconds=30.0, loop=True, prompt_influence=0.5):  # noqa: ANN001
        out = recorded(self, prompt=prompt, duration_seconds=duration_seconds, loop=loop,
                       prompt_influence=prompt_influence)
        n["calls"] += 1
        if n["calls"] == 2:
            raise RuntimeError("sound provider broke")
        return silent if n["calls"] == 1 else out

    monkeypatch.setattr(MockSoundProvider, "generate", gen)
    a = _new(auth_client, script_text="The wind rises.\n[sfx: distant wind | 4s]\n")
    _generate(auth_client, a["id"])
    assert _story(auth_client, a["id"])["status"] == "ready"
    cue = next(b for b in _clips(auth_client, a["id"])["clips"] if b["kind"] == "sfx")
    assert cue["state"] == "flagged" and "retry failed" in cue["takes"][0]["error"]
    db = _db()
    try:
        failed = db.query(models.SoundAsset).filter(models.SoundAsset.tags == "qa-failed").all()
        assert len(failed) == 1 and failed[0].key_hash is None
    finally:
        db.close()
    # The next story doesn't get the failed (silent) sound from the cache.
    b = _new(auth_client, title="B", script_text="Later.\n[sfx: distant wind | 4s]\n")
    _generate(auth_client, b["id"])
    cue = next(x for x in _clips(auth_client, b["id"])["clips"] if x["kind"] == "sfx")
    assert cue["state"] == "done" and n["calls"] == 3


# ---------- item 6: a voice that reads something else ----------


def test_transcript_matches():
    from app.providers.openrouter_tts import transcript_matches

    line = "The rain had not stopped for three days, and the cabin smelled of pine."
    assert transcript_matches(line, "The rain had not stopped for 3 days and the cabin smelled of pine")
    assert transcript_matches("[whispers] Close it, please.", "Close it please.")
    assert not transcript_matches(line, "I'm sorry, but I can't help with that request.")
    assert not transcript_matches(line, "")


@respx.mock
def test_a_spoken_refusal_from_a_chat_audio_voice_is_never_returned(client, monkeypatch):
    from app.providers.openrouter_tts import OpenRouterTTSProvider, SpokenMismatch

    from .test_models_catalog import OR, _real

    _real(monkeypatch)

    def sse(transcript: str) -> bytes:
        evt = {"choices": [{"delta": {"audio": {"data": "AAAA", "transcript": transcript}}}]}
        return ("data: " + json.dumps(evt) + "\n\ndata: [DONE]\n\n").encode()

    route = respx.post(f"{OR}/chat/completions")
    route.mock(return_value=httpx.Response(200, content=sse("I'm sorry, I can't read that."),
                                           headers={"content-type": "text/event-stream"}))
    p = OpenRouterTTSProvider(model="openai/gpt-audio-mini")
    with pytest.raises(SpokenMismatch):
        p.synthesize(text="She listened to the rain.", voice_id="", settings={"story_markup": True})
    route.mock(return_value=httpx.Response(200, content=sse("She listened to the rain."),
                                           headers={"content-type": "text/event-stream"}))
    assert p.synthesize(text="She listened to the rain.", voice_id="",
                        settings={"story_markup": True})[:4] == b"RIFF"


def test_a_misread_clip_is_retried_then_flagged_without_its_audio(auth_client, calls, monkeypatch):
    from app.providers.mock_tts import MockTTSProvider
    from app.providers.openrouter_tts import SpokenMismatch
    from app.services import sound_clips

    recorded = MockTTSProvider.synthesize

    def misread(self, *, text, voice_id, settings=None):  # noqa: ANN001
        out = recorded(self, text=text, voice_id=voice_id, settings=settings)
        if "pine" in text or ("porch" in text and sum("porch" in c["text"] for c in calls["tts"]) == 1):
            raise SpokenMismatch("The voice didn't read the line as written.")
        return out

    monkeypatch.setattr(MockTTSProvider, "synthesize", misread)
    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready"
    blocks = _clips(auth_client, s["id"])["clips"]
    pine = next(b for b in blocks if "pine" in (b.get("text") or ""))
    take = pine["takes"][0]
    assert pine["state"] == "flagged" and take["error"] == sound_clips.MISREAD and take["attempts"] == 2
    assert take["duration"] == pytest.approx(0.05)  # a short silence, not what the voice said
    porch = next(b for b in blocks if "porch" in (b.get("text") or ""))
    assert porch["state"] == "done" and porch["takes"][0]["attempts"] == 2


# ---------- item 6: request errors are 4xx with a message ----------


def test_regenerate_and_preview_errors_are_4xx(auth_client, calls, monkeypatch):
    from app.services import sound_clips

    s = _new(auth_client, script_text=SMALL)
    _generate(auth_client, s["id"])
    block = next(b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice")

    def hook(kind, n):  # noqa: ANN001
        raise httpx.HTTPStatusError("500 from the provider", request=httpx.Request("POST", "https://x.test"),
                                    response=httpx.Response(500))

    calls["hook"] = hook
    r = auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate", json={"cue_key": block["key"]})
    assert r.status_code == 424 and "500 from the provider" in r.json()["detail"]
    calls["hook"] = None
    assert _story(auth_client, s["id"])["status"] == "ready"

    def no_ffmpeg(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("ffmpeg failed: broken pipe")

    monkeypatch.setattr(sound_clips, "mix", no_ffmpeg)
    r = auth_client.post(f"/api/sound/stories/{s['id']}/preview", json={"chapter": 1})
    assert r.status_code == 424 and "ffmpeg failed" in r.json()["detail"]
    assert _story(auth_client, s["id"])["status"] == "ready"


def test_a_library_sound_gone_mid_regenerate_is_a_422(auth_client, calls, monkeypatch, tmp_path):
    from app.services import sound_clips

    from .test_sound_clips_fixes import _asset, _raw_story

    aid = _asset(tmp_path, "gentle rain on a tin roof")
    sid = _raw_story(f"Hello there.\n[sfx: #{aid}]\n")
    _generate(auth_client, sid)
    cue = next(b for b in _clips(auth_client, sid)["clips"] if b["kind"] == "sfx")
    real = sound_clips.make_clip

    def gone(db, story, clip, check, **kw):  # noqa: ANN001, ANN003, ANN202
        raise ValueError(f"Library sound #{aid} isn't there any more.")

    monkeypatch.setattr(sound_clips, "make_clip", gone)
    r = auth_client.post(f"/api/sound/stories/{sid}/clips/regenerate", json={"cue_key": cue["key"]})
    assert r.status_code == 422 and "isn't there any more" in r.json()["detail"]
    monkeypatch.setattr(sound_clips, "make_clip", real)
    assert _story(auth_client, sid)["status"] == "ready"


# ---------- item 6: estimates and the checks' spend ----------


def test_a_repeated_line_is_priced_and_paid_once(auth_client, calls):
    text = "@cast MARA [left]: adult woman in her thirties\nMARA: Hello there, my friend.\n[sfx: old door creaks | 2s]\nMARA: Hello there, my friend.\n"
    s = _new(auth_client, script_text=text)
    clips = _clips(auth_client, s["id"])["clips"]
    voices = [b for b in clips if b["kind"] == "voice"]
    assert len(voices) == 2
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()["generate"]
    assert est["missing"] == 2 and est["total"] == pytest.approx(round(voices[0]["cost"] + 2 * 0.002, 4), abs=1e-4)
    _generate(auth_client, s["id"])
    assert len(calls["tts"]) == 1 and len(calls["sfx"]) == 1


def test_the_checks_before_a_paid_request_are_billed_to_the_story(auth_client, calls, monkeypatch):
    from app import models
    from app.services import sound_studio, spend, story_script

    real = story_script.check_story

    def judged(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        spend.record_rate_card("mock", "chat", "mock-judge", 0.001, note="judge")
        return real(*a, **kw)

    s = _new(auth_client, script_text=SMALL)
    block = next(b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice")
    monkeypatch.setattr(story_script, "check_story", judged)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/clips/regenerate",
                            json={"cue_key": block["key"]}).status_code == 200
    db = _db()
    try:
        refs = [e.ref for e in db.query(models.SpendEntry).filter(models.SpendEntry.model == "mock-judge")]
    finally:
        db.close()
    assert refs and set(refs) == {sound_studio.ref(s["id"])}
