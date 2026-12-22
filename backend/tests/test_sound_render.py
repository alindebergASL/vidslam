"""Sound Studio PR4a: the render of a whole story (services/audio_mix.py):
the timeline shared with the preview mix, what blocks a render, the bounded
block mix, chapter edges, the master by profile, the M4A / MP3 / WAV exports
with chapters, a render being free, Cancel and the sweeper, an atomic
failure, the in-flight rules between clips and renders, retention, voice
placement and the clean-deployment guard."""
from __future__ import annotations

import json
import math
import struct
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_adult_features_off import _clean
from .test_sound_clips import SMALL, _generate, _spend_rows, calls  # noqa: F401
from .test_sound_scripts import _db, _new, _story

SR = 48000


# ---------- helpers ----------


def _tone(path: Path, seconds: float, freq: int = 220, volume: float = 0.3, channels: int = 1) -> str:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={freq}:sample_rate={SR}:duration={seconds}", "-af", f"volume={volume}",
                    "-ac", str(channels), str(path)], check=True)
    return str(path)


def _noise(path: Path, seconds: float, amplitude: float = 0.3) -> str:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"anoisesrc=color=white:amplitude={amplitude}:duration={seconds}:sample_rate={SR}:seed=3",
                    "-ac", "2", str(path)], check=True)
    return str(path)


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-show_streams", "-of", "json",
                          str(path)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _audio(probe: dict) -> dict:
    return next(s for s in probe["streams"] if s.get("codec_type") == "audio")


