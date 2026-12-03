"""Sound Studio PR4b: background beds and music (made and paid for by
Generate, mixed by the free render), the ducked bus, the ASMR stereo extras
(wider placement, the narrator's drift), and the #75 follow-ups (a clean
Regenerate counts as checked here, the disk checked again before mixing,
the title in the mix key, the M4A's own true peak)."""
from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_adult_features_off import _clean
from .test_sound_clips import SMALL, _generate, _spend_rows, calls  # noqa: F401
from .test_sound_render import (  # noqa: F401
    SR,
    _audio,
    _db_rms,
    _noise,
    _pcm,
    _probe,
    _render,
    _renders,
    _rows,
    _story_row,
    _tone,
    runs,
)
from .test_sound_scripts import _db, _new, _story

BEDS = """@cast NARRATOR [center]: calm adult narrator
@cast MARA [left]: adult woman in her thirties

# Chapter 1: The cabin
@bed ambience "rain on a cabin roof"
The rain had not stopped for three days, and the cabin smelled of pine and old smoke.
MARA: Did you hear that? Something moved out on the porch.
[sfx: old door creaks | 3s]
(pause 2)

# Chapter 2: Morning
@bed ambience "birds at dawn"
Morning came grey and quiet over the hills behind the cabin.
@bed ambience "rain on a cabin roof"
MARA: It was only the wind after all, I think.
@bed stop
The kettle sang on the stove.
"""
QUIET = """@cast NARRATOR [center]: calm adult narrator

# One
The night was calm and the house was still.
(pause 1)
The clock ticked softly in the hall.
"""
MUSIC = "slow ambient piano, warm and gentle"


# ---------- helpers ----------


@pytest.fixture
def music(monkeypatch):
    """Every call of the mock music provider (each recorded in the spend
    ledger as a real one is); `hook(n)` runs before the n-th."""
    from app.providers.mock_music import MockMusicProvider
    from app.services import spend

    out = {"calls": [], "hook": None}
    real = MockMusicProvider.generate

    def gen(self, *, prompt, duration_seconds, settings=None):  # noqa: ANN001
        out["calls"].append({"prompt": prompt, "seconds": duration_seconds})
        if out["hook"]:
            out["hook"](len(out["calls"]))
        spend.record_rate_card("mock", "music", "mock/music", 0.05, note="music")
        return real(self, prompt=prompt, duration_seconds=duration_seconds, settings=settings)

    monkeypatch.setattr(MockMusicProvider, "generate", gen)
    return out


@pytest.fixture
def guarded(monkeypatch):
    """(prompt, context) of every sound and music prompt the provider
    guards check."""
    from app.providers import registry

    seen: list[tuple[str, str]] = []
    real = registry._audio_guard

    def spy(prompt, context="", story_pass="", *, force=False):  # noqa: ANN001
        seen.append((prompt, str(context or "")))
        return real(prompt, context, story_pass, force=force)

    monkeypatch.setattr(registry, "_audio_guard", spy)
    return seen


def _made(c, text=BEDS, style="cozy", **settings):  # noqa: ANN001, ANN003
    s = _new(c, script_text=text, settings={"style": style, "sfx_density": "medium", **settings})
    _generate(c, s["id"])
    got = _story(c, s["id"])
    assert got["status"] == "ready", got["error"]
    return got


def _row(sid):  # noqa: ANN001
    from app import models

    db = _db()
    return db, db.get(models.SoundStory, sid)


def _clip_rows(sid, kind=None):  # noqa: ANN001
    from app import models

    db = _db()
    try:
        q = db.query(models.SoundClip).filter(models.SoundClip.story_id == sid)
        rows = [r for r in q.order_by(models.SoundClip.id).all() if kind is None or r.kind == kind]
        for r in rows:
            db.expunge(r)
        return rows
    finally:
        db.close()


def _spend(kind):  # noqa: ANN001
    return [r for r in _spend_rows() if r.kind == kind]


def _lufs(path) -> float:  # noqa: ANN001
    from app.services import audio_mix

    return float(audio_mix.measure(["-i", str(path)], 120)["I"])


def _short_term(path: Path) -> list[tuple[float, float]]:
    """(t, short-term loudness S) every 100 ms (ebur128's frame log)."""
    log = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=framelog=info", "-f",
                          "null", "-"], capture_output=True, text=True).stderr
    out = []
    for m in re.finditer(r"t:\s*([\d.]+)\s+TARGET:.*?S:\s*(-?[\d.]+|-inf|nan)", log):
        try:
            out.append((float(m.group(1)), float(m.group(2))))
        except ValueError:
            continue
    return out


def _fixture(tmp_path, text, style, settings=None, voice_secs=8.0):  # noqa: ANN001
    """(doc, clips, rows, render timeline) of a script with real audio:
    each voice a tone at a known loudness, each bed a noise, the music a
    tone."""
    from app.services import audio_mix, sound_clips, story_script

    doc = story_script.parse(text, style=style, max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": style, **(settings or {})})
    rows = {}
    for n, c in enumerate(clips):
        if c.kind == "voice":
            path = Path(_tone(tmp_path / f"{c.key}.wav", voice_secs, 200 + 15 * n, volume=0.1))
            dur = voice_secs
            params = {"target_lufs": _lufs(path)}
        elif c.kind == "sfx":
            dur = float(c.item.seconds or 2.0)
            path = Path(_noise(tmp_path / f"{c.key}.wav", dur))
            params = {}
        else:
            dur = c.length
            if c.music:
                path = Path(_tone(tmp_path / f"{c.key}.wav", dur, 330, volume=0.4, channels=2))
            else:
                path = tmp_path / f"{c.key}.wav"
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                f"anoisesrc=color=pink:amplitude=0.4:duration={dur}:sample_rate={SR}:seed=7",
                                "-ac", "2", str(path)], check=True)
            params = {"qa": {"lufs": _lufs(path)}}
        rows[c.key] = SimpleNamespace(id=n + 1, path=str(path), duration_seconds=dur, fingerprint=c.fingerprint,
                                      params_json=params)
    tl = audio_mix.render_timeline(doc, clips, rows, style)
    return doc, clips, rows, tl


def _voice_stem(tl, scratch, style):  # noqa: ANN001
    from app.services import audio_mix

    paths, blocks = audio_mix.mix_blocks(tl, scratch, style)
    lst = audio_mix.concat_list(paths, scratch / "voice.list.txt")
    out = scratch / "voice.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                    str(out)], check=True)
    assert int(_audio(_probe(out))["duration_ts"]) == tl.samples
    return out


