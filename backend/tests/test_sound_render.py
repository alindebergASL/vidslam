"""Sound Studio PR4a: the render of a whole story (services/audio_mix.py):
the timeline shared with the preview mix, the checks before a render (a
missing, outdated or unusable clip blocks it and nothing is spent), the
per-chapter mix cache, the master's loudness by style, the M4A / MP3 / WAV
exports with chapters, Cancel / Resume / the sweeper, the in-flight rules
between clips and renders, the files' routes (Range) and their cleanup."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_sound_clips import SMALL, Killed, _generate, _spend_rows, calls  # noqa: F401
from .test_sound_scripts import _db, _new, _story

# Two chapters, a sound under a line and one at an offset, a pause.
PLACED = """@cast NARRATOR [center]: calm adult narrator
@cast MARA [left]: adult woman in her thirties

# Chapter 1: The cabin
The rain had not stopped for three days, and the cabin smelled of pine and old smoke.
MARA: Did you hear that? Something moved out on the porch.
[sfx: soft wind | 2s | under]
The door swung open on its own, and a cold wind came in.
[sfx: kettle whistles | 2s | +1s]
(pause 1)

# Chapter 2: Morning
Morning came grey and quiet over the hills behind the cabin.
[sfx: old door creaks | 2s]
MARA: It was only the wind after all, I think.
"""


def _wav(path: Path, seconds: float, freq: int = 220, volume: float = 0.3) -> str:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={freq}:sample_rate=48000:duration={seconds}", "-af", f"volume={volume}",
                    str(path)], check=True)
    return str(path)


def _render(c, sid, fmt="m4a", per_chapter=False, status=202):
    r = c.post(f"/api/sound/stories/{sid}/render", json={"format": fmt, "per_chapter": per_chapter})
    assert r.status_code == status, r.text
    return r.json()


def _renders(c, sid):
    r = c.get(f"/api/sound/stories/{sid}/renders")
    assert r.status_code == 200, r.text
    return r.json()


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _file(c, url: str, **headers) -> object:
    return c.get(url, headers=headers)


@pytest.fixture
def counts(monkeypatch):
    """How many chapter mixes and masters a render makes."""
    from app.services import audio_mix

    out = {"mix": [], "master": 0, "hook": None}
    real_mix, real_master = audio_mix.mix_chapter, audio_mix.master

    def mix(span, path, style):  # noqa: ANN001
        out["mix"].append(span.index)
        got = real_mix(span, path, style)
        if out["hook"]:
            out["hook"](len(out["mix"]))
        return got

    def master(paths, path, style):  # noqa: ANN001
        out["master"] += 1
        return real_master(paths, path, style)

    monkeypatch.setattr(audio_mix, "mix_chapter", mix)
    monkeypatch.setattr(audio_mix, "master", master)
    return out


def _made(c, text=SMALL, style="cozy"):
    s = _new(c, script_text=text, settings={"style": style, "sfx_density": "medium"})
    _generate(c, s["id"])
    got = _story(c, s["id"])
    assert got["status"] == "ready", got["error"]
    return got


def _cancel(sid):
    from app import models
    from app.services import sound_studio

    db = _db()
    try:
        return sound_studio.cancel(db, db.get(models.SoundStory, sid))
    finally:
        db.close()


# ---------- the timeline: the preview's own spacing ----------


@pytest.mark.parametrize("style", ["cozy", "asmr"])
def test_the_timeline_is_the_preview_mix_spacing(tmp_path, monkeypatch, style):
    from app.services import audio_mix, sound_clips, story_script

    doc = story_script.parse(PLACED, style=style, max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": style})
    rows = {c.key: SimpleNamespace(path=_wav(tmp_path / f"{c.key}.wav", 1.0 + 0.25 * n),
                                   duration_seconds=1.0 + 0.25 * n, fingerprint=c.fingerprint)
            for n, c in enumerate(clips)}
    graphs: list[str] = []
    shared: list[int] = []
    real_ffmpeg, real_timeline = sound_clips._ffmpeg, audio_mix.timeline

    def spy(args, timeout=600.0):  # noqa: ANN001
        for opt in ("-filter_complex_script", "-/filter_complex"):
            if opt in args:
                graphs.append(Path(args[args.index(opt) + 1]).read_text())
        return real_ffmpeg(args, timeout=timeout)

    def timeline(*a, **kw):  # noqa: ANN002, ANN003
        shared.append(1)
        return real_timeline(*a, **kw)

    monkeypatch.setattr(sound_clips, "_ffmpeg", spy)
    monkeypatch.setattr(audio_mix, "timeline", timeline)
    sound_clips.mix(doc, clips, rows, tmp_path / "preview.mp3", style=style)
    # The preview places its clips with the render's own timeline.
    assert shared == [1]
    delays = [int(part.split("adelay=")[1].split("|")[0]) for part in graphs[-1].split(";\n") if "adelay=" in part]
    tl = real_timeline(doc, clips, rows, style, current=True)
    assert delays == [max(0, int(round(p.start * 1000))) for p in tl.placed]
    kinds = [(p.kind, c.item.placement if c.kind == "sfx" else "") for p, c in zip(tl.placed, clips, strict=True)]
    assert kinds.count(("sfx", "under")) == 1 and kinds.count(("sfx", "offset")) == 1
    # under: at the last voice's start; +1s: a second past it; after: advances the clock.
    by_key = {p.key: p for p in tl.placed}
    voices = [p for p in tl.placed if p.kind == "voice"]
    under = next(by_key[c.key] for c in clips if c.kind == "sfx" and c.item.placement == "under")
    offset = next(by_key[c.key] for c in clips if c.kind == "sfx" and c.item.placement == "offset")
    assert under.start == voices[1].start and abs(offset.start - (voices[2].start + 1.0)) < 1e-6
    # Two chapters, one after the other, covering the whole timeline.
    assert [(s.index, s.title) for s in tl.chapters] == [(0, "Chapter 1: The cabin"), (1, "Chapter 2: Morning")]
    assert tl.chapters[0].start == 0 and tl.chapters[1].start == tl.chapters[0].end
    assert abs(tl.chapters[1].end - tl.end) < 1e-3
    if style == "asmr":
        # The chapter gap of an ASMR story ends chapter 1.
        last_voice = [p for p in tl.chapters[0].placed if p.kind == "voice"][-1]
        assert tl.chapters[1].start - (last_voice.start + last_voice.duration) >= sound_clips.ASMR_GAPS["chapter"]
    # A take made for another fingerprint isn't used by a render (current=True).
    stale = dict(rows)
    first = clips[0]
    stale[first.key] = SimpleNamespace(**{**vars(rows[first.key]), "fingerprint": "other"})
    assert first.key not in {p.key for p in real_timeline(doc, clips, stale, style, current=True).placed}
    assert first.key in {p.key for p in real_timeline(doc, clips, stale, style).placed}


# ---------- what blocks a render ----------


def test_a_missing_stale_or_unusable_clip_blocks_the_render_and_nothing_is_spent(auth_client, calls):  # noqa: F811
    from app import models

    s = _new(auth_client, script_text=SMALL)
    est = auth_client.get(f"/api/sound/stories/{s['id']}/render/estimate").json()
    assert est["total"] == 0 and not est["can_render"] and "Generate" in est["blocked"]
    assert {b["state"] for b in est["blockers"]} == {"missing"}
    r = auth_client.post(f"/api/sound/stories/{s['id']}/render", json={"format": "m4a"})
    assert r.status_code == 409 and "not made yet" in r.json()["detail"] and "Generate" in r.json()["detail"]
    assert _spend_rows() == [] and calls["tts"] == [] and calls["sfx"] == []
    _generate(auth_client, s["id"])
    paid = len(_spend_rows())
    est = auth_client.get(f"/api/sound/stories/{s['id']}/render/estimate").json()
    assert est["can_render"] and est["blockers"] == [] and est["chapters"] == 2 and est["duration"] > 10
    # An edited line is a clip not made yet...
    story = _story(auth_client, s["id"])
    text = story["script_text"].replace("It was only the wind after all, I think.", "It was only the wind.")
    assert auth_client.patch(f"/api/sound/stories/{s['id']}", json={
        "script_text": text, "script_version": story["script_version"]}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{s['id']}/render", json={"format": "mp3"})
    assert r.status_code == 409 and "1 clip not made yet" in r.json()["detail"], r.text
    # ...and another voice model makes every take outdated.
    assert auth_client.patch(f"/api/sound/stories/{s['id']}", json={
        "settings": {**story["settings"], "voice_model": "eleven_v3"}}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{s['id']}/render", json={"format": "mp3"})
    assert r.status_code == 409 and "older version of the script or another voice" in r.json()["detail"], r.text
    assert len(_spend_rows()) == paid
    _generate(auth_client, s["id"])
    paid = len(_spend_rows())
    # A take flagged with no usable audio (a refusal's stand-in).
    db = _db()
    try:
        row = db.query(models.SoundClip).filter(models.SoundClip.story_id == s["id"],
                                                models.SoundClip.kind == "voice",
                                                models.SoundClip.selected.is_(True)).order_by(
            models.SoundClip.id.desc()).first()
        row.status, row.params_json = "flagged", {**(row.params_json or {}), "rejected": True}
        db.commit()
        assert db.query(models.SoundRender).count() == 0
    finally:
        db.close()
    r = auth_client.post(f"/api/sound/stories/{s['id']}/render", json={"format": "m4a"})
    assert r.status_code == 409 and "flagged" in r.json()["detail"]
    # Nothing was claimed, made or spent by any of them.
    assert len(_spend_rows()) == paid and _story(auth_client, s["id"])["status"] == "ready"
    db = _db()
    try:
        assert db.query(models.SoundRender).count() == 0
    finally:
        db.close()


# ---------- render, export, chapters, loudness ----------


def test_render_m4a_and_mp3_with_chapters_and_the_timeline_length(auth_client, calls, counts):  # noqa: F811
    from app import models
    from app.services import audio_mix, sound_clips

    s = _made(auth_client)
    paid = len(_spend_rows())
    out = _render(auth_client, s["id"], "m4a", per_chapter=True)
    assert out["price"]["total"] == 0
    got = _renders(auth_client, s["id"])
    r = got["renders"][0]
    assert r["status"] == "completed", r["error"]
    assert counts["mix"] == [0, 1] and counts["master"] == 1
    assert _story(auth_client, s["id"])["status"] == "completed"
    # The length of the timeline, chapters with their titles.
    db = _db()
    try:
        story = db.get(models.SoundStory, s["id"])
        doc, clips = sound_clips.plan(story)
        tl = audio_mix.timeline(doc, clips, audio_mix.current_rows(db, story, clips), "cozy", current=True)
        row = db.get(models.SoundRender, r["id"])
        path = audio_mix.render_dir(s["id"]) / str(r["id"]) / "story.m4a"
    finally:
        db.close()
    assert abs(r["duration"] - tl.length) < 0.25, (r["duration"], tl.length)
    probe = _probe(path)
    assert [c["tags"]["title"] for c in probe["chapters"]] == ["Chapter 1: The cabin", "Chapter 2: Morning"]
    assert abs(float(probe["chapters"][1]["start_time"]) - tl.chapters[0].length) < 0.05
    assert r["size"] == path.stat().st_size and r["size"] > 1000
    assert [c["title"] for c in r["chapters"]] == ["Chapter 1: The cabin", "Chapter 2: Morning"]
    # One file per chapter, and the loudness check stored.
    assert [f["kind"] for f in r["files"]].count("chapter") == 2
    assert abs(row.loudness_json["I"] - (-20.0)) <= 1.0 and row.loudness_json["preset"] == "default"
    assert row.loudness_json["TP"] <= -1.5 + 0.5
    # Another format reuses the master: no mix, no master, nothing spent.
    _render(auth_client, s["id"], "mp3")
    got = _renders(auth_client, s["id"])
    mp3 = got["renders"][0]
    assert mp3["status"] == "completed" and mp3["format"] == "mp3" and mp3["master_reused"]
    assert counts["mix"] == [0, 1] and counts["master"] == 1
    mp3_path = audio_mix.render_dir(s["id"]) / str(mp3["id"]) / "story.mp3"
    probe = _probe(mp3_path)
    assert [c["tags"]["title"] for c in probe["chapters"]] == ["Chapter 1: The cabin", "Chapter 2: Morning"]
    assert abs(float(probe["format"]["duration"]) - tl.length) < 0.25
    assert len(_spend_rows()) == paid
    # Both formats kept; a new M4A replaces the old one (its files too).
    assert sorted(x["format"] for x in got["renders"]) == ["m4a", "mp3"]
    _render(auth_client, s["id"], "m4a")
    got = _renders(auth_client, s["id"])
    assert sorted(x["format"] for x in got["renders"]) == ["m4a", "mp3"] and not path.parent.exists()
    assert counts["mix"] == [0, 1] and counts["master"] == 1
    # WAV with its chapters.txt.
    _render(auth_client, s["id"], "wav")
    wav = _renders(auth_client, s["id"])["renders"][0]
    assert wav["format"] == "wav" and {f["name"] for f in wav["files"]} == {"story.wav", "chapters.txt"}
    txt = auth_client.get(next(f["url"] for f in wav["files"] if f["name"] == "chapters.txt"))
    assert txt.status_code == 200 and txt.text.splitlines()[0] == "00:00:00.000 Chapter 1: The cabin"
    evs = auth_client.get("/api/events/recent?limit=200").json()["events"]
    mine = [e for e in evs if e["kind"] == "sound_story" and e["entity_id"] == s["id"]]
    assert any(e["title"].startswith("Render ready") for e in mine)
    assert any(e["status"] == "progress" and "chapters mixed" in e["title"] for e in mine)


@pytest.mark.parametrize("style,target,tp", [("asmr", -28.0, -3.0), ("sleep", -26.0, -2.0), ("cozy", -20.0, -1.5)])
def test_the_master_meets_the_style_target(tmp_path, style, target, tp):
    from app.services import audio_mix

    # Two "chapters" of tones at different levels with gaps, long enough to measure.
    a = tmp_path / "a.wav"
    b = tmp_path / "b.wav"
    for path, vol in ((a, 0.05), (b, 0.6)):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=330:sample_rate=48000:duration=12", "-f", "lavfi", "-i",
                        "anoisesrc=color=pink:amplitude=0.2:duration=12:sample_rate=48000",
                        "-filter_complex", f"[0:a][1:a]amix=inputs=2:normalize=0,volume={vol},"
                                           "apulsator=hz=0.5,aformat=channel_layouts=stereo",
                        "-c:a", "pcm_f32le", str(path)], check=True)
    loud = audio_mix.master([a, b], tmp_path / "m.wav", style)
    assert abs(loud["I"] - target) <= 1.0, loud
    assert loud["TP"] <= tp + 0.5, loud
    assert loud["target_I"] == target and loud["target_TP"] == tp
    again = audio_mix.loudness(tmp_path / "m.wav")
    assert abs(again["I"] - loud["I"]) < 0.05


def test_the_loudness_targets_come_from_the_config(monkeypatch):
    from app.config import get_settings
    from app.services import audio_mix

    assert audio_mix.targets("asmr") == (-28.0, -3.0, "asmr")
    assert audio_mix.targets("drama") == (-20.0, -1.5, "default")
    monkeypatch.setenv("SOUND_MASTER_TARGETS", json.dumps({"default": [-18, -1], "asmr": [-30, -4]}))
    get_settings.cache_clear()
    assert audio_mix.targets("asmr") == (-30.0, -4.0, "asmr")
    assert audio_mix.targets("sleep") == (-18.0, -1.0, "default")


# ---------- the chapter cache ----------


def test_editing_one_chapter_remixes_only_that_chapter(auth_client, calls, counts):  # noqa: F811
    s = _made(auth_client)
    _render(auth_client, s["id"])
    assert counts["mix"] == [0, 1]
    story = _story(auth_client, s["id"])
    text = story["script_text"].replace("It was only the wind after all, I think.", "It was only the wind, I think.")
    assert story["status"] == "completed"
    assert auth_client.patch(f"/api/sound/stories/{s['id']}", json={
        "script_text": text, "script_version": story["script_version"]}).status_code == 200
    # Edited: not finished any more; the render is from an older version.
    assert _story(auth_client, s["id"])["status"] == "ready"
    assert _renders(auth_client, s["id"])["renders"][0]["current"] is False
    calls["tts"].clear()
    _generate(auth_client, s["id"])
    assert len(calls["tts"]) == 1
    est = auth_client.get(f"/api/sound/stories/{s['id']}/render/estimate").json()
    assert est["chapters_mixed"] == 1 and not est["reuses_master"]
    _render(auth_client, s["id"])
    r = _renders(auth_client, s["id"])["renders"][0]
    assert r["status"] == "completed" and r["mixed"] == 1 and r["reused"] == 1
    assert counts["mix"] == [0, 1, 1] and counts["master"] == 2
    # Nothing changed since: the next render of that format mixes nothing.
    _render(auth_client, s["id"])
    assert counts["mix"] == [0, 1, 1] and counts["master"] == 2


# ---------- cancel, resume, the sweeper ----------


def test_cancel_mid_render_then_resume_reuses_the_mixed_chapters(auth_client, calls, counts):  # noqa: F811
    s = _made(auth_client)

    def hook(n):  # noqa: ANN001
        if n == 1:
            assert _cancel(s["id"])["action"] == "signalled"

    counts["hook"] = hook
    _render(auth_client, s["id"])
    got = _renders(auth_client, s["id"])
    r = got["renders"][0]
    # Stopped before the next chapter; the story is as it was.
    assert r["status"] == "cancelled" and counts["mix"] == [0] and counts["master"] == 0
    assert got["can_resume"] and not got["progress"]["running"]
    story = _story(auth_client, s["id"])
    assert story["status"] == "ready" and story["error"] == ""
    # The clips can be generated again meanwhile (nothing is in flight).
    assert auth_client.post(f"/api/sound/stories/{s['id']}/generate").status_code == 202
    counts["hook"] = None
    r = auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "render"})
    assert r.status_code == 202, r.text
    got = _renders(auth_client, s["id"])
    done = got["renders"][0]
    assert done["status"] == "completed" and done["format"] == "m4a"
    assert done["mixed"] == 1 and done["reused"] == 1 and counts["mix"] == [0, 1]
    # The stopped render was pruned once this one finished.
    assert [x["status"] for x in got["renders"]] == ["completed"] and not got["can_resume"]


def test_a_killed_render_is_swept_and_resume_reuses_its_chapters(auth_client, calls, counts):  # noqa: F811
    from app import models
    from app.services import audio_mix, sound_studio, sweepers
    from app.workers.jobs import story_render_job

    s = _made(auth_client)

    def hook(n):  # noqa: ANN001
        if n == 1:
            raise Killed()

    counts["hook"] = hook
    db = _db()
    try:
        story = db.get(models.SoundStory, s["id"])
        render = models.SoundRender(story_id=story.id, status="queued", files_json={"format": "mp3"})
        db.add(render)
        db.commit()
        token, _ = sound_studio.claim(db, story, sound_studio.RENDER_KEY, status="rendering",
                                      progress_extra={"render": {"id": render.id, "format": "mp3"}})
    finally:
        db.close()
    with pytest.raises(Killed):
        story_render_job(s["id"], claim_token=token)
    assert _story(auth_client, s["id"])["status"] == "rendering"
    old = datetime.utcnow() - timedelta(hours=6)
    db = _db()
    try:
        db.query(models.SoundStory).filter(models.SoundStory.id == s["id"]).update(
            {"updated_at": old, "heartbeat_at": old}, synchronize_session=False)
        db.commit()
    finally:
        db.close()
    assert sweepers.run_once()["sound"] == {"failed": 1}
    assert _story(auth_client, s["id"])["status"] == "ready"
    got = _renders(auth_client, s["id"])
    assert got["renders"][0]["status"] == "failed" and got["renders"][0]["error"] == sound_studio.STOPPED
    assert got["can_resume"]
    counts["hook"] = None
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume").status_code == 202
    done = _renders(auth_client, s["id"])["renders"][0]
    assert done["status"] == "completed" and done["format"] == "mp3" and done["reused"] == 1
    assert counts["mix"] == [0, 1]
    assert audio_mix.render_dir(s["id"]).exists()


# ---------- clips and renders don't overlap ----------


def test_no_render_while_clips_are_made_and_no_clips_while_rendering(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models
    from app.services import sound_clips, sound_studio
    from app.workers import queue

    s = _made(auth_client)
    sid = s["id"]
    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        token, _ = sound_studio.claim(db, story, sound_studio.CLIPS_KEY, status="generating")
    finally:
        db.close()
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "busy" in r.json()["detail"]
    assert not auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()["can_render"]
    # A cancelled clips run whose clip is still being made: still refused.
    db = _db()
    try:
        assert sound_studio.consume_claim(db, sid, token, status="generating")
        db.query(models.SoundStory).filter(models.SoundStory.id == sid).update(
            {"queue_job_id": "rq-clips-1"}, synchronize_session=False)
        db.commit()
    finally:
        db.close()
    _cancel(sid)
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "alive")
    assert _story(auth_client, sid)["status"] == "cancelled"
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "still being made" in r.json()["detail"]
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "gone")
    # ...and the other way round: a render holds the story.
    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        token, _ = sound_studio.claim(db, story, sound_studio.RENDER_KEY, status="rendering")
    finally:
        db.close()
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/preview", json={"first_minutes": 1}).status_code == 409
    key = sound_clips.plan(_story_row(sid))[1][0].key
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/regenerate", json={"cue_key": key}).status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/render", json={}).status_code == 409
    # A cancelled render still mixing its chapter: Generate waits for it.
    db = _db()
    try:
        assert sound_studio.consume_claim(db, sid, token, status="rendering")
        db.query(models.SoundStory).filter(models.SoundStory.id == sid).update(
            {"queue_job_id": "rq-render-1"}, synchronize_session=False)
        db.commit()
    finally:
        db.close()
    assert _cancel(sid)["action"] == "signalled"
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "alive")
    r = auth_client.post(f"/api/sound/stories/{sid}/generate")
    assert r.status_code == 409 and "still being made" in r.json()["detail"]
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "gone")
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 202


def _story_row(sid):
    from app import models

    db = _db()
    try:
        row = db.get(models.SoundStory, sid)
        db.expunge(row)
        return row
    finally:
        db.close()


# ---------- files: Range, download, delete ----------


def test_the_files_stream_with_range_and_download(auth_client, calls):  # noqa: F811
    s = _made(auth_client)
    _render(auth_client, s["id"], "m4a")
    r = _renders(auth_client, s["id"])["renders"][0]
    url = r["url"]
    full = auth_client.get(url)
    assert full.status_code == 200 and full.headers["content-type"] == "audio/mp4"
    assert full.headers.get("accept-ranges") == "bytes" and len(full.content) == r["size"]
    part = auth_client.get(url, headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.content) == 100 and part.content == full.content[:100]
    assert part.headers["content-range"] == f"bytes 0-99/{r['size']}"
    tail = auth_client.get(url, headers={"Range": f"bytes={r['size'] - 10}-"})
    assert tail.status_code == 206 and tail.content == full.content[-10:]
    dl = auth_client.get(url + "?download=1")
    assert dl.status_code == 200 and dl.headers["content-disposition"].startswith("attachment")
    assert "inline" in full.headers.get("content-disposition", "inline")
    # Only the listed files are served.
    base = url.rsplit("/", 1)[0]
    assert auth_client.get(f"{base}/..%2Fchapters").status_code == 404
    assert auth_client.get(f"{base}/nothing.m4a").status_code == 404
    _render(auth_client, s["id"], "mp3")
    mp3 = _renders(auth_client, s["id"])["renders"][0]
    assert auth_client.get(mp3["url"]).headers["content-type"] == "audio/mpeg"


def test_deleting_the_story_removes_its_render_files(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import audio_mix

    s = _made(auth_client)
    _render(auth_client, s["id"], "mp3", per_chapter=True)
    folder = audio_mix.render_dir(s["id"])
    assert any(folder.rglob("*.mp3")) and any((folder / "chapters").glob("*.wav"))
    assert auth_client.delete(f"/api/sound/stories/{s['id']}").status_code == 204
    assert not folder.exists() and not folder.parent.exists()
    db = _db()
    try:
        assert db.query(models.SoundRender).filter(models.SoundRender.story_id == s["id"]).count() == 0
    finally:
        db.close()