def _pcm(path: Path, channels: int = 2) -> list[tuple[int, ...]]:
    """16-bit samples of a file at 48 kHz, as frames."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", str(channels), "-ar",
                          str(SR), "-"], capture_output=True, check=True).stdout
    n = len(raw) // 2
    flat = struct.unpack(f"<{n}h", raw)
    return [flat[i:i + channels] for i in range(0, n, channels)]


def _db_rms(frames, a: float, b: float, ch: int = 0) -> float:  # noqa: ANN001
    seg = frames[int(a * SR):int(b * SR)]
    if not seg:
        return -120.0
    rms = math.sqrt(sum(f[ch] * f[ch] for f in seg) / len(seg))
    return 20 * math.log10(rms / 32768 + 1e-12)


def _render(c, sid, status=202, **body):  # noqa: ANN001
    r = c.post(f"/api/sound/stories/{sid}/render", json=body)
    assert r.status_code == status, r.text
    return r.json()


def _renders(c, sid):  # noqa: ANN001
    r = c.get(f"/api/sound/stories/{sid}/renders")
    assert r.status_code == 200, r.text
    return r.json()


def _made(c, text=SMALL, style="cozy", **kw):  # noqa: ANN001
    s = _new(c, script_text=text, settings={"style": style, "sfx_density": "medium"}, **kw)
    _generate(c, s["id"])
    got = _story(c, s["id"])
    assert got["status"] == "ready", got["error"]
    return got


def _rows(sid):  # noqa: ANN001
    from app import models

    db = _db()
    try:
        rows = (db.query(models.SoundRender).filter(models.SoundRender.story_id == sid)
                .order_by(models.SoundRender.id).all())
        for r in rows:
            db.expunge(r)
        return rows
    finally:
        db.close()


def _cancel(sid):  # noqa: ANN001
    from app import models
    from app.services import sound_studio

    db = _db()
    try:
        return sound_studio.cancel(db, db.get(models.SoundStory, sid))
    finally:
        db.close()


def _story_row(sid):  # noqa: ANN001
    from app import models

    db = _db()
    try:
        row = db.get(models.SoundStory, sid)
        db.expunge(row)
        return row
    finally:
        db.close()


def _plan(sid):  # noqa: ANN001
    """(doc, clips, rows, blockers, the render timeline) of a stored story."""
    from app import models
    from app.services import audio_mix, sound_studio

    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        doc, clips, rows, bad = audio_mix.plan_render(db, story)
        tl = audio_mix.render_timeline(doc, clips, rows, sound_studio.style_of(story))
        return doc, clips, rows, bad, tl
    finally:
        db.close()


def _fixture_rows(tmp_path, clips, durations=None):  # noqa: ANN001
    rows = {}
    for n, c in enumerate(clips):
        d = (durations or {}).get(c.key, 1.0 + 0.25 * (n % 3))
        path = (_tone(tmp_path / f"{c.key}.wav", d, 220 + 20 * n) if c.kind == "voice"
                else _noise(tmp_path / f"{c.key}.wav", d))
        rows[c.key] = SimpleNamespace(id=n + 1, path=path, duration_seconds=d, fingerprint=c.fingerprint)
    return rows


def _graphs(monkeypatch):  # noqa: ANN001
    from app.services import sound_clips

    out: list[str] = []
    real = sound_clips._ffmpeg

    def spy(args, timeout=600.0):  # noqa: ANN001
        for opt in ("-filter_complex_script", "-/filter_complex"):
            if opt in args:
                out.append(Path(args[args.index(opt) + 1]).read_text())
        return real(args, timeout=timeout)

    monkeypatch.setattr(sound_clips, "_ffmpeg", spy)
    return out


@pytest.fixture
def runs(monkeypatch):
    """Every command the render runs through renderer._run; `hook` may
    answer one instead (return (rc, output)) or run another (`real`)."""
    from app.services import renderer

    real = renderer._run
    out = {"cmds": [], "hook": None, "real": real}

    def spy(cmd, timeout=None, should_stop=None, stall=None):  # noqa: ANN001
        out["cmds"].append(list(cmd))
        if out["hook"] is not None:
            got = out["hook"](cmd, timeout, should_stop)
            if got is not None:
                return got
        return real(cmd, timeout=timeout, should_stop=should_stop, stall=stall)

    monkeypatch.setattr(renderer, "_run", spy)
    return out


# ---------- 1. the shared timeline ----------


CHAPTERS = ("@cast NARRATOR [center]: calm adult narrator\n@cast MARA [left]: adult woman\n\n"
            "# Chapter 1: The cabin\nThe rain had not stopped for three days.\nMARA: Did you hear that?\n"
            "[sfx: soft wind | 2s | under]\nThe door swung open.\n[sfx: kettle | 2s | +1s]\n(pause 1)\n\n"
            "# Chapter 2: Morning\nMorning came grey and quiet.\n[sfx: old door creaks | 2s]\nMARA: Only the wind.\n")


@pytest.mark.parametrize("style", ["cozy", "asmr"])
def test_the_preview_mix_is_built_from_the_render_timeline(tmp_path, monkeypatch, style):
    from app.services import audio_mix, sound_clips, story_script

    doc = story_script.parse(CHAPTERS, style=style, max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": style})
    rows = _fixture_rows(tmp_path, clips)
    graphs = _graphs(monkeypatch)
    seen: list[dict] = []
    real_timeline = audio_mix.timeline

    def timeline(*a, **kw):  # noqa: ANN002, ANN003
        seen.append(kw)
        return real_timeline(*a, **kw)

    monkeypatch.setattr(audio_mix, "timeline", timeline)
    sound_clips.mix(doc, clips, rows, tmp_path / "preview.mp3", style=style)
    assert len(seen) == 1 and seen[0].get("lead_in", 0.0) == 0.0  # the preview: no lead-in or tail
    tl = real_timeline(doc, clips, rows, style, chapter_gap=0.0)
    delays = [int(p.split("adelay=")[1].split("|")[0]) for p in graphs[-1].split(";\n") if "adelay=" in p]
    assert delays == [int(round(e.start * 1000)) for e in tl.events]
    # Chapters from the parsed items, contiguous, the first from 0.
    assert [(s.index, s.title) for s in tl.chapters] == [(0, "Chapter 1: The cabin"), (1, "Chapter 2: Morning")]
    assert tl.chapters[0].start == 0 and tl.chapters[1].start == tl.chapters[0].end
    assert tl.chapters[1].end == tl.length
    voices = [e for e in tl.events if e.kind == "voice"]
    placement = {c.key: c.item.placement for c in clips if c.kind == "sfx"}
    under = next(e for e in tl.events if placement.get(e.cue_key) == "under")
    offset = next(e for e in tl.events if placement.get(e.cue_key) == "offset")
    assert under.start == voices[1].start and abs(offset.start - (voices[2].start + 1.0)) < 1e-9
    # The render: lead-in and tail; a chapter gap, except for ASMR (in its clock already).
    name, prof = audio_mix.profile_for(style)
    rtl = real_timeline(doc, clips, rows, style, lead_in=prof["lead_in"], tail=prof["tail"])
    assert rtl.events[0].start == prof["lead_in"] and rtl.chapters[0].start == 0.0
    bare = real_timeline(doc, clips, rows, style, lead_in=prof["lead_in"], chapter_gap=0.0)
    gap = rtl.chapters[1].start - bare.chapters[1].start
    if style == "asmr":
        assert gap == 0.0 and name == "asmr"
    else:
        assert abs(gap - story_script.CHAPTER_GAP) < 1e-9
    assert abs(rtl.length - bare.length - gap - prof["tail"]) < 1e-9
    assert rtl.chapters[1].start >= max(e.end for e in rtl.events if e.chapter == 0) + gap


# ---------- 2. what blocks a render ----------


def test_placeholders_missing_and_changed_takes_block_and_qa_flags_render(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import audio_mix, sound_clips

    s = _made(auth_client)
    sid = s["id"]
    paid = len(_spend_rows())
    db = _db()
    try:
        real = [r for r in (db.query(models.SoundClip).filter(models.SoundClip.story_id == sid,
                                                              models.SoundClip.selected.is_(True))
                            .order_by(models.SoundClip.id).all()) if r.kind == "voice"][1]
        real_id, cue, line = real.id, real.cue_key, (real.params_json or {}).get("lines", [0])[0]
        # A refused retake: a placeholder, selected.
        db.query(models.SoundClip).filter(models.SoundClip.id == real_id).update({"selected": False})
        db.add(models.SoundClip(
            story_id=sid, cue_key=cue, chapter=real.chapter, seq=real.seq, kind="voice", take_no=2, selected=True,
            fingerprint=real.fingerprint, text_or_prompt=real.text_or_prompt, path=real.path,
            duration_seconds=0.05, status="flagged", error="ElevenLabs rejected this line (HTTP 400).",
            params_json={"rejected": True, "qa": {"silent": True, "unreadable": True}}))
        db.commit()
    finally:
        db.close()
    est = auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()
    assert est["total"] == 0 and not est["can_render"]
    assert [(b["key"], b["reason"]) for b in est["blockers"]] == [(cue, sound_clips.NO_AUDIO_TAKE)]
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and f"line {line} (MARA): no usable audio" in r.json()["detail"], r.text
    assert _rows(sid) == [] and not audio_mix.renders_dir(sid).exists()
    assert len(_spend_rows()) == paid
    # The earlier real take, picked again: it renders.
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/{real_id}/select").status_code == 200
    # A take flagged by its duration check renders as it is, and is counted.
    db = _db()
    try:
        db.query(models.SoundClip).filter(models.SoundClip.id == real_id).update(
            {"status": "flagged", "error": "The clip is 9.0 s for 20 characters."})
        db.commit()
    finally:
        db.close()
    est = auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()
    assert est["can_render"] and est["flagged_used"] == 1 and est["blockers"] == []
    _render(auth_client, sid)
    got = _renders(auth_client, sid)
    assert got["render"]["status"] == "completed" and got["render"]["outdated"] is False
    # A line edited: missing; another voice model: changed. Nothing spent.
    story = _story(auth_client, sid)
    text = story["script_text"].replace("It was only the wind after all, I think.", "It was only the wind.")
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={
        "script_text": text, "script_version": story["script_version"]}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "missing: Generate" in r.json()["detail"], r.text
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={
        "settings": {**story["settings"], "voice_model": "eleven_v3"}}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "changed since it was made: Generate" in r.json()["detail"], r.text
    assert _renders(auth_client, sid)["render"]["outdated"] is True
    assert len(_spend_rows()) == paid and len(_rows(sid)) == 1


def test_the_estimate_warns_only_when_beds_are_switched_off(auth_client, calls):  # noqa: F811
    # PR4b: beds are made by Generate and mixed, so the PR4a "not mixed
    # yet" warning is gone; a story with its beds switched off says so.
    from app.services import audio_mix

    with_bed = SMALL.replace("# Chapter 1: The cabin\n", "# Chapter 1: The cabin\n@bed ambience \"rain\"\n")
    s = _made(auth_client, with_bed)
    est = auth_client.get(f"/api/sound/stories/{s['id']}/render/estimate").json()
    assert est["warnings"] == [] and est["can_render"], est
    off = _new(auth_client, script_text=with_bed, settings={"style": "cozy", "sfx_density": "medium", "beds": False})
    _generate(auth_client, off["id"])
    est = auth_client.get(f"/api/sound/stories/{off['id']}/render/estimate").json()
    assert est["warnings"] == [audio_mix.BEDS_OFF] and est["can_render"], est
    plain = _made(auth_client)
    assert auth_client.get(f"/api/sound/stories/{plain['id']}/render/estimate").json()["warnings"] == []


# ---------- 3. the bounded block mix ----------


def test_a_long_headingless_story_is_mixed_in_bounded_blocks(tmp_path, runs):
    from app.services import audio_mix, sound_clips, story_script

    lines = ["@cast NARRATOR [left]: calm adult narrator", "@cast MARA [right]: adult woman"]
    for n in range(300):
        lines.append(f"{'NARRATOR' if n % 2 else 'MARA'}: Line number {n} of the night.")
        if n % 60 == 30:
            lines.append(f"[sfx: wind {n} | 2s | under]")
        if n % 60 == 45:
            lines.append(f"[sfx: owl {n} | 1s | +0.5s]")
    doc = story_script.parse("\n".join(lines) + "\n", style="cozy", max_minutes=600)
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    voice = _tone(tmp_path / "voice.wav", 1.0)
    sfx = _noise(tmp_path / "sfx.wav", 2.0)
    rows = {c.key: SimpleNamespace(id=n, path=voice if c.kind == "voice" else sfx,
                                   duration_seconds=1.0 if c.kind == "voice" else 2.0, fingerprint=c.fingerprint)
            for n, c in enumerate(clips)}
    assert sum(c.kind == "voice" for c in clips) >= 300 and sum(c.kind == "sfx" for c in clips) >= 8
    _, prof = audio_mix.profile_for("cozy")
    tl = audio_mix.timeline(doc, clips, rows, "cozy", lead_in=prof["lead_in"], tail=prof["tail"])
    assert len(tl.chapters) == 1 and len(tl.events) == len(clips)
    started = time.monotonic()
    paths, blocks = audio_mix.mix_blocks(tl, tmp_path / "scratch", "cozy")
    took = time.monotonic() - started
    print(f"bounded mix of {len(tl.events)} takes in {len(blocks)} blocks: {took:.1f} s")
    assert took < 60.0, took
    assert max(cmd.count("-i") for cmd in runs["cmds"]) <= audio_mix.MAX_INPUTS
    assert len(blocks) >= 300 // audio_mix.BLOCK_EVENTS
    lst = audio_mix.concat_list(paths, tmp_path / "list.txt")
    joined = tmp_path / "joined.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                    str(joined)], check=True)
    assert int(_audio(_probe(joined))["duration_ts"]) == tl.samples


def test_a_block_with_no_safe_cut_is_mixed_in_groups_of_64(tmp_path, runs):
    from app.services import audio_mix

    pad = _tone(tmp_path / "long.wav", 1.0)
    # 80 sounds, each starting before the one before ends: no safe cut.
    events = [audio_mix.Event(start=0.01 * n, dur=1.0, kind="sfx", path=pad) for n in range(80)]
    tl = audio_mix.Timeline(events, [audio_mix.ChapterSpan(0, "", 0.0, 1.8)], 1.8)
    assert len(audio_mix.cut_blocks(tl)) == 1
    block = audio_mix.cut_blocks(tl)[0]
    out = audio_mix.mix_block(block, tmp_path / "b.wav", "cozy")
    assert max(cmd.count("-i") for cmd in runs["cmds"]) <= audio_mix.MAX_INPUTS
    assert int(_audio(_probe(out))["duration_ts"]) == block.n


# ---------- 4. chapter edges ----------


def test_chapters_are_self_contained_and_their_edges_exact(tmp_path):
    from app.services import audio_mix, sound_clips, story_script

    text = ("@cast NARRATOR [center]: calm adult narrator\n# One\nThe first line of the night.\n"
            "[sfx: wind | 10s | +3s]\n# Two\n[sfx: rain | 4s | under]\nThe second chapter starts here.\n")
    doc = story_script.parse(text, style="cozy", max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    assert [c.kind for c in clips] == ["voice", "sfx", "sfx", "voice"]
    rows = _fixture_rows(tmp_path, clips, {clips[0].key: 2.0, clips[1].key: 10.0, clips[2].key: 4.0,
                                           clips[3].key: 2.0})
    _, prof = audio_mix.profile_for("cozy")
    tl = audio_mix.timeline(doc, clips, rows, "cozy", lead_in=prof["lead_in"], tail=prof["tail"])
    wind = next(e for e in tl.events if e.cue_key == clips[1].key)
    rain = next(e for e in tl.events if e.cue_key == clips[2].key)
    lead = prof["lead_in"]
    assert abs(wind.start - (lead + 3.0)) < 1e-9
    ch2 = max(lead + 2.0 + sound_clips.BREATH, wind.end) + story_script.CHAPTER_GAP
    assert abs(tl.chapters[1].start - ch2) < 1e-9 and abs(rain.start - ch2) < 1e-9
    made = audio_mix.render_files(tl, tmp_path / "scratch", "cozy", "Edges", wav=True)
    probe = _probe(tmp_path / "scratch" / "story.m4a")
    chs = probe["chapters"]
    assert len(chs) == 2 and abs(float(chs[1]["start_time"]) - ch2) < 0.001
    assert abs(float(chs[0]["end_time"]) - ch2) < 0.001
    assert made["samples"] == tl.samples and abs(made["duration"] - tl.length) < 0.001
    frames = _pcm(tmp_path / "scratch" / "story.wav", 1)
    # The wind sounds to its end, then the chapter gap is silent; the rain starts with chapter 2.
    assert _db_rms(frames, wind.end - 0.2, wind.end - 0.02) > -40
    assert _db_rms(frames, wind.end + 0.05, ch2 - 0.05) < -70
    assert _db_rms(frames, ch2, ch2 + 0.05) > -40
    # Seams (as test_audio_seams): no 10 ms dropout inside the wind or the rain.
    for e in (wind, rain):
        levels = [_db_rms(frames, t / 100, t / 100 + 0.01) for t in range(int(e.start * 100) + 2,
                                                                           int(e.end * 100) - 2)]
        median = sorted(levels)[len(levels) // 2]
        assert median - min(levels) < 20.0, (e.cue_key, median, min(levels))
    assert abs(float(_probe(tmp_path / "scratch" / "story.wav")["format"]["duration"]) - tl.length) < 0.001
    assert abs(float(probe["format"]["duration"]) - tl.length) < 0.05


# ---------- 5. the master ----------


def _block(path: Path, source: str, seconds: float) -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source, "-t", str(seconds), "-ac", "2",
                    "-ar", str(SR), "-c:a", "pcm_f32le", str(path)], check=True)
    return path


@pytest.mark.parametrize("case", ["two_voices_asmr", "burst_default"])
def test_the_master_meets_its_profile_without_squeezing_the_range(tmp_path, case):
    from app.services import audio_mix

    if case == "two_voices_asmr":
        style = "asmr"
        paths = [_block(tmp_path / "a.wav", "sine=frequency=330:sample_rate=48000,volume=-18dB", 10),
                 _block(tmp_path / "b.wav", "sine=frequency=330:sample_rate=48000,volume=-28dB", 10)]
    else:
        style = "cozy"
        # A voice at -24 LUFS, then quieter (-28: some range to keep), with a
        # noise burst peaking at -0.5 dBFS between (lavfi's sine is at
        # -18 dBFS: -2.94 dB more is -24 LUFS in stereo). Long enough that the
        # burst's short-term windows stay out of the range's top 5 %.
        paths = [_block(tmp_path / "a.wav", "sine=frequency=1000:sample_rate=48000,volume=-2.94dB", 60),
                 _block(tmp_path / "b.wav", "anoisesrc=color=white:amplitude=0.944:sample_rate=48000:seed=5", 0.3),
                 _block(tmp_path / "c.wav", "sine=frequency=1000:sample_rate=48000,volume=-6.94dB", 40)]
        for voice, secs, lufs in ((paths[0], 60, -24.0), (paths[2], 40, -28.0)):
            assert abs(audio_mix.measure(["-i", str(voice)], secs)["I"] - lufs) <= 1.0
    name, prof = audio_mix.profile_for(style)
    loud = audio_mix.master(paths, tmp_path / "master.wav", style)
    assert loud["profile"] == name and loud["target_I"] == prof["I"] and loud["target_TP"] == prof["TP"]
    assert abs(loud["out"]["I"] - prof["I"]) <= 1.0, loud
    assert loud["out"]["TP"] <= prof["TP"], loud
    assert abs(loud["out"]["LRA"] - loud["in"]["LRA"]) <= 1.0, loud
    assert loud["sample_rate"] == SR and loud["passes"] in (1, 2) and "gain_db" in loud
    if case == "burst_default":
        assert loud["in"]["TP"] > -1.0  # the burst peaked near full scale
        assert abs(loud["gain_db"]) < 19.0 and loud["in"]["LRA"] >= 3.0  # a real gain, a real range
    else:
        assert loud["in"]["LRA"] >= 8.0  # two voices 10 LU apart
    total = int(_audio(_probe(tmp_path / "master.wav"))["duration_ts"])
    chapters = [{"index": 0, "title": "One", "start": 0.0, "end": 5.0, "start_sample": 0, "end_sample": 5 * SR},
                {"index": 1, "title": "Two", "start": 5.0, "end": total / SR, "start_sample": 5 * SR,
                 "end_sample": total}]
    files = audio_mix.export(tmp_path / "master.wav", chapters, tmp_path, "Master", wav=True)
    for path in (tmp_path / "master.wav", tmp_path / files["m4a"]["path"], tmp_path / files["mp3"]["path"],
                 tmp_path / files["wav"]["path"]):
        assert int(_audio(_probe(path))["sample_rate"]) == SR, path


def test_every_style_has_a_master_profile():
    from app.services import audio_mix, story_script

    for style in story_script.WPM_BY_STYLE:
        name, prof = audio_mix.profile_for(style)
        assert name in ("asmr", "sleep", "default") and set(prof) == {"I", "TP", "lead_in", "tail"}
    assert audio_mix.profile_for("whisper")[0] == "asmr" and audio_mix.profile_for("meditation")[0] == "sleep"
    assert audio_mix.profile_for("asmr")[1] == {"I": -28.0, "TP": -3.0, "lead_in": 3.0, "tail": 10.0}
    assert audio_mix.profile_for("sleep")[1] == {"I": -26.0, "TP": -2.0, "lead_in": 3.0, "tail": 15.0}
    assert audio_mix.profile_for("drama")[1] == {"I": -20.0, "TP": -1.5, "lead_in": 0.5, "tail": 2.0}


# ---------- 6. end to end ----------


TITLED = """@cast NARRATOR [center]: calm adult narrator
@cast MARA [left]: adult woman in her thirties