# ---------- 1. the plan ----------


def test_the_plan_has_one_bed_clip_per_prompt_the_preset_and_the_music():
    from app.services import sound_clips, sound_estimate, story_script, vetted_audio
    from app.services.story_script import Item

    doc = story_script.parse(BEDS, style="cozy", max_minutes=90)
    clips = sound_clips.build(doc, {}, {"style": "cozy", "music_prompt": MUSIC})
    beds = [c for c in clips if c.kind == "bed"]
    assert [c.sent_prompt for c in beds] == ["rain on a cabin roof", "birds at dawn"]
    rain = beds[0]
    # Two @bed cues with the same prompt: one clip, both cues on it.
    assert len(rain.occurrences) == 2 and len(rain.lines) == 2
    assert rain.length == sound_clips.BED_UNIT_SECONDS == 30.0 and not rain.music
    assert rain.asset_key == sound_clips.sfx_key(rain.sent_prompt, 30.0, True, sound_clips.sound_model())
    rain_cue = Item(kind="bed", action="start", layer="ambience", prompt="rain on a cabin roof")
    assert rain.fingerprint == sound_clips.bed_fingerprint(rain_cue) != sound_estimate.cue_fingerprint(rain_cue)
    # How it is made is in it: another sound model is another take.
    assert sound_clips.bed_fingerprint(rain_cue, "other/model") != rain.fingerprint
    assert rain.cost == pytest.approx(0.10)
    score = [c for c in clips if c.kind == "music"]
    assert len(score) == 1 and score[0].key == sound_clips.MUSIC_KEY and score[0].sent_prompt == MUSIC
    assert score[0].fingerprint == sound_clips.music_clip_fingerprint(MUSIC) and score[0].parts == [60.0]
    # Beds and music aren't on the clock.
    from app.services import audio_mix

    rows = {c.key: SimpleNamespace(id=1, path="x", duration_seconds=1.0, fingerprint=c.fingerprint) for c in clips}
    assert {e.kind for e in audio_mix.timeline(doc, clips, rows, "cozy").events} == {"voice", "sfx"}
    # A soft style: the bed is sent (and keyed) with its soft wording.
    soft = [c for c in sound_clips.build(story_script.parse(BEDS, style="asmr", max_minutes=90), {},
                                         {"style": "asmr"}) if c.kind == "bed"]
    assert soft[0].sent_prompt.startswith("rain on a cabin roof, soft and muffled")
    assert soft[0].fingerprint != rain.fingerprint and soft[0].key != rain.key
    # Beds switched off: no bed clip (the music stays).
    off = sound_clips.build(doc, {}, {"style": "cozy", "beds": False, "music_prompt": MUSIC})
    assert [c.kind for c in off if c.kind in ("bed", "music")] == ["music"]
    # A music bed is made by the music provider, in parts.
    piano = story_script.parse(QUIET.replace("# One\n", "# One\n@bed music \"soft harp\"\n"), style="cozy")
    harp = [c for c in sound_clips.build(piano, {}, {"style": "cozy"}) if c.kind == "bed"][0]
    assert harp.music and harp.parts == [60.0] and harp.asset_key == ""
    # The preset: an ASMR or sleep story with no @bed cue, the exact vetted text.
    quiet = story_script.parse(QUIET, style="sleep", max_minutes=90)
    for style, name in (("sleep", "rain"), ("asmr", "fire")):
        got = [c for c in sound_clips.build(quiet, {}, {"style": style, "bed_preset": name}) if c.kind == "bed"]
        assert len(got) == 1 and got[0].preset and got[0].sent_prompt == sound_clips.preset_prompt(name)
        assert vetted_audio.is_vetted(got[0].sent_prompt)
        assert "muffled" not in got[0].sent_prompt  # never reworded
    assert not [c for c in sound_clips.build(quiet, {}, {"style": "cozy", "bed_preset": "rain"}) if c.kind == "bed"]
    assert not [c for c in sound_clips.build(quiet, {}, {"style": "sleep", "bed_preset": "rain", "beds": False})
                if c.kind == "bed"]
    with_cue = story_script.parse(BEDS, style="sleep", max_minutes=90)
    assert not [c for c in sound_clips.build(with_cue, {}, {"style": "sleep", "bed_preset": "rain"}) if c.preset]


# ---------- 2. safety ----------


def test_bed_and_music_prompts_are_covered_by_the_prepare_pass_and_only_as_sent(auth_client):
    from app.providers.registry import audio_guard
    from app.services import sound_clips, story_pass, story_script
    from app.services.safety import UnsafeScriptError

    s = _new(auth_client, script_text=BEDS, settings={"style": "asmr", "music_prompt": MUSIC})
    db, story = _row(s["id"])
    try:
        doc, clips, check = sound_clips.prepare(story)
        extra = [c for c in clips if c.kind in ("bed", "music")]
        assert {c.kind for c in extra} == {"bed", "music"}
        for c in extra:
            audio_guard(c.sent_prompt, context=check)
        # Every part of the music is covered (the app's part note is left out).
        audio_guard(sound_clips.music_part_text(MUSIC, 1, 3), context=check)
        # Not the bed as written: only as sent (with its soft wording).
        with pytest.raises(UnsafeScriptError, match=story_pass.STALE):
            audio_guard("rain on a cabin roof", context=check)
        # The pass of main's prepare() (the clips without their beds, no
        # music prompt) covers neither: their calls were refused (STALE).
        old = story_script.check_story(
            sound_clips.clip_doc(doc, [c for c in clips if c.kind in ("voice", "sfx")]), title=story.title,
            premise=story.premise, voices=sound_clips.voices_for(doc, story.cast_json, story.settings_json))
        for c in extra:
            with pytest.raises(UnsafeScriptError, match=story_pass.STALE):
                audio_guard(c.sent_prompt, context=old)
    finally:
        db.close()