# Night ends here\\
The rain had not stopped for three days, and the cabin smelled of pine and old smoke.
MARA: Did you hear that? Something moved out on the porch.
[sfx: old door creaks | 3s]

# a=b; #c
Morning came grey and quiet over the hills behind the cabin, slow and still.
MARA: It was only the wind after all, I think.

#
The kettle sang on the stove while the light came up over the water.
"""


def _top_boxes(path: Path) -> list[str]:
    data = path.read_bytes()
    out, i = [], 0
    while i + 8 <= len(data):
        size = int.from_bytes(data[i:i + 4], "big")
        out.append(data[i + 4:i + 8].decode("latin-1"))
        if size == 1:
            size = int.from_bytes(data[i + 8:i + 16], "big")
        if size < 8:
            break
        i += size
    return out


@pytest.mark.parametrize("style", ["cozy", "asmr"])
def test_end_to_end_one_row_with_m4a_and_mp3_chapters_and_routes(auth_client, calls, style):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import audio_mix

    s = _made(auth_client, TITLED, style, title="Night\nshift")
    sid = s["id"]
    paid = len(_spend_rows())
    out = _render(auth_client, sid, per_chapter=True)
    assert out["price"]["total"] == 0
    got = _renders(auth_client, sid)
    r = got["render"]
    assert r is not None and r["status"] == "completed", got["last"]
    assert len(_rows(sid)) == 1 and not got["progress"]["running"]
    assert _story(auth_client, sid)["status"] == "ready"
    *_, tl = _plan(sid)
    folder = audio_mix.renders_dir(sid) / str(r["id"])
    m4a, mp3 = folder / "story.m4a", folder / "story.mp3"
    titles = ["Night ends here", "a=b; #c", "Chapter 3"]
    for path, tol in ((m4a, 0.05), (mp3, 0.06)):
        p = _probe(path)
        assert [c["tags"]["title"] for c in p["chapters"]] == titles, path
        assert p["format"]["tags"].get("title") == "Night shift"
        assert abs(float(p["format"]["duration"]) - tl.length) <= tol, (path, p["format"]["duration"], tl.length)
        assert int(_audio(p)["sample_rate"]) == SR
    assert _top_boxes(m4a).index("moov") < _top_boxes(m4a).index("mdat")
    assert int(_audio(_probe(mp3))["bit_rate"]) == 192000 and b"Info" in mp3.read_bytes()[:4096]
    assert {f["format"]: f["bytes"] for f in r["files"]} == {"m4a": m4a.stat().st_size, "mp3": mp3.stat().st_size}
    assert all(f["duration"] and f["duration"] > 1 for f in r["files"])
    assert [c["title"] for c in r["chapters"]] == titles
    lo = r["loudness"]
    _, prof = audio_mix.profile_for(style)
    assert abs(lo["out"]["I"] - prof["I"]) <= 1.0 and lo["out"]["TP"] <= prof["TP"]
    # A file per chapter, per format, adding up to the whole.
    for fmt in ("m4a", "mp3"):
        parts = [f for f in r["chapter_files"] if f["format"] == fmt]
        assert len(parts) == 3
        assert abs(sum(f["duration"] for f in parts) - r["duration"]) <= 3 * 0.06
    # Routes: Range, a bad chapter or format, no session.
    url = next(f["url"] for f in r["files"] if f["format"] == "m4a")
    full = auth_client.get(url)
    assert full.status_code == 200 and full.headers["content-type"] == "audio/mp4"
    part = auth_client.get(url, headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and part.content == full.content[:100]
    assert auth_client.get(url.replace("format=m4a", "format=mp3")).headers["content-type"] == "audio/mpeg"
    assert auth_client.get(f"{url}&chapter=9").status_code == 404
    assert auth_client.get(url.replace("format=m4a", "format=wav")).status_code == 404
    assert auth_client.get(url.replace("format=m4a", "format=flac")).status_code == 404
    assert auth_client.get(f"{url}&chapter=2").status_code == 200
    dl = auth_client.get(f"{url}&download=1")
    assert dl.headers["content-disposition"].startswith("attachment") and "night-shift.m4a" in \
        dl.headers["content-disposition"]
    with TestClient(app) as anon:
        assert anon.get(url).status_code == 401
    assert len(_spend_rows()) == paid


def test_wav_on_request_with_its_chapters_txt(auth_client, calls):  # noqa: F811
    s = _made(auth_client)
    _render(auth_client, s["id"], wav=True)
    r = _renders(auth_client, s["id"])["render"]
    assert sorted(f["format"] for f in r["files"]) == ["m4a", "mp3", "wav"]
    wav = auth_client.get(next(f["url"] for f in r["files"] if f["format"] == "wav"))
    assert wav.status_code == 200 and wav.headers["content-type"] == "audio/wav"
    txt = auth_client.get(r["chapters_txt"]["url"])
    assert txt.status_code == 200 and txt.text.splitlines()[0] == "00:00:00.000 Chapter 1: The cabin"


# ---------- 7. a render is free ----------


def test_a_render_is_free_works_over_the_cap_and_calls_nothing(auth_client, calls, monkeypatch):  # noqa: F811
    from app.providers.mock_tts import MockTTSProvider
    from app.providers.sound import MockSoundProvider
    from app.services import (
        explicit_check,
        minor_check,
        provider_gate,
        provider_keys,
        spend,
        story_script,
    )

    s = _made(auth_client)
    sid = s["id"]

    def boom(*a, **kw):  # noqa: ANN002, ANN003
        raise AssertionError("a render must not call this")

    def off(*a, **kw):  # noqa: ANN002, ANN003
        raise provider_keys.ProviderUnavailable("elevenlabs", kind="tts")

    for target, name in ((MockTTSProvider, "synthesize"), (MockSoundProvider, "generate"),
                         (minor_check, "check_long"), (minor_check, "check_generation"),
                         (explicit_check, "check"), (explicit_check, "check_prompt"),
                         (story_script, "check_story")):
        monkeypatch.setattr(target, name, boom)
    monkeypatch.setattr(provider_gate, "require_model", off)
    monkeypatch.setattr(provider_gate, "require_sound", off)
    # The month's budget already spent, with a hard stop.
    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 1.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    spend.record_rate_card("mock", "tts", "mock-voice", 5.0, note="the month so far")
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 402
    entries = len(_spend_rows())
    before = _story(auth_client, sid)["actual_cost"]
    for _ in range(2):
        _render(auth_client, sid)
        got = _renders(auth_client, sid)
        assert got["render"] is not None and got["render"]["status"] == "completed", got["last"]
    assert len(_spend_rows()) == entries and _story(auth_client, sid)["actual_cost"] == before
    assert len(_rows(sid)) == 1


# ---------- 8. cancel and the sweeper ----------


def test_cancel_while_queued_leaves_no_row(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import sound_studio
    from app.workers.jobs import story_render_job

    s = _made(auth_client)
    db = _db()
    try:
        token, _ = sound_studio.claim(db, db.get(models.SoundStory, s["id"]), sound_studio.RENDER_KEY,
                                      status="rendering")
    finally:
        db.close()
    assert _cancel(s["id"])["action"] == "released"
    story_render_job(s["id"], claim_token=token)
    assert _rows(s["id"]) == [] and _story(auth_client, s["id"])["status"] == "ready"
    # A render isn't resumed: rendering again is free.
    assert auth_client.post(f"/api/sound/stories/{s['id']}/resume", json={"task": "render"}).status_code == 422


def test_cancel_during_a_slow_step_stops_within_seconds(auth_client, calls, runs):  # noqa: F811
    from app.services import audio_mix, sound_clips

    s = _made(auth_client)
    sid = s["id"]
    marks: dict = {}

    def hook(cmd, timeout, should_stop):  # noqa: ANN001
        if "ebur128=peak=true:framelog=quiet" in " ".join(cmd) and "measuring" not in marks:
            marks["measuring"] = time.monotonic()
            # A slow step: a real-time read of a long input.
            return runs["real"](["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                                 "-t", "60", "-f", "null", "-"], timeout=timeout, should_stop=should_stop)
        return None

    runs["hook"] = hook

    def canceller() -> None:
        deadline = time.monotonic() + 60
        while "measuring" not in marks and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.5)
        marks["cancel"] = time.monotonic()
        _cancel(sid)

    th = threading.Thread(target=canceller)
    th.start()
    _render(auth_client, sid)
    marks["returned"] = time.monotonic()
    th.join(10)
    assert marks["returned"] - marks["cancel"] < 3.0, marks
    story = _story_row(sid)
    assert story.status == "ready" and story.claim_token == "" and not sound_clips.in_flight(story)
    assert [r.status for r in _rows(sid)] == ["cancelled"]
    assert not list((audio_mix.story_root(sid) / "tmp").glob("render-*"))
    assert not audio_mix.renders_dir(sid).exists() or not any(audio_mix.renders_dir(sid).rglob("*"))
    runs["hook"] = None
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"


def test_a_dead_render_is_swept_back_to_where_it_was(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import audio_mix, sound_studio, sweepers

    s = _made(auth_client)
    sid = s["id"]
    db = _db()
    try:
        token, _ = sound_studio.claim(db, db.get(models.SoundStory, sid), sound_studio.RENDER_KEY,
                                      status="rendering")
        assert sound_studio.consume_claim(db, sid, token, status="rendering")
        row = models.SoundRender(story_id=sid, status="rendering")
        db.add(row)
        old = datetime.utcnow() - timedelta(minutes=20)
        db.query(models.SoundStory).filter(models.SoundStory.id == sid).update(
            {"updated_at": old, "heartbeat_at": old}, synchronize_session=False)
        db.commit()
        rid = row.id
    finally:
        db.close()
    scratch = audio_mix.scratch_dir(sid, rid)
    scratch.mkdir(parents=True)
    (scratch / "b00000.wav").write_bytes(b"partial")
    assert sweepers.run_once()["sound"] == {"failed": 1}
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and got["error"] == "" and not got["can_resume"]
    assert not got["clips"]["can_resume"]
    assert [(r.status, r.error) for r in _rows(sid)] == [("failed", audio_mix.SWEPT)]
    assert not scratch.exists()


# ---------- 9. an atomic failure ----------


def test_a_failed_step_leaves_nothing_published(auth_client, calls, runs):  # noqa: F811
    from app.services import audio_mix

    s = _made(auth_client)
    sid = s["id"]

    def hook(cmd, timeout, should_stop):  # noqa: ANN001
        if cmd[-1].endswith("story.mp3"):
            Path(cmd[-1]).write_bytes(b"half an mp3")
            return -1, "timed out after 120s"
        return None

    runs["hook"] = hook
    _render(auth_client, sid)
    rows = _rows(sid)
    assert [r.status for r in rows] == ["failed"] and "encoding MP3" in rows[0].error, rows[0].error
    assert not audio_mix.renders_dir(sid).exists() or not any(audio_mix.renders_dir(sid).rglob("*"))
    assert not list((audio_mix.story_root(sid) / "tmp").glob("render-*"))
    assert _story(auth_client, sid)["status"] == "ready"
    got = _renders(auth_client, sid)
    assert got["render"] is None and got["last"]["status"] == "failed"


# ---------- 10. clips and renders don't overlap ----------


def test_no_render_while_clips_are_made_and_nothing_else_while_rendering(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models
    from app.services import sound_clips, sound_studio
    from app.workers import queue

    s = _made(auth_client)
    sid = s["id"]
    db = _db()
    try:
        token, _ = sound_studio.claim(db, db.get(models.SoundStory, sid), sound_studio.CLIPS_KEY,
                                      status="generating")
    finally:
        db.close()
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "busy" in r.json()["detail"]
    # A cancelled clips run whose clip is still being made.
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
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "still being made" in r.json()["detail"]
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "gone")
    # A render holds the story: nothing else.
    db = _db()
    try:
        token, _ = sound_studio.claim(db, db.get(models.SoundStory, sid), sound_studio.RENDER_KEY,
                                      status="rendering")
        take = db.query(models.SoundClip).filter(models.SoundClip.story_id == sid).first().id
    finally:
        db.close()
    key = sound_clips.plan(_story_row(sid))[1][0].key
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/preview", json={"first_minutes": 1}).status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/regenerate", json={"cue_key": key}).status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/{take}/select").status_code == 409
    assert auth_client.delete(f"/api/sound/stories/{sid}").status_code == 409
    assert auth_client.post(f"/api/sound/stories/{sid}/render", json={}).status_code == 409
    # A cancelled render still stopping: Generate waits for it.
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
    assert r.status_code == 409 and "cancelled render is still stopping" in r.json()["detail"]
    monkeypatch.setattr(queue, "queue_entry_state", lambda job_id: "gone")
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 202


def test_too_little_disk_is_refused_before_claiming(auth_client, calls, monkeypatch):  # noqa: F811
    import shutil

    from app.services import audio_mix

    s = _made(auth_client)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=10 ** 9, used=10 ** 9, free=1000))
    est = auth_client.get(f"/api/sound/stories/{s['id']}/render/estimate?wav=true").json()
    assert not est["disk"]["ok"] and "disk space" in est["blocked"]
    r = auth_client.post(f"/api/sound/stories/{s['id']}/render", json={"wav": True})
    assert r.status_code == 409 and "disk space" in r.json()["detail"]
    assert _rows(s["id"]) == [] and _story(auth_client, s["id"])["status"] == "ready"
    assert audio_mix.disk_need(100, wav=True, per_chapter=True) > audio_mix.disk_need(100, wav=False,
                                                                                         per_chapter=False)


# ---------- 11. retention ----------


def test_one_render_is_kept_and_outdated_follows_the_takes(auth_client, calls, tmp_path):  # noqa: F811
    from app import models
    from app.services import audio_mix

    s = _made(auth_client)
    sid = s["id"]
    _render(auth_client, sid)
    first = _renders(auth_client, sid)["render"]
    first_mp3 = (audio_mix.renders_dir(sid) / str(first["id"]) / "story.mp3").read_bytes()
    db = _db()
    try:
        old = [r for r in (db.query(models.SoundClip).filter(models.SoundClip.story_id == sid,
                                                             models.SoundClip.selected.is_(True))
                           .order_by(models.SoundClip.id).all()) if r.kind == "voice"][0]
        other = tmp_path / "other.wav"
        _tone(other, float(old.duration_seconds), freq=660)
        new = models.SoundClip(story_id=sid, cue_key=old.cue_key, chapter=old.chapter, seq=old.seq, kind="voice",
                               take_no=2, selected=False, fingerprint=old.fingerprint,
                               text_or_prompt=old.text_or_prompt, path=str(other),
                               duration_seconds=old.duration_seconds, status="done", params_json={"qa": {}})
        db.add(new)
        db.commit()
        old_id, new_id = old.id, new.id
    finally:
        db.close()
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/{new_id}/select").status_code == 200
    assert _renders(auth_client, sid)["render"]["outdated"] is True
    _render(auth_client, sid)
    second = _renders(auth_client, sid)["render"]
    assert second["id"] != first["id"] and second["outdated"] is False
    assert [r.id for r in _rows(sid)] == [second["id"]]
    assert [p.name for p in audio_mix.renders_dir(sid).iterdir()] == [str(second["id"])]
    assert (audio_mix.renders_dir(sid) / str(second["id"]) / "story.mp3").read_bytes() != first_mp3
    assert auth_client.post(f"/api/sound/stories/{sid}/clips/{old_id}/select").status_code == 200
    assert _renders(auth_client, sid)["render"]["outdated"] is True
    (audio_mix.story_root(sid) / "tmp").mkdir(exist_ok=True)
    assert auth_client.delete(f"/api/sound/stories/{sid}").status_code == 204
    assert not audio_mix.story_root(sid).exists() and _rows(sid) == []


# ---------- 12. placement ----------


def test_left_and_center_voices_are_placed_in_render_and_preview(tmp_path, monkeypatch):
    from app.services import audio_mix, sound_clips, story_script

    text = ("@cast NARRATOR [center]: calm adult narrator\n@cast MARA [left]: adult woman\n"
            "MARA: This line comes from the left side.\nNARRATOR: This line comes from the middle.\n")
    doc = story_script.parse(text, style="cozy", max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    rows = _fixture_rows(tmp_path, clips, {c.key: 2.0 for c in clips})
    _, prof = audio_mix.profile_for("cozy")
    tl = audio_mix.timeline(doc, clips, rows, "cozy", lead_in=prof["lead_in"], tail=prof["tail"])
    assert [e.pan for e in tl.events] == ["left", "center"]
    audio_mix.render_files(tl, tmp_path / "scratch", "cozy", "Placement", wav=True)
    frames = _pcm(tmp_path / "scratch" / "story.wav", 2)
    left, centre = tl.events
    a, b = left.start + 0.2, left.end - 0.2
    assert _db_rms(frames, a, b, 0) - _db_rms(frames, a, b, 1) >= 4.0
    a, b = centre.start + 0.2, centre.end - 0.2
    assert abs(_db_rms(frames, a, b, 0) - _db_rms(frames, a, b, 1)) <= 0.5
    graphs = _graphs(monkeypatch)
    sound_clips.mix(doc, clips, rows, tmp_path / "preview.mp3", style="cozy")
    lines = graphs[-1].split(";\n")
    assert "pan=stereo|c0=0.894*c0|c1=0.447*c0" in lines[0] and "pan=" not in lines[1]
    assert "aformat=channel_layouts=stereo" in lines[1]


# ---------- 13. the clean-deployment guard ----------


def test_a_clean_deployment_renders_only_what_it_generated(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models

    s = _made(auth_client)
    sid = s["id"]
    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        progress = dict(story.progress_json or {})
        progress.pop("clean_checked", None)
        story.progress_json = progress
        db.commit()
    finally:
        db.close()
    _clean(monkeypatch)
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "Generate on this server first" in r.json()["detail"]
    assert _rows(sid) == []
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 202
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"


# ---------- review fixes ----------


def _spend_the_month(auth_client, monkeypatch):  # noqa: ANN001
    from app.services import spend

    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 1.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    spend.record_rate_card("mock", "tts", "mock-voice", 5.0, note="the month so far")


def test_clean_guard_deleting_a_line_needs_no_new_generate_even_over_the_cap(auth_client, calls,  # noqa: F811
                                                                            monkeypatch):
    from app import models
    from app.services import audio_mix

    _clean(monkeypatch)
    s = _made(auth_client)
    sid = s["id"]
    checked = _story_row(sid).progress_json["clean_checked"]
    assert isinstance(checked, list) and checked == sorted(checked)
    assert all(len(x) == audio_mix.CLEAN_PREFIX for x in checked)
    story = _story(auth_client, sid)
    text = story["script_text"].replace("[sfx: kettle whistles | 2s]\n", "")
    assert text != story["script_text"]
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={
        "script_text": text, "script_version": story["script_version"]}).status_code == 200
    _spend_the_month(auth_client, monkeypatch)
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code == 402
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"
    # A clip whose fingerprint wasn't checked here (a take made elsewhere): refused.
    db = _db()
    try:
        row = db.get(models.SoundStory, sid)
        progress = dict(row.progress_json or {})
        progress["clean_checked"] = progress["clean_checked"][1:]
        row.progress_json = progress
        db.commit()
    finally:
        db.close()
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "Generate on this server first" in r.json()["detail"]


def _set_story(sid, **vals):  # noqa: ANN001, ANN003
    from app import models

    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        for k, v in vals.items():
            setattr(story, k, v)
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize("start", ["failed", "cancelled"])
@pytest.mark.parametrize("path", ["rendered", "cancelled", "swept"])
def test_a_render_from_a_stopped_story_leaves_it_ready_with_no_resume(auth_client, calls, start, path):  # noqa: F811
    from app import models
    from app.services import sound_studio, sweepers

    s = _made(auth_client)
    sid = s["id"]
    _set_story(sid, status=start, error=sound_studio.STOPPED if start == "failed" else sound_studio.CANCELLED)
    if path == "rendered":
        _render(auth_client, sid)
        assert _renders(auth_client, sid)["render"]["status"] == "completed"
    else:
        db = _db()
        try:
            token, _ = sound_studio.claim(db, db.get(models.SoundStory, sid), sound_studio.RENDER_KEY,
                                          status="rendering")
            assert sound_studio.consume_claim(db, sid, token, status="rendering")
            db.commit()
        finally:
            db.close()
        if path == "cancelled":
            assert _cancel(sid)["action"] == "signalled"
        else:
            old = datetime.utcnow() - timedelta(minutes=20)
            _set_story(sid, updated_at=old, heartbeat_at=old)
            assert sweepers.run_once()["sound"] == {"failed": 1}
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and got["error"] == "", (got["status"], got["error"])
    assert not got["can_resume"] and not got["clips"]["can_resume"]


def test_publish_is_refused_when_the_row_was_cancelled_first(auth_client, calls, runs):  # noqa: F811
    from app import models
    from app.services import audio_mix

    s = _made(auth_client)
    sid = s["id"]

    def hook(cmd, timeout, should_stop):  # noqa: ANN001
        # Cancel's first half (the render rows) lands just before the publish.
        if cmd[0] == "ffprobe" and cmd[-1].endswith("story.mp3"):
            db = _db()
            try:
                db.query(models.SoundRender).filter(models.SoundRender.story_id == sid,
                                                    models.SoundRender.status == "rendering").update(
                    {"status": "cancelled"}, synchronize_session=False)
                db.commit()
            finally:
                db.close()
        return None

    runs["hook"] = hook
    _render(auth_client, sid)
    assert [r.status for r in _rows(sid)] == ["cancelled"]
    assert not audio_mix.renders_dir(sid).exists() or not any(audio_mix.renders_dir(sid).rglob("*"))
    story = _story_row(sid)
    assert story.status == "ready" and story.claim_token == ""


def test_the_in_flight_message_names_what_is_in_flight(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import sound_clips, sound_studio

    s = _made(auth_client)
    sid = s["id"]
    _render(auth_client, sid)
    db = _db()
    lock = sound_clips._Lock(db, db.get(models.SoundStory, sid), sound_studio.REGEN_KEY)
    try:
        assert _cancel(sid)["action"] == "signalled"
        r = auth_client.post(f"/api/sound/stories/{sid}/generate")
        assert r.status_code == 409 and "last clip of the cancelled run" in r.json()["detail"], r.text
        r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
        assert r.status_code == 409 and "last clip of the cancelled run" in r.json()["detail"], r.text
    finally:
        lock.release()
        db.close()
    _render(auth_client, sid)


def test_prune_keeps_newer_and_rendering_rows(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import audio_mix

    s = _made(auth_client)
    sid = s["id"]
    base = datetime.utcnow()
    db = _db()
    try:
        rows = [models.SoundRender(story_id=sid, status=st, created_at=base + timedelta(seconds=n))
                for n, st in enumerate(("completed", "completed", "rendering", "failed"))]
        db.add_all(rows)
        db.commit()
        older, newer, rendering, failed = (r.id for r in rows)
        audio_mix.prune(db, sid, keep=older)
        assert sorted(r.id for r in db.query(models.SoundRender).all()) == [older, newer, rendering, failed]
        audio_mix.prune(db, sid, keep=failed)
        assert sorted(r.id for r in db.query(models.SoundRender).all()) == [rendering, failed]
    finally:
        db.close()


def test_the_finished_render_is_found_behind_many_stopped_ones(auth_client, calls):  # noqa: F811
    from app import models

    s = _made(auth_client)
    sid = s["id"]
    _render(auth_client, sid)
    done = _renders(auth_client, sid)["render"]["id"]
    db = _db()
    try:
        later = datetime.utcnow() + timedelta(seconds=5)
        db.add_all([models.SoundRender(story_id=sid, status="failed", error="x", created_at=later)
                    for _ in range(25)])
        db.commit()
    finally:
        db.close()
    got = _renders(auth_client, sid)
    assert got["render"]["id"] == done and got["last"]["status"] == "failed"
    # A new render clears the stopped ones (they keep no files).
    _render(auth_client, sid)
    assert [r.status for r in _rows(sid)] == ["completed"]


def test_the_sub_mix_fallback_checks_the_disk(tmp_path, monkeypatch):
    import shutil

    from app.services import audio_mix

    pad = _tone(tmp_path / "long.wav", 1.0)
    events = [audio_mix.Event(start=0.01 * n, dur=1.0, kind="sfx", path=pad) for n in range(80)]
    block = audio_mix.Block(0.0, 1.8, events)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=10 ** 9, used=10 ** 9, free=1000))
    with pytest.raises(audio_mix.StepFailed, match="not enough disk space"):
        audio_mix.mix_block(block, tmp_path / "b.wav", "cozy")
    assert not list(tmp_path.glob("b-g*.wav"))


def test_downloads_are_attachments_with_an_ascii_name(auth_client, calls):  # noqa: F811
    from app.services import audio_mix

    assert audio_mix.ascii_slug("Nuit d'été à Zürich") == "nuit-d-ete-a-zurich"
    s = _made(auth_client, title="Nuit d'été")
    _render(auth_client, s["id"], per_chapter=True)
    r = _renders(auth_client, s["id"])["render"]
    mp3 = next(f["url"] for f in r["files"] if f["format"] == "mp3")
    got = auth_client.get(f"{mp3}&download=1")
    cd = got.headers["content-disposition"]
    assert got.status_code == 200 and cd.startswith("attachment") and 'filename="nuit-d-ete.mp3"' in cd, cd
    assert cd.isascii()
    part = next(f["url"] for f in r["chapter_files"] if f["format"] == "m4a" and f["chapter"] == 2)
    cd = auth_client.get(f"{part}&download=1").headers["content-disposition"]
    assert 'filename="nuit-d-ete-chapter-02.m4a"' in cd, cd
    assert auth_client.get(mp3).headers["content-disposition"].startswith("inline")


# ---------- review on the PR ----------


def test_the_block_list_works_with_a_relative_data_folder(tmp_path, monkeypatch):
    """The default data folder is relative (./data): the concat demuxer reads a
    relative entry from the list's own folder, so the list holds absolute
    paths (a relative one would have its prefix doubled and fail)."""
    from app.services import audio_mix

    monkeypatch.chdir(tmp_path)
    scratch = Path("data/sound/stories/1/tmp/render-1")
    scratch.mkdir(parents=True)
    paths = [Path(_tone(scratch / f"b{n:05d}.wav", 0.5)) for n in range(2)]
    lst = audio_mix.concat_list(paths, scratch / "master.list.txt")
    assert all(Path(line[len("file '"):-1]).is_absolute() for line in lst.read_text().splitlines())
    joined = tmp_path / "joined.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                    str(joined)], check=True)
    assert int(_audio(_probe(joined))["duration_ts"]) == SR


def test_the_mix_key_changes_with_the_length_and_the_chapter_titles():
    """A trailing pause or a renamed chapter changes the files without
    changing a take: the finished render must show as out of date."""
    from app.services import audio_mix

    events = [audio_mix.Event(start=0.5, dur=1.0, kind="voice", path="/takes/a.wav")]

    def tl(length: float, title: str) -> "audio_mix.Timeline":
        return audio_mix.Timeline(events=events, length=length,
                                  chapters=[audio_mix.ChapterSpan(index=0, title=title, start=0.0, end=length)])

    base = audio_mix.mix_key(tl(4.0, "One"), "cozy")
    assert audio_mix.mix_key(tl(4.0, "One"), "cozy") == base
    assert audio_mix.mix_key(tl(6.0, "One"), "cozy") != base
    assert audio_mix.mix_key(tl(4.0, "Two"), "cozy") != base