def test_generate_makes_beds_and_music_with_the_story_context(auth_client, calls, music, guarded):  # noqa: F811
    from app.services import sound_clips, vetted_audio

    s = _made(auth_client, BEDS, "asmr", music_prompt=MUSIC)
    loops = [c for c in calls["sfx"] if c["loop"]]
    assert len(loops) == 2 and all(c["seconds"] == 30.0 for c in loops)
    assert all("soft and muffled" in c["prompt"] for c in loops)
    assert music["calls"] == [{"prompt": MUSIC, "seconds": 60.0}]
    sent = {c["prompt"] for c in loops} | {MUSIC}
    checked = [(p, ctx) for p, ctx in guarded if p in sent]
    assert {p for p, _ in checked} == sent
    # Every bed and music prompt with the story's context, cast included;
    # nothing went without one but an exact vetted preset (none here).
    assert all("@cast" in ctx or "MARA" in ctx for _, ctx in checked), checked
    assert all(vetted_audio.is_vetted(p) for p, ctx in guarded if not ctx.strip())
    blocks = auth_client.get(f"/api/sound/stories/{s['id']}/clips").json()["clips"]
    extra = [b for b in blocks if b["kind"] in ("bed", "music")]
    assert [b["state"] for b in extra] == ["done", "done", "done"]
    assert {b["kind"] for b in extra} == {"bed", "music"} and next(
        b for b in extra if b["kind"] == "music")["key"] == sound_clips.MUSIC_KEY
    beds = _clip_rows(s["id"], "bed")
    assert len(beds) == 2 and all(r.duration_seconds and r.duration_seconds > 25 for r in beds)


def test_a_preset_bed_is_sent_exactly_with_no_context(auth_client, calls, guarded):  # noqa: F811
    from app.services import sound_clips, vetted_audio

    _made(auth_client, QUIET, "sleep", bed_preset="rain")
    loops = [c for c in calls["sfx"] if c["loop"]]
    assert [c["prompt"] for c in loops] == [sound_clips.preset_prompt("rain")]
    assert (sound_clips.preset_prompt("rain"), "") in guarded
    assert all(vetted_audio.is_vetted(p) for p, ctx in guarded if not ctx.strip())


@pytest.mark.parametrize("who", ["a 12-year-old girl", "a woman in her thirties"])
def test_a_bed_prompt_unsafe_only_because_of_a_minor_in_the_cast_is_refused(auth_client, calls, who):  # noqa: F811
    from app import models
    from app.services import explicit_check

    db = _db()
    try:
        story = models.SoundStory(
            title="T", script_text=f"@cast LILY: {who}\nLILY: Hello there.\n"
                                   "@bed ambience \"soft sensual moaning from the next room\"\nThe night went on.\n",
            script_version=1, status="ready", settings_json={"style": "cozy"})
        db.add(story)
        db.commit()
        sid = story.id
    finally:
        db.close()
    r = _generate(auth_client, sid, ok=False)
    if "12-year-old" in who:
        assert r.status_code == 422 and "minor" in r.json()["detail"], r.text
        assert calls["tts"] == [] and calls["sfx"] == [] and _spend_rows() == []
    elif not explicit_check.active():
        # The same prompt with an adult cast is made.
        assert r.status_code == 202, r.text
        assert [c["prompt"] for c in calls["sfx"] if c["loop"]] == ["soft sensual moaning from the next room"]


def test_the_clip_pass_refuses_a_bed_prompt_as_sent_with_a_minor_in_the_cast(auth_client, calls, monkeypatch):  # noqa: F811
    # The save-time checks refuse this story first; stubbed here (in this
    # test only), the clip pass of prepare() must refuse it on its own,
    # judging the bed prompt exactly as it would be sent.
    from app import models
    from app.services import sound_clips, sound_studio, story_script
    from app.services.safety import UnsafeScriptError

    prompt = "soft sensual moaning from the next room"
    db = _db()
    try:
        story = models.SoundStory(
            title="T", script_text=f"@cast LILY: a 12-year-old girl\nLILY: Hello there.\n@bed ambience \"{prompt}\"\n"
                                   "The night went on.\n",
            script_version=1, status="ready", settings_json={"style": "asmr"})
        db.add(story)
        db.commit()
        monkeypatch.setattr(sound_studio, "check_script_text",
                            lambda text, style="", **kw: story_script.parse(text, style=style))
        judged: list[list[str]] = []
        real_check = story_script.check_story

        def spy(doc, **kw):  # noqa: ANN001, ANN003
            judged.append([i.prompt for i in doc.items if i.kind == "bed"])
            return real_check(doc, **kw)

        monkeypatch.setattr(story_script, "check_story", spy)
        with pytest.raises(UnsafeScriptError, match="minor"):
            sound_clips.prepare(story)
        sent = sound_clips.soft_prompt(prompt, "asmr")
        assert sent != prompt and judged == [[sent]]
        # Without the beds in the clip pass, nothing here would refuse it.
        real_doc = sound_clips.clip_doc
        monkeypatch.setattr(sound_clips, "clip_doc", lambda doc, clips, library=None: real_doc(
            doc, [c for c in clips if c.kind in ("voice", "sfx")], library))
        sound_clips.prepare(story)
        monkeypatch.setattr(sound_clips, "clip_doc", real_doc)
        sid = story.id
    finally:
        db.close()
    r = _generate(auth_client, sid, ok=False)
    assert r.status_code == 422 and "minor" in r.json()["detail"], r.text
    assert calls["tts"] == [] and calls["sfx"] == [] and _spend_rows() == []


def test_the_clip_pass_judges_every_cue_where_it_comes_in_the_story():
    from app.services import sound_clips, story_script

    doc = story_script.parse(BEDS, style="asmr", max_minutes=90)
    judged = sound_clips.clip_doc(doc, sound_clips.build(doc, {}, {"style": "asmr"}))
    lines = [i.line for i in judged.items]
    assert lines == sorted(lines), lines
    beds = [(i.line, i.prompt) for i in judged.items if i.kind == "bed"]
    # The rain again in chapter 2 is judged there, after chapter 2's first line.
    assert [ln for ln, _ in beds] == [5, 12, 14] and all("soft and muffled" in p for _, p in beds)
    first_of_ch2 = next(i.line for i in judged.items if i.kind == "speech" and i.text.startswith("Morning"))
    assert beds[2][0] > first_of_ch2


def test_a_bed_after_the_last_line_is_not_made_or_paid(auth_client, calls):  # noqa: F811
    from app.services import sound_clips, story_script

    text = QUIET + "@bed ambience \"late rain\"\n(pause 2)\n"
    doc = story_script.parse(text, style="cozy", max_minutes=90)
    assert not [c for c in sound_clips.build(doc, {}, {"style": "cozy"}) if c.kind == "bed"]
    s = _new(auth_client, script_text=text, settings={"style": "cozy"})
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()
    assert not any("Ambience" in line["item"] for line in est["generate"]["lines"] + est["full"]["lines"])
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready" and not [c for c in calls["sfx"] if c["loop"]]
    _render(auth_client, s["id"])
    assert _renders(auth_client, s["id"])["render"]["status"] == "completed"


@pytest.mark.parametrize("gap", ["", "(pause 5)\n"])
def test_a_bed_cued_after_the_last_line_before_a_closing_sound_is_made_and_heard(tmp_path, gap):
    # The bus fades out once the last line or sound has ended (the rule
    # last_heard keeps): a bed cued before a closing sound effect, right
    # after the last line or past a pause, starts before the fade-out, so it
    # is made and heard under that sound.
    from app.services import sound_clips

    text = QUIET + gap + "@bed ambience \"wind\"\n[sfx: door closes | 2s]\n"
    doc, clips, _, tl = _fixture(tmp_path, text, "cozy", voice_secs=4.0)
    bed = next(n for n, it in enumerate(doc.items) if it.kind == "bed")
    assert sound_clips.last_heard(doc) > bed and [c for c in clips if c.kind == "bed"]
    door = next(e for e in tl.events if e.kind == "sfx")
    span = next(sp for sp in tl.bus.spans if sp.kind == "bed")
    assert tl.bus.fade_from == pytest.approx(door.end)
    assert span.start <= door.start < tl.bus.fade_from and span.end >= tl.bus.fade_from
    last_line = max(e.end for e in tl.events if e.kind == "voice")
    assert tl.bus.fade_from > last_line


def test_a_bed_cued_after_the_closing_sound_is_not_made_or_paid(auth_client, calls):  # noqa: F811
    from app.services import sound_clips, story_script

    text = QUIET + "[sfx: door closes | 2s]\n(pause 2)\n@bed ambience \"wind\"\n"
    doc = story_script.parse(text, style="cozy", max_minutes=90)
    assert not [c for c in sound_clips.build(doc, {}, {"style": "cozy"}) if c.kind == "bed"]
    s = _new(auth_client, script_text=text, settings={"style": "cozy"})
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()
    assert not any("Ambience" in line["item"] for line in est["generate"]["lines"] + est["full"]["lines"])
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready"
    assert not [c for c in calls["sfx"] if c["loop"]] and [c for c in calls["sfx"] if not c["loop"]]


def test_a_music_part_is_counted_once_in_the_actual_cost(auth_client, calls, music):  # noqa: F811
    # A music bed and the story's music with the same prompt use the same
    # parts: paid once, and counted on one take only.
    text = QUIET.replace("# One\n", f"# One\n@bed music \"{MUSIC}\"\n")
    s = _made(auth_client, text, music_prompt=MUSIC)
    rows = [r for r in _clip_rows(s["id"]) if r.kind in ("bed", "music")]
    assert len(rows) == 2 and len(music["calls"]) == 1
    spent = sum(r.cost_usd for r in _spend("music"))
    assert sum(r.cost_usd for r in rows) == pytest.approx(spent)
    assert sorted(r.cost_usd for r in rows) == pytest.approx([0.0, 0.05])


def test_a_crossfade_into_a_short_bed_is_equal_power(tmp_path):
    text = ("@cast NARRATOR [center]: calm adult narrator\n# One\n@bed ambience \"rain\"\nThe first line.\n"
            "@bed ambience \"wind\"\n(pause 2)\n@bed ambience \"fire\"\nThe second line.\n")
    _, _, _, tl = _fixture(tmp_path, text, "cozy", voice_secs=6.0)
    spans = sorted(tl.bus.spans, key=lambda sp: sp.start)
    assert len(spans) == 3
    short = spans[1]
    # Each change: the outgoing fade and the incoming one the same length,
    # over the same seconds.
    for out, inc in zip(spans, spans[1:], strict=False):
        assert out.fade_out == pytest.approx(inc.fade_in) and out.fade_out > 0
        assert out.end - out.fade_out == pytest.approx(inc.start)
    # The 2 s bed: both crossfades at most half of it (1 s), not BED_XFADE.
    assert spans[2].start - short.start == pytest.approx(2.0)
    assert short.fade_in == pytest.approx(1.0) and short.fade_out == pytest.approx(1.0)


def test_many_bed_changes_mix_in_time_linear_in_the_story(tmp_path, runs):  # noqa: F811
    import time

    from app.services import audio_mix

    units = [_noise(tmp_path / f"u{k}.wav", 28.0, 0.2) for k in range(2)]
    count, step = 300, 10.0
    length = count * step + 5
    spans = [audio_mix.Span(cue_key=f"b{m % 2}", kind="bed", layer="ambience", path=units[m % 2], start=m * step,
                            end=min(length, m * step + 13.0), fade_in=3.0 if m else 0.0, fade_out=3.0)
             for m in range(count)]
    bus = audio_mix.Bus(spans=spans, voiced=[(m * step + 1, m * step + 5) for m in range(count)], lead_in=1.0,
                        fade_from=length - 4, fade_out=3.0)
    n = audio_mix.samples(length)
    got = audio_mix.prepare_bus(bus, tmp_path / "bus", n, base=0)
    assert len(audio_mix.lanes(spans)) == 2
    started = time.monotonic()
    audio_mix.plain_run([*audio_mix.FF, "-loglevel", "error", *got.args,
                         *audio_mix._graph(got.lines + ["[bus]anull[out]"], tmp_path / "g.txt"), "-map", "[out]",
                         "-f", "null", "-"], seconds=length, step="mixing the beds")
    took = time.monotonic() - started
    print(f"bus of {count} spans over {length:.0f} s: {took:.1f} s")
    assert took < 300.0, took
    assert max(cmd.count("-i") for cmd in runs["cmds"]) <= audio_mix.MAX_INPUTS


def test_an_edited_music_prompt_without_a_fresh_check_is_refused(auth_client, music):
    from app.services import sound_clips, story_pass
    from app.services.safety import UnsafeScriptError

    s = _new(auth_client, script_text=QUIET, settings={"style": "cozy", "music_prompt": MUSIC})
    db, story = _row(s["id"])
    try:
        _, _, check = sound_clips.prepare(story)
        # Edited straight in the table (no save check), then made with the
        # check of the old prompt: refused before anything is paid.
        story.settings_json = {**story.settings_json, "music_prompt": "heavy war drums"}
        db.commit()
        clip = next(c for c in sound_clips.plan(story)[1] if c.kind == "music")
        with pytest.raises(UnsafeScriptError, match=story_pass.STALE):
            sound_clips.make_clip(db, story, clip, check, alive=lambda: True)
        assert music["calls"] == [] and _spend_rows() == []
    finally:
        db.close()


# ---------- 3. cost ----------


def test_estimate_lines_spend_once_and_a_free_rerender(auth_client, calls, music):  # noqa: F811
    s = _new(auth_client, script_text=BEDS, settings={"style": "cozy", "music_prompt": MUSIC})
    sid = s["id"]
    est = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["generate"]
    lines = {line["item"]: line for line in est["lines"]}
    assert lines["Ambience beds (2 × 30 s loop)"]["cost"] == pytest.approx(0.2)
    assert lines["Music (1 piece, 1 part)"]["cost"] == pytest.approx(0.05)
    assert "Background beds and music are made here too" in est["note"]
    full = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["full"]
    assert any(line["item"].startswith("Ambience beds (2") for line in full["lines"])
    _generate(auth_client, sid)
    assert _story(auth_client, sid)["status"] == "ready"
    # One paid call per sound effect, bed and music part.
    assert len(_spend("sound")) == len(calls["sfx"]) == 3 and len(_spend("music")) == len(music["calls"]) == 1
    paid = len(_spend_rows())
    assert _story(auth_client, sid)["actual_cost"] == pytest.approx(sum(r.cost_usd for r in _clip_rows(sid)), abs=1e-4)
    est = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["generate"]
    assert est["total"] == 0 and est["missing"] == 0
    # Generate again and render twice: nothing paid.
    _generate(auth_client, sid)
    assert _story(auth_client, sid)["status"] == "ready"
    _render(auth_client, sid)
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"
    assert len(_spend_rows()) == paid and len(calls["sfx"]) == 3 and len(music["calls"]) == 1


def test_the_budget_counts_beds_and_music_before_the_claim(auth_client, calls, music, monkeypatch):  # noqa: F811
    from app.services import spend

    s = _new(auth_client, script_text=BEDS, settings={"style": "cozy", "music_prompt": MUSIC})
    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 0.1, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{s['id']}/generate")
    assert r.status_code == 402, r.text
    assert calls["tts"] == [] and calls["sfx"] == [] and music["calls"] == [] and _spend_rows() == []
    # Without the beds and music the rest fits.
    plain = _new(auth_client, script_text=BEDS, settings={"style": "cozy", "beds": False})
    assert auth_client.post(f"/api/sound/stories/{plain['id']}/generate").status_code == 202


def test_the_budget_stops_the_music_part_way_and_resume_pays_only_the_rest(auth_client, calls, music,  # noqa: F811
                                                                          monkeypatch):
    from app.services import ambient, sound_clips, spend

    monkeypatch.setattr(ambient, "music_cap_seconds", lambda model=None: 20.0)
    s = _new(auth_client, script_text=QUIET, settings={"style": "cozy", "music_prompt": MUSIC})
    sid = s["id"]
    est = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["generate"]
    assert any(line["item"] == "Music (1 piece, 4 parts)" and line["qty"] == 4 for line in est["lines"]), est
    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 100.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200

    def elsewhere(n):  # noqa: ANN001
        if n == 3:
            # Before the third part's call: the month filled up meanwhile.
            db = _db()
            try:
                left = 100.0 - spend.month_total(db)
            finally:
                db.close()
            spend.record_rate_card("mock", "tts", "elsewhere", left - 0.06, note="another job")

    music["hook"] = elsewhere
    _generate(auth_client, sid)
    got = _story(auth_client, sid)
    assert got["status"] == "failed" and got["error"] == sound_clips.BUDGET_REACHED, got
    # Three parts were asked for; the budget stopped the fourth before its call.
    assert len(music["calls"]) == 3 and not _clip_rows(sid, "music")
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 1000.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    est = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["generate"]
    assert any(line["item"] == "Music (1 piece, 1 part)" for line in est["lines"]), est
    r = auth_client.post(f"/api/sound/stories/{sid}/resume", json={"task": "clips"})
    assert r.status_code == 202, r.text
    assert _story(auth_client, sid)["status"] == "ready"
    assert len(music["calls"]) == 4 and len(_spend("music")) == 4
    assert [c["prompt"] for c in music["calls"]] == [sound_clips.music_part_text(MUSIC, i, 4) for i in range(4)]
    row = _clip_rows(sid, "music")[0]
    assert row.cost_usd == pytest.approx(4 * 0.05) and abs(row.duration_seconds - 60.0) < 1.0
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed" and len(_spend("music")) == 4


def _takes_cost(sid):  # noqa: ANN001
    return sum(r.cost_usd for r in _clip_rows(sid))


def test_music_parts_paid_before_the_budget_stop_count_in_the_actual_cost(auth_client, calls, music,  # noqa: F811
                                                                         monkeypatch):
    # The budget stops the music after 2 of its 4 parts: there is no music
    # take, but the 2 parts are paid (and cached), so the story's cost shows
    # them. They still do once the prompt is edited instead of resumed.
    from app.services import ambient, sound_clips, spend

    monkeypatch.setattr(ambient, "music_cap_seconds", lambda model=None: 20.0)
    s = _new(auth_client, script_text=QUIET, settings={"style": "cozy", "music_prompt": MUSIC})
    sid = s["id"]
    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 100.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200

    def elsewhere(n):  # noqa: ANN001
        if n == 2:
            db = _db()
            try:
                left = 100.0 - spend.month_total(db)
            finally:
                db.close()
            spend.record_rate_card("mock", "tts", "elsewhere", left - 0.06, note="another job")

    music["hook"] = elsewhere
    _generate(auth_client, sid)
    got = _story(auth_client, sid)
    assert got["status"] == "failed" and got["error"] == sound_clips.BUDGET_REACHED, got
    assert len(music["calls"]) == 2 and not _clip_rows(sid, "music")
    assert got["actual_cost"] == pytest.approx(_takes_cost(sid) + 2 * 0.05, abs=1e-4)
    assert got["actual_cost"] > _takes_cost(sid)
    # Edited instead of resumed: the new music is made (one 4-part piece),
    # and the 2 parts paid before still count.
    music["hook"] = None
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 1000.0, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    settings = {"style": "cozy", "music_prompt": "soft strings, slow and calm"}
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={"settings": settings}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{sid}/resume", json={"task": "clips"})
    assert r.status_code == 202, r.text
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and len(music["calls"]) == 6
    assert got["actual_cost"] == pytest.approx(_takes_cost(sid) + 2 * 0.05, abs=1e-4)
    assert _clip_rows(sid, "music")[0].cost_usd == pytest.approx(4 * 0.05)


def test_music_parts_paid_before_a_cancel_count_once_in_the_actual_cost(auth_client, calls, music,  # noqa: F811
                                                                       monkeypatch):
    # Cancel after the 2nd part's call: those 2 parts show in the cost of
    # the cancelled story; Resume makes the other 2, and the take then
    # counts all 4, once.
    from app import models
    from app.services import ambient, sound_studio

    monkeypatch.setattr(ambient, "music_cap_seconds", lambda model=None: 20.0)
    s = _new(auth_client, script_text=QUIET, settings={"style": "cozy", "music_prompt": MUSIC})
    sid = s["id"]

    def cancel(n):  # noqa: ANN001
        if n == 2:
            db = _db()
            try:
                sound_studio.cancel(db, db.get(models.SoundStory, sid))
            finally:
                db.close()

    music["hook"] = cancel
    _generate(auth_client, sid)
    got = _story(auth_client, sid)
    assert got["status"] == "cancelled" and got["clips"]["can_resume"], got
    assert len(music["calls"]) == 2 and not _clip_rows(sid, "music")
    assert got["actual_cost"] == pytest.approx(_takes_cost(sid) + 2 * 0.05, abs=1e-4)
    music["hook"] = None
    r = auth_client.post(f"/api/sound/stories/{sid}/resume", json={"task": "clips"})
    assert r.status_code == 202, r.text
    got = _story(auth_client, sid)
    assert got["status"] == "ready" and len(music["calls"]) == 4
    assert _clip_rows(sid, "music")[0].cost_usd == pytest.approx(4 * 0.05)
    assert got["actual_cost"] == pytest.approx(_takes_cost(sid), abs=1e-4)


def test_shared_music_parts_are_priced_once(auth_client, calls, music, monkeypatch):  # noqa: F811
    # A music bed and the story's music with the same prompt send the same
    # parts: priced (and paid) once, so a budget for one set is enough.
    from app.services import spend

    text = QUIET.replace("# One\n", f"# One\n@bed music \"{MUSIC}\"\n")
    s = _new(auth_client, script_text=text, settings={"style": "cozy", "music_prompt": MUSIC})
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()
    gen = [line for line in est["generate"]["lines"] if line["item"].startswith("Music")]
    assert [(line["qty"], line["cost"]) for line in gen] == [(1, 0.05)]
    # One set of parts in the total (the voices aside); the budget below
    # covers that, not two sets.
    voices = sum(line["cost"] for line in est["generate"]["lines"] if line["unit"] == "char")
    assert est["generate"]["total"] == pytest.approx(voices + 0.05) and voices + 0.10 > 0.06
    full = [line for line in est["full"]["lines"] if line["item"].startswith("Music")]
    assert [line["qty"] for line in full] == [1]
    monkeypatch.setattr(spend, "_all_mocked", lambda: False)
    assert auth_client.put("/api/spend/budget", json={"monthly_usd": 0.06, "hard_stop": True,
                                                      "alert_pcts": []}).status_code == 200
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready" and len(music["calls"]) == 1


@pytest.mark.parametrize("change", ["model", "seconds"])
def test_a_new_music_model_or_length_makes_the_music_again(auth_client, calls, music, monkeypatch,  # noqa: F811
                                                          change):
    from app.config import get_settings
    from app.services import sound_clips

    s = _made(auth_client, BEDS, music_prompt=MUSIC)
    sid = s["id"]
    assert auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()["can_render"]
    if change == "model":
        # Another music model (as from the mock to a real provider).
        monkeypatch.setattr(sound_clips, "music_model", lambda: "elevenlabs/another-music-model")
        # The ambience beds' sound model too.
        monkeypatch.setattr(sound_clips, "sound_model", lambda: "another-sound-model")
    else:
        monkeypatch.setattr(get_settings(), "sound_music_seconds", 40.0)
    est = auth_client.post("/api/sound/estimate", json={"story_id": sid}).json()["generate"]
    assert any(line["item"].startswith("Music") for line in est["lines"]), est
    if change == "model":
        assert any(line["item"].startswith("Ambience beds (2") for line in est["lines"]), est
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "the story's music: changed since it was made: Generate" in r.json()["detail"]
    calls_before = len(music["calls"])
    _generate(auth_client, sid)
    assert _story(auth_client, sid)["status"] == "ready" and len(music["calls"]) == calls_before + 1
    if change == "seconds":
        assert music["calls"][-1]["seconds"] == 40.0
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"


# ---------- 4. what blocks a render ----------


def test_a_missing_or_outdated_bed_or_music_take_blocks_the_render(auth_client, calls, music):  # noqa: F811
    s = _made(auth_client, BEDS, music_prompt=MUSIC)
    sid = s["id"]
    assert auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()["can_render"]
    # The music prompt changed: its take is outdated.
    settings = {"style": "cozy", "sfx_density": "medium", "music_prompt": "soft strings"}
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={"settings": settings}).status_code == 200
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "the story's music: changed since it was made: Generate" in r.json()["detail"]
    est = auth_client.get(f"/api/sound/stories/{sid}/render/estimate").json()
    assert [b["kind"] for b in est["blockers"]] == ["music"]
    _generate(auth_client, sid)
    # A bed whose take is gone: missing.
    bed = next(r for r in _clip_rows(sid, "bed") if r.selected)
    Path(bed.path).unlink()
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "(background bed): missing: Generate" in r.json()["detail"], r.text
    assert _rows(sid) == []
    # Beds switched on after a Generate without them: missing until made.
    off = _made(auth_client, BEDS, beds=False)
    _render(auth_client, off["id"])
    assert _renders(auth_client, off["id"])["render"]["status"] == "completed"
    settings = {"style": "cozy", "sfx_density": "medium", "beds": True}
    assert auth_client.patch(f"/api/sound/stories/{off['id']}", json={"settings": settings}).status_code == 200
    assert _renders(auth_client, off["id"])["render"]["outdated"] is True
    r = auth_client.post(f"/api/sound/stories/{off['id']}/render", json={})
    assert r.status_code == 409 and "background bed" in r.json()["detail"]


# ---------- 5. the mix ----------


@pytest.mark.parametrize("style", ["cozy", "asmr"])
def test_the_voice_stays_intelligible_over_the_ducked_bus(tmp_path, style):
    from app.services import audio_mix

    text = ("@cast NARRATOR [center]: calm adult narrator\n# One\n@bed ambience \"rain\"\n"
            "The first line.\n(pause 6)\nThe second line.\n(pause 6)\nThe third line.\n")
    doc, clips, rows, tl = _fixture(tmp_path, text, style, {"music_prompt": "piano"})
    assert tl.bus is not None and {sp.layer for sp in tl.bus.spans} == {"ambience", "score"}
    voice = _voice_stem(tl, tmp_path / "v", style)
    bus = audio_mix.write_bus_stem(tl.bus, tmp_path / "b", tl.samples, tmp_path / "bus.wav")
    under = audio_mix.bed_under_voice_lu(style)
    assert under == (22.0 if style == "asmr" else 14.0)
    lines = [e for e in tl.events if e.kind == "voice"]
    sv, sb = dict(_short_term(voice)), dict(_short_term(bus))
    checked = 0
    for e in lines:
        # Short-term windows (3 s) wholly inside a line.
        for t in sorted(sv):
            if e.start + 3.1 <= t <= e.end and t in sb:
                assert sv[t] - sb[t] >= under, (t, sv[t], sb[t])
                checked += 1
    assert checked >= 3 * 40
    # The bed is 8 dB lower under a line than between lines.
    frames = _pcm(bus)
    for a, b in zip(lines, lines[1:], strict=False):
        voiced = _db_rms(frames, a.start + 1.0, a.end - 1.0)
        gap = _db_rms(frames, a.end + 0.8, b.start - 0.6)
        assert abs((gap - voiced) - audio_mix.DUCK_DB) <= 1.0, (gap, voiced)
    # It fades in over the lead-in and is silent once faded out after the last line.
    assert _db_rms(frames, 0.0, 0.05) < _db_rms(frames, tl.bus.lead_in - 0.1, tl.bus.lead_in) - 6
    end = tl.bus.fade_from + tl.bus.fade_out
    assert abs(tl.length - (end + audio_mix.profile_for(style)[1]["tail"])) < 0.01
    assert _db_rms(frames, end + 0.05, tl.length) < -90


def test_a_bed_across_a_chapter_boundary_has_no_seam_and_the_chapters_dont_move(tmp_path):
    from app.services import audio_mix

    text = ("@cast NARRATOR [center]: calm adult narrator\n# One\n@bed ambience \"rain\"\nThe first line.\n"
            "# Two\nThe second line.\n# Three\nThe third line.\n")
    _, _, _, tl = _fixture(tmp_path, text, "cozy", voice_secs=4.0)
    (tmp_path / "p").mkdir()
    _, _, _, plain = _fixture(tmp_path / "p", text, "cozy", {"beds": False}, voice_secs=4.0)
    assert tl.bus is not None and plain.bus is None and len(tl.bus.spans) == 1
    # The same chapters as the story without beds; the last one ends once
    # the bus has faded out, then the tail.
    assert [(c.index, c.title, c.start) for c in tl.chapters] == [(c.index, c.title, c.start) for c in plain.chapters]
    assert [c.end for c in tl.chapters[:-1]] == [c.end for c in plain.chapters[:-1]]
    assert tl.chapters[-1].end >= plain.chapters[-1].end
    made = audio_mix.render_files(tl, tmp_path / "scratch", "cozy", "Seams", wav=True)
    assert made["samples"] == tl.samples
    m4a = _probe(tmp_path / "scratch" / "story.m4a")["chapters"]
    assert [round(float(c["start_time"]), 3) for c in m4a] == [round(c.start, 3) for c in plain.chapters]
    frames = _pcm(tmp_path / "scratch" / "story.wav")
    # Every chapter boundary is a block cut of the voices; the bed runs
    # straight through it: no dropout in the gap before each chapter (the
    # bed alone there), up to the next line.
    voices = [e for e in tl.events if e.kind == "voice"]
    for ch in tl.chapters[1:]:
        before = max(e.end for e in voices if e.end <= ch.start)
        levels = [_db_rms(frames, t / 50, t / 50 + 0.02) for t in range(int((before + 0.1) * 50),
                                                                         int(ch.start * 50))]
        median = sorted(levels)[len(levels) // 2]
        assert len(levels) > 50 and median > -70 and median - min(levels) < 20.0, (ch.start, median, min(levels))
    bus = _pcm(audio_mix.write_bus_stem(tl.bus, tmp_path / "bus", tl.samples, tmp_path / "bus.wav"))
    for ch in tl.chapters[1:]:
        levels = [_db_rms(bus, t / 50, t / 50 + 0.02) for t in range(int((ch.start - 1) * 50), int((ch.start + 1) * 50))]
        median = sorted(levels)[len(levels) // 2]
        assert median - min(levels) < 20.0, (ch.start, median, min(levels))
    assert made["loudness"]["out_m4a_tp"] is not None


def test_the_asmr_narrator_drifts_between_the_ears_without_changing_the_loudness(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import audio_mix

    # Paragraphs: one clip each (an ASMR paragraph ends a clip).
    lines = "\n\n".join(f"Line number {n} of the night." for n in range(10))
    text = f"@cast NARRATOR [center]: calm adult narrator\n# One\n{lines}\n"
    _, _, _, tl = _fixture(tmp_path, text, "asmr", voice_secs=10.0)
    assert tl.bus is None and audio_mix.drift() == (40.0, 0.3)
    stem = _voice_stem(tl, tmp_path / "d", "asmr")
    frames = _pcm(stem)
    period = audio_mix.drift()[0]
    pts = []
    for e in (e for e in tl.events if e.kind == "voice"):
        t = e.start
        while t + 5.0 <= e.end:
            left, right = _db_rms(frames, t, t + 5.0, 0), _db_rms(frames, t, t + 5.0, 1)
            pts.append((t + 2.5, left - right))
            t += 5.0
    assert len(pts) >= 15

    def fit(p: float) -> tuple[float, float]:
        a = sum(b * math.sin(2 * math.pi * t / p) for t, b in pts)
        c = sum(b * math.cos(2 * math.pi * t / p) for t, b in pts)
        return math.hypot(a, c) * 2 / len(pts), a

    amps = {p: fit(p)[0] for p in (20, 25, 30, 35, 40, 45, 50, 60, 80)}
    assert max(amps, key=amps.get) == period, amps
    assert amps[period] > 1.0, amps
    # In phase with the story's clock (not restarted at each clip).
    model = [math.sin(2 * math.pi * t / period) for t, _ in pts]
    obs = [b for _, b in pts]
    mo, mb = sum(model) / len(model), sum(obs) / len(obs)
    corr = sum((x - mo) * (y - mb) for x, y in zip(model, obs, strict=True)) / math.sqrt(
        sum((x - mo) ** 2 for x in model) * sum((y - mb) ** 2 for y in obs))
    assert abs(corr) > 0.9, corr
    drifting = _lufs(stem)
    monkeypatch.setattr(get_settings(), "sound_drift", {"period": 40.0, "depth": 0.0})
    still = _voice_stem(tl, tmp_path / "s", "asmr")
    assert abs(drifting - _lufs(still)) < 0.5
    still_frames = _pcm(still)
    assert abs(_db_rms(still_frames, 5, 15, 0) - _db_rms(still_frames, 5, 15, 1)) < 0.2


def test_asmr_voices_sit_wider_with_the_same_power():
    from app.services import audio_mix

    wide, plain = audio_mix.pan_gains("asmr"), audio_mix.pan_gains("cozy")
    assert wide["left"] == (0.97, 0.24) and wide["right"] == (0.24, 0.97)
    assert plain["left"] == (0.894, 0.447)
    for g in (*wide.values(), *plain.values()):
        assert abs(g[0] ** 2 + g[1] ** 2 - 1.0) < 0.01
    e = audio_mix.Event(start=0.0, dur=1.0, kind="voice", path="x", pan="left", speaker="MARA")
    assert "c0=0.97*c0|c1=0.24*c0" in audio_mix.channel_chain(e, "asmr")
    assert audio_mix.drift_chain(e, "asmr") == ""  # only the narrator drifts
    n = audio_mix.Event(start=50.0, dur=1.0, kind="voice", path="x", speaker="NARRATOR")
    assert "offset_l=0.250000:offset_r=0.750000" in audio_mix.drift_chain(n, "asmr")
    assert audio_mix.drift_chain(n, "cozy") == ""


@pytest.mark.parametrize("style", ["cozy", "asmr"])
def test_the_master_meets_its_targets_with_beds_and_music(auth_client, calls, music, style):  # noqa: F811
    from app.services import audio_mix

    s = _made(auth_client, BEDS, style, music_prompt=MUSIC)
    paid = len(_spend_rows())
    _render(auth_client, s["id"])
    r = _renders(auth_client, s["id"])["render"]
    assert r["status"] == "completed", _renders(auth_client, s["id"])["last"]
    _, prof = audio_mix.profile_for(style)
    lo = r["loudness"]
    assert abs(lo["out"]["I"] - prof["I"]) <= 1.0 and lo["out"]["TP"] <= prof["TP"], lo
    assert "out_m4a_tp" in lo
    assert len(_spend_rows()) == paid


# ---------- #75 follow-ups ----------


def test_a_clean_regenerate_counts_its_clip_as_checked_here(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models
    from app.services import audio_mix

    _clean(monkeypatch)
    s = _made(auth_client, SMALL)
    sid = s["id"]
    key = next(b for b in auth_client.get(f"/api/sound/stories/{sid}/clips").json()["clips"]
               if b["kind"] == "voice")["key"]
    db = _db()
    try:
        row = db.get(models.SoundStory, sid)
        fp = next(r.fingerprint for r in db.query(models.SoundClip).filter(models.SoundClip.cue_key == key))
        progress = dict(row.progress_json or {})
        # As a story generated before #75: this clip not checked here.
        progress["clean_checked"] = [x for x in progress["clean_checked"] if x != fp[:audio_mix.CLEAN_PREFIX]]
        row.progress_json = progress
        db.commit()
    finally:
        db.close()
    r = auth_client.post(f"/api/sound/stories/{sid}/render", json={})
    assert r.status_code == 409 and "Generate on this server first" in r.json()["detail"]
    r = auth_client.post(f"/api/sound/stories/{sid}/clips/regenerate", json={"cue_key": key})
    assert r.status_code == 200, r.text
    assert fp[:audio_mix.CLEAN_PREFIX] in _story_row(sid).progress_json["clean_checked"]
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["status"] == "completed"


def test_clean_checked_keeps_only_the_current_plan_past_its_cap():
    from app.services import audio_mix

    story = SimpleNamespace(progress_json={"clean_checked": [f"{n:016x}" for n in range(audio_mix.CLEAN_MAX)]})
    plan = [SimpleNamespace(fingerprint=f"{n:016x}" + "0" * 48) for n in (3, 5)]
    new = [SimpleNamespace(fingerprint="f" * 64)]
    assert audio_mix.clean_checked(story, new, plan=plan) == sorted(["f" * 16, f"{3:016x}", f"{5:016x}"])
    small = SimpleNamespace(progress_json={"clean_checked": ["a" * 16]})
    assert audio_mix.clean_checked(small, new) == ["a" * 16, "f" * 16]


def test_the_job_checks_the_disk_again_before_mixing(auth_client, calls, monkeypatch):  # noqa: F811
    from app.services import audio_mix

    s = _made(auth_client, SMALL)
    sid = s["id"]
    real = audio_mix.disk_free
    asked = {"n": 0}

    def free(story_id):  # noqa: ANN001
        asked["n"] += 1
        return real(story_id) if asked["n"] == 1 else 1000

    monkeypatch.setattr(audio_mix, "disk_free", free)
    _render(auth_client, sid)
    assert asked["n"] == 2
    got = _renders(auth_client, sid)
    assert got["render"] is None and got["last"]["status"] == "failed"
    assert got["last"]["error"].startswith("Not enough disk space to render")
    assert not any(audio_mix.renders_dir(sid).glob("*/*")) and not any(
        (audio_mix.story_root(sid) / "tmp").glob("render-*"))
    assert _story(auth_client, sid)["status"] == "ready"


def test_renaming_the_story_makes_its_render_out_of_date(auth_client, calls):  # noqa: F811
    from app.services import audio_mix

    s = _made(auth_client, SMALL)
    sid = s["id"]
    _render(auth_client, sid)
    assert _renders(auth_client, sid)["render"]["outdated"] is False
    assert auth_client.patch(f"/api/sound/stories/{sid}", json={"title": "A new name"}).status_code == 200
    assert _renders(auth_client, sid)["render"]["outdated"] is True
    _render(auth_client, sid)
    r = _renders(auth_client, sid)["render"]
    assert r["outdated"] is False
    path = audio_mix.renders_dir(sid) / str(r["id"]) / "story.m4a"
    assert _probe(path)["format"]["tags"]["title"] == "A new name"
    tl = audio_mix.Timeline([], [], 1.0)
    assert audio_mix.mix_key(tl, "cozy", "One") != audio_mix.mix_key(tl, "cozy", "Two")
    assert audio_mix.mix_key(tl, "cozy", "One\n") == audio_mix.mix_key(tl, "cozy", "One")
