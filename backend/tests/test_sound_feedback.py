"""Sound Studio owner feedback (an ASMR story voiced on a server): a line
with nothing to say is a silence, a provider's 4xx on one clip flags that
clip and the run goes on, two new Enhance actions (Reduce SFX, Slower
pace), soft ASMR sound effects (prompt wording, a lower level with a peak
limit in the mix), a line cut at its pause tags, the voice speed per style
and per character, the ASMR de-esser and voice settings, longer ASMR
silences and nothing sudden in the ASMR writer. Mock providers only."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from .test_sound_clips import _clips, _generate, calls  # noqa: F401 — the fixture
from .test_sound_scripts import _db, _new, _story, _written

ASMR = """@cast NARRATOR [center]: calm adult narrator, close to the mic

# Chapter 1: The bay
The fog sat low over the water and the boats rocked slowly at the pier.
NARRATOR: [short pause]
NARRATOR: [whispers][softly] They moved with the seasons. [short pause] Fishing in the bay. [short pause] Gathering acorns.
[sfx: a distant church bell tolling | 3s]
The bell faded and the harbour was quiet again for a long while.
"""

PIECES = ["[whispers] [softly] They moved with the seasons.", "[whispers] [softly] Fishing in the bay.",
          "[whispers] [softly] Gathering acorns."]


def _doc(text: str = ASMR, style: str = "asmr"):
    from app.services import story_script

    return story_script.parse(text, style=style, max_minutes=90)


def _build(text: str = ASMR, style: str = "asmr", cast=None):  # noqa: ANN001
    from app.services import sound_clips

    return sound_clips.build(_doc(text, style), cast or {}, {"style": style})


def _wav(path: Path, seconds: float) -> str:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=220:sample_rate=48000:duration={seconds}", str(path)], check=True)
    return str(path)


@pytest.fixture
def graphs(monkeypatch):
    """Every ffmpeg filter graph and -af chain the clips code runs."""
    from app.services import sound_clips

    out = {"graphs": [], "af": []}
    real = sound_clips._ffmpeg

    def spy(args, timeout=600.0):  # noqa: ANN001
        # The graph file, under whichever option the installed ffmpeg reads
        # it with (sound_clips._graph_from_file).
        for opt in ("-filter_complex_script", "-/filter_complex"):
            if opt in args:
                out["graphs"].append(Path(args[args.index(opt) + 1]).read_text())
        if "-af" in args:
            out["af"].append(args[args.index("-af") + 1])
        return real(args, timeout=timeout)

    monkeypatch.setattr(sound_clips, "_ffmpeg", spy)
    return out


# ---------- 1. a line with nothing to say ----------


def test_a_pause_only_line_is_a_silence_with_no_voice_call(auth_client, calls):  # noqa: F811
    from app.services import sound_estimate, story_script

    doc = _doc()
    only = [i for i in doc.speech() if not i.text]
    assert len(only) == 1 and story_script.silence_seconds(only[0]) == story_script.TAG_SECONDS["short pause"]
    # A sound of the voice alone is still voiced; a line with words is not a silence.
    assert story_script.silence_seconds(_doc("MARA [laughs]:\n").speech()[0]) is None
    assert all(story_script.silence_seconds(i) is None for i in doc.speech() if i.text)
    clips = _build()
    assert not any(c.kind == "voice" and not story_script.strip_tags(c.item.text) for c in clips)
    # Not in the draft estimate either.
    est = sound_estimate.estimate(doc, {"style": "asmr"}, write=False)
    voice_chars = sum(line["qty"] for line in est["lines"] if line["item"].startswith("Voice"))
    assert voice_chars == sum(c.chars for c in clips if c.kind == "voice")

    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _generate(auth_client, s["id"])
    story = _story(auth_client, s["id"])
    assert story["status"] == "ready", story["error"]
    sent = [c["text"] for c in calls["tts"]]
    assert sent and all(story_script.strip_tags(t).strip() for t in sent), sent
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()["generate"]
    assert est["missing"] == 0 and est["total"] == 0


def test_a_pause_only_line_is_its_silence_in_the_mix(tmp_path, graphs):
    from app.services import sound_clips

    text = "@cast NARRATOR: calm adult narrator\nThe first line.\nNARRATOR: [long pause]\nThe second line.\n"
    doc = _doc(text, "cozy")
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    assert [c.kind for c in clips] == ["voice", "voice"]
    rows = {c.key: SimpleNamespace(path=_wav(tmp_path / f"{c.key}.wav", 1.0), duration_seconds=1.0) for c in clips}
    sound_clips.mix(doc, clips, rows, tmp_path / "out.mp3", style="cozy")
    graph = graphs["graphs"][-1]
    # Second line: 1.0 s + breath (0.3) + the long pause (1.5).
    assert "adelay=0|0" in graph and "adelay=2800|2800" in graph, graph


# ---------- 2. one clip refused by the provider ----------


def _refuse(monkeypatch, status: int | None, needle: str = "Fishing in the bay"):
    from app.providers.mock_tts import MockTTSProvider

    real = MockTTSProvider.synthesize

    def tts(self, *, text, voice_id, settings=None):  # noqa: ANN001
        if needle in text:
            req = httpx.Request("POST", "https://x.test/v1/text-to-speech/v")
            if status is None:
                raise httpx.ConnectError("connection reset", request=req)
            resp = httpx.Response(status, json={"detail": {"status": "invalid", "message": "Text is not valid."}},
                                  request=req)
            raise httpx.HTTPStatusError(f"{status}", request=req, response=resp)
        return real(self, text=text, voice_id=voice_id, settings=settings)

    monkeypatch.setattr(MockTTSProvider, "synthesize", tts)


def test_a_400_on_one_clip_flags_it_and_the_run_finishes_ready(auth_client, calls, monkeypatch):  # noqa: F811
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _refuse(monkeypatch, 400)
    _generate(auth_client, s["id"])
    story = _story(auth_client, s["id"])
    assert story["status"] == "ready", story["error"]
    blocks = _clips(auth_client, s["id"])["clips"]
    bad = [b for b in blocks if b["state"] == "flagged"]
    assert len(bad) == 1 and "Fishing in the bay" in bad[0]["text"]
    take = bad[0]["takes"][-1]
    assert take["error"] == "ElevenLabs rejected this line (HTTP 400): Text is not valid."
    assert take["cost_usd"] == 0
    # Every other clip was made, the ones after the refused one included.
    assert all(b["state"] == "done" for b in blocks if b is not bad[0])
    assert any("Gathering acorns" in c["text"] for c in calls["tts"]) and calls["sfx"]


def test_a_400_on_a_sound_flags_it_and_the_run_finishes_ready(auth_client, calls, monkeypatch):  # noqa: F811
    from app.providers.base import ProviderHTTPError
    from app.providers.sound import MockSoundProvider

    def sfx(self, **kw):  # noqa: ANN001, ANN003
        raise ProviderHTTPError("sound generation 422: bad", status_code=422,
                                body='{"detail": {"message": "Prompt too vague."}}', provider="ElevenLabs")

    monkeypatch.setattr(MockSoundProvider, "generate", sfx)
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready"
    bad = [b for b in _clips(auth_client, s["id"])["clips"] if b["state"] == "flagged"]
    assert [b["kind"] for b in bad] == ["sfx"]
    assert bad[0]["takes"][-1]["error"] == "ElevenLabs rejected this sound (HTTP 422): Prompt too vague."


@pytest.mark.parametrize("status", [401, 402, 429, 500, 503, None])
def test_auth_credit_rate_server_and_network_errors_still_stop_with_resume(auth_client, calls, monkeypatch,  # noqa: F811
                                                                         status):
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _refuse(monkeypatch, status)
    _generate(auth_client, s["id"])
    story = _story(auth_client, s["id"])
    assert story["status"] == "failed" and "Resume" in story["error"], story
    assert story["clips"]["can_resume"]
    # The clips made before it are kept; none is flagged.
    blocks = _clips(auth_client, s["id"])["clips"]
    assert not any(b["state"] == "flagged" for b in blocks)
    assert any(b["state"] == "done" for b in blocks)


def test_rejection_reads_the_providers_message():
    from app.providers.base import ProviderHTTPError
    from app.services import sound_clips

    voice = SimpleNamespace(kind="voice", provider="openrouter")
    e = ProviderHTTPError("tts 400", status_code=400, body='{"error": {"message": "Input is empty"}}',
                          provider="OpenRouter")
    assert sound_clips.rejection(e, voice) == "OpenRouter rejected this line (HTTP 400): Input is empty"
    for code in (401, 402, 429, 500):
        assert sound_clips.rejection(ProviderHTTPError("x", status_code=code), voice) is None
    assert sound_clips.rejection(RuntimeError("tts 400"), voice) is None
    assert sound_clips.rejection(ProviderHTTPError("x", status_code=400, body=""), voice).endswith("(HTTP 400).")


# ---------- 3 and 7. Reduce SFX and Slower pace ----------


@pytest.mark.parametrize("action, words", [("reduce_sfx", "Reduce the sound effects"), ("slower", "Slow the pace")])
def test_reduce_sfx_and_slower_pace_are_enhance_actions(auth_client, monkeypatch, action, words):
    from app.providers.mock_chat import MockChatProvider
    from app.providers.openrouter_chat import AUDIO_SCRIPT_ACTIONS, audio_script_system
    from app.services import sound_studio

    assert action in AUDIO_SCRIPT_ACTIONS and action in sound_studio.ENHANCE_ACTIONS
    seen = []
    real = MockChatProvider.enhance_prompt

    def enhance(self, text, kind, model="", direction=""):  # noqa: ANN001
        seen.append(direction)
        return real(self, text, kind, model, direction)

    monkeypatch.setattr(MockChatProvider, "enhance_prompt", enhance)
    got = _written(auth_client, settings={"style": "asmr", "sfx_density": "high"})
    text = got["script_text"]
    a = text.index("# Chapter 1")
    b = text.index("\n", a + 800)
    r = auth_client.post(f"/api/sound/stories/{got['id']}/enhance",
                         json={"action": action, "scope": "selection", "start": a, "end": b, "text": text[a:b],
                               "script_version": got["script_version"]})
    assert r.status_code == 200, r.text
    assert seen and seen[-1].startswith(f"{action}: {words}")
    assert words in audio_script_system(seen[-1])
    bad = auth_client.post(f"/api/sound/stories/{got['id']}/enhance",
                           json={"action": "louder", "scope": "selection", "start": a, "end": b,
                                 "script_version": got["script_version"]})
    assert bad.status_code == 422


# ---------- 4. soft ASMR sound effects ----------


def test_asmr_sound_prompts_get_soft_wording_and_their_own_cache_key():
    from app.services import sound_clips

    by = {style: next(c for c in _build(style=style) if c.kind == "sfx") for style in ("asmr", "sleep", "cozy")}
    assert by["cozy"].text == "a distant church bell tolling"
    assert "muffled" in by["asmr"].text and by["asmr"].text.startswith("a distant church bell tolling, ")
    assert "soft" in by["sleep"].text and "muffled" not in by["sleep"].text
    assert len({c.fingerprint for c in by.values()}) == 3 and len({c.asset_key for c in by.values()}) == 3
    assert by["asmr"].asset_key == sound_clips.sfx_key(by["asmr"].text, 3.0, False, sound_clips.sound_model())
    # The story check judges (and its pass covers) the prompt as sent.
    doc = _doc()
    judged = sound_clips.clip_doc(doc, _build())
    assert [i.prompt for i in judged.items if i.kind == "sfx"] == [by["asmr"].text]


def test_asmr_sound_is_sent_with_its_wording(auth_client, calls):  # noqa: F811
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready"
    assert [c["prompt"] for c in calls["sfx"]] == [
        "a distant church bell tolling, " + "soft and muffled, distant, heard from indoors, gentle, "
        "no sharp or loud attack"]


@pytest.mark.parametrize("style, level", [("asmr", "volume=-9dB,alimiter=limit=0.25"),
                                          ("sleep", "volume=-5dB,alimiter=limit=0.4"), ("cozy", None)])
def test_soft_styles_sound_effects_sit_lower_in_the_preview_mix(auth_client, calls, graphs, style, level):  # noqa: F811
    s = _new(auth_client, script_text=ASMR, settings={"style": style})
    r = auth_client.post(f"/api/sound/stories/{s['id']}/preview", json={"chapter": 0})
    assert r.status_code == 200, r.text
    graph = graphs["graphs"][-1]
    lines = graph.split(";\n")
    if level is None:
        assert "volume=" not in graph
        return
    # Only the sound effect gets it, not the voices.
    assert sum(level in ln for ln in lines) == 1, graph


# ---------- 5. a line cut at its pauses ----------


def test_a_line_is_cut_at_its_pauses_with_its_leading_tags_on_each_piece(tmp_path, graphs):
    from app.services import sound_clips

    doc = _doc(style="cozy")
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    pieces = [c for c in clips if c.whole is not None]
    assert [c.item.voice_text for c in pieces] == PIECES
    assert [c.gap for c in pieces] == [0.5, 0.5, None]
    assert len({c.fingerprint for c in pieces}) == 3 and len({c.key for c in pieces}) == 3
    # Judged whole, as written.
    judged = sound_clips.clip_doc(doc, clips)
    assert any(i.voice_text.startswith(PIECES[0][:-1]) and "[short pause] Gathering" in i.voice_text
               for i in judged.items)
    assert not any(i.voice_text in PIECES for i in judged.items)
    # Exact silences between the pieces in the mix.
    rows = {c.key: SimpleNamespace(path=_wav(tmp_path / f"{c.key}.wav", 1.0), duration_seconds=1.0)
            for c in pieces}
    sound_clips.mix(doc, pieces, rows, tmp_path / "out.mp3", style="cozy")
    graph = graphs["graphs"][-1]
    # The pause-only line just before it is the mix's first 0.5 s (Codex P2:
    # a silence at the edge of the selection is kept).
    assert all(f"adelay={ms}|{ms}" in graph for ms in (500, 2000, 3500)), graph


def test_the_story_pass_covers_each_piece_as_sent(auth_client, calls):  # noqa: F811
    from app.services import sound_clips, story_pass, story_script

    doc = _doc(style="cozy")
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    check = story_script.check_story(sound_clips.clip_doc(doc, clips),
                                     voices=sound_clips.voices_for(doc, {}, {"style": "cozy"}))
    for text in PIECES:
        assert story_pass.covers(check.story_pass, check, story_pass.line_item("NARRATOR", text))
    assert not story_pass.covers(check.story_pass, check,
                                 story_pass.line_item("NARRATOR", "[whispers] [softly] Something else."))
    # End to end: each piece is sent on its own, through the guard.
    s = _new(auth_client, script_text=ASMR, settings={"style": "cozy"})
    _generate(auth_client, s["id"])
    assert _story(auth_client, s["id"])["status"] == "ready"
    sent = [c["text"] for c in calls["tts"]]
    assert all(p in sent for p in PIECES), sent


# ---------- 6. the voice speed ----------


def test_the_style_speed_is_sent_and_is_in_the_fingerprint(auth_client, calls):  # noqa: F811
    voice = {style: [c for c in _build(style=style) if c.kind == "voice"][0] for style in ("asmr", "sleep", "cozy")}
    assert voice["asmr"].speed == 0.85 and voice["sleep"].speed == 0.9 and voice["cozy"].speed is None
    cast = {"NARRATOR": {"speed": 1.1}}
    own = [c for c in _build(cast=cast) if c.kind == "voice"][0]
    assert own.speed == 1.1 and own.fingerprint != voice["asmr"].fingerprint
    # Set explicitly, 1.0 is sent too.
    assert [c for c in _build(style="cozy", cast={"NARRATOR": {"speed": 1.0}})
            if c.kind == "voice"][0].speed == 1.0
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _generate(auth_client, s["id"])
    assert calls["tts"] and all(c["settings"].get("speed") == 0.85 for c in calls["tts"])
    assert auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()["generate"]["missing"] == 0
    # A character's own speed: its clips are new (missing) and sent at it.
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"NARRATOR": {"speed": 1.1}}})
    assert r.status_code == 200, r.text
    est = auth_client.post("/api/sound/estimate", json={"story_id": s["id"]}).json()["generate"]
    assert est["missing"] == len([b for b in _clips(auth_client, s["id"])["clips"] if b["kind"] == "voice"])
    n = len(calls["tts"])
    _generate(auth_client, s["id"])
    assert calls["tts"][n:] and all(c["settings"]["speed"] == 1.1 for c in calls["tts"][n:])


def test_elevenlabs_gets_the_speed_in_its_voice_settings(auth_client, monkeypatch):
    from app.providers.elevenlabs_tts import ElevenLabsTTSProvider

    bodies = []

    def post(self, url, **kw):  # noqa: ANN001, ANN003
        bodies.append(kw["json"])
        return httpx.Response(200, content=b"ID3", request=httpx.Request("POST", "https://x.test/tts"))

    monkeypatch.setattr(httpx.Client, "post", post)
    p = ElevenLabsTTSProvider(api_key="el")
    p.synthesize(text="Hello.", voice_id="v", settings={"speed": 0.85})
    p.synthesize(text="Hello.", voice_id="v", settings={"speed": 0.9, "voice_settings": {"stability": 0.7}})
    p.synthesize(text="Hello.", voice_id="v")
    assert bodies[0]["voice_settings"] == {"stability": 0.5, "similarity_boost": 0.7, "speed": 0.85}
    assert bodies[1]["voice_settings"] == {"stability": 0.7, "speed": 0.9}
    assert "speed" not in bodies[2]["voice_settings"]


@pytest.mark.parametrize("speed, ok", [(0.95, True), (0.7, True), (1.2, True), (1.5, False), (0.6, False),
                                       (0.83, False)])
def test_a_character_speed_is_validated(auth_client, speed, ok):
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    r = auth_client.patch(f"/api/sound/stories/{s['id']}", json={"cast": {"NARRATOR": {"speed": speed}}})
    if not ok:
        assert r.status_code == 422, r.text
        return
    assert r.status_code == 200, r.text
    assert r.json()["cast_voices"]["NARRATOR"]["speed"] == speed


def test_an_openrouter_voice_gets_no_speed():
    clip = [c for c in _build(cast={"NARRATOR": {"provider": "openrouter", "model": "openai/gpt-4o-mini-tts"}})
            if c.kind == "voice"][0]
    assert clip.speed is None


# ---------- 8. the ASMR de-esser ----------


def test_asmr_voices_get_a_gentle_deesser_milder_for_sleep(tmp_path, graphs):
    from app.services import sound_clips, sound_estimate

    voice = {style: [c for c in _build(style=style) if c.kind == "voice"][0]
             for style in ("asmr", "sleep", "cozy")}
    assert voice["asmr"].deess == sound_clips.DEESS["asmr"] and voice["sleep"].deess == sound_clips.DEESS["sleep"]
    assert voice["cozy"].deess == ""
    # Other styles keep the fingerprint they had.
    c = voice["cozy"]
    assert c.fingerprint == sound_estimate._digest(
        "voice-clip", c.item.voice_text, c.item.tags, c.voice_id, c.provider, c.model, c.voice_settings, c.seed,
        sound_clips.OUTPUT_FORMAT, c.item.instructions, sound_clips.PROCESSING, sound_clips.SAMPLE_RATE,
        c.whisper, round(c.target, 2))
    raw = Path(_wav(tmp_path / "in.wav", 2.0)).read_bytes()
    sound_clips.process_voice(raw, tmp_path / "a.wav", whisper=True, target=-24.0, deess=voice["asmr"].deess)
    assert any("highpass=f=70,deesser=i=0.4" in af for af in graphs["af"]), graphs["af"]
    graphs["af"].clear()
    sound_clips.process_voice(raw, tmp_path / "b.wav", whisper=False, target=-20.0)
    assert not any("deesser" in af for af in graphs["af"])


# ---------- 9. ASMR voice settings ----------


def test_asmr_voices_get_steady_voice_settings_unless_the_character_sets_its_own(auth_client, calls):  # noqa: F811
    from app.services import sound_estimate

    asmr = [c for c in _build() if c.kind == "voice"][0]
    assert asmr.voice_settings == sound_estimate.ASMR_VOICE_SETTINGS
    assert asmr.voice_settings["stability"] == 0.7 and asmr.voice_settings["use_speaker_boost"] is False
    assert [c for c in _build(style="cozy") if c.kind == "voice"][0].voice_settings is None
    own = [c for c in _build(cast={"NARRATOR": {"voice_settings": {"stability": 0.3}}}) if c.kind == "voice"][0]
    assert own.voice_settings == {"stability": 0.3} and own.fingerprint != asmr.fingerprint
    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _generate(auth_client, s["id"])
    assert all(c["settings"]["voice_settings"]["style"] == 0.1 for c in calls["tts"])


# ---------- 10. longer ASMR silences ----------


def test_asmr_silences_are_longer_in_the_mix(tmp_path, graphs):
    from app.services import sound_clips

    text = ("@cast NARRATOR: calm adult narrator\n# One\nFirst line.\nSecond line.\n\nA new paragraph.\n"
            "# Two\nThe next chapter.\n")
    for style, starts in (("cozy", None), ("asmr", True)):
        doc = _doc(text, style)
        clips = [c for c in sound_clips.build(doc, {}, {"style": style}) if c.kind == "voice"]
        # One clip per line here (no merging across the blank line or the chapter).
        rows = {c.key: SimpleNamespace(path=_wav(tmp_path / f"{style}{c.key}.wav", 1.0), duration_seconds=1.0)
                for c in clips}
        sound_clips.mix(doc, clips, rows, tmp_path / f"{style}.mp3", style=style)
        delays = [int(part.split("adelay=")[1].split("|")[0]) for part in graphs["graphs"][-1].split(";\n")
                  if "adelay=" in part]
        gaps = [(b - a) / 1000.0 - 1.0 for a, b in zip(delays, delays[1:], strict=False)]
        if starts is None:
            assert all(abs(g - sound_clips.BREATH) < 0.01 for g in gaps), gaps
            continue
        assert len(gaps) == 2, gaps  # the first two lines merge; then a paragraph, then a chapter
        assert 4.0 <= gaps[0] < 6.0 and gaps[1] >= 8.0, gaps
    lines = _doc("@cast NARRATOR: calm adult narrator\n" + "".join(f"Line {n}.\n" for n in range(10)), "asmr")
    a = sound_clips._asmr_gap(lines, 0, SimpleNamespace(item_keys=["x"], lines=[2]), None)
    b = sound_clips._asmr_gap(lines, 8, SimpleNamespace(item_keys=["x"], lines=[10]), None)
    assert 1.0 <= a <= 2.0 and a < b <= 2.0  # 1-2 s between lines, a little slower toward the end


def test_the_asmr_writer_is_asked_for_long_pauses_and_nothing_sudden():
    from app.providers.openrouter_chat import story_chapter_request

    outline = {"title": "Fog", "cast": [], "chapters": [{"title": "One", "summary": "Fog."}]}
    asmr = story_chapter_request(premise="Fog over a bay.", outline=outline, index=0, minutes=5, style="asmr",
                                 sfx_density="low")
    cozy = story_chapter_request(premise="Fog over a bay.", outline=outline, index=0, minutes=5, style="cozy",
                                 sfx_density="low")
    for words in ("[short pause]", "(pause 3)", "toward the end", "no exclamation marks", "shouting",
                  "no laughter", "bells", "crashes"):
        assert words in asmr, words
    assert "ASMR style" not in cozy


def test_the_asmr_writer_is_asked_for_gentle_triggers_at_a_calm_rhythm():
    from app.providers.openrouter_chat import ASMR_TRIGGER_GAP_LINES, story_chapter_request

    outline = {"title": "Fog", "cast": [], "chapters": [{"title": "One", "summary": "Fog."}]}
    asmr = story_chapter_request(premise="Fog over a bay.", outline=outline, index=0, minutes=5, style="asmr",
                                 sfx_density="high")
    cozy = story_chapter_request(premise="Fog over a bay.", outline=outline, index=0, minutes=5, style="cozy",
                                 sfx_density="high")
    assert ASMR_TRIGGER_GAP_LINES >= 3
    for words in ("gentle ASMR triggers", "calm, even rhythm", "never two trigger cues in a row",
                  f"at least {ASMR_TRIGGER_GAP_LINES} spoken lines between one trigger cue and the next"):
        assert words in asmr, words
        assert words not in cozy, words


@pytest.mark.parametrize("density", ["low", "medium", "high"])
def test_the_mock_asmr_writer_keeps_the_trigger_rhythm(density):
    from app.providers.mock_chat import mock_story_chapter
    from app.providers.openrouter_chat import ASMR_TRIGGER_GAP_LINES

    text = mock_story_chapter(index=0, minutes=10, style="asmr", sfx_density=density)
    rows = [ln for ln in text.splitlines() if not ln.startswith(("(", "@"))]  # pauses and beds aside
    cues = [n for n, ln in enumerate(rows) if ln.startswith("[sfx")]
    assert len(cues) >= 2
    # Never two in a row, and at least ASMR_TRIGGER_GAP_LINES spoken lines apart.
    assert all(b - a - 1 >= ASMR_TRIGGER_GAP_LINES for a, b in zip(cues, cues[1:], strict=False)), cues
    assert not any("bell" in rows[n] for n in cues)
    # Other styles keep their cues.
    assert "bell" in mock_story_chapter(index=0, minutes=10, style="cozy", sfx_density=density)


DENSE = """NARRATOR: The rain began softly on the glass.
[sfx: gentle rain on glass | 4s]
NARRATOR: A page turned somewhere in the quiet room.
[sfx: pages turning slowly | 3s]
(pause 2)
NARRATOR: The lamp hummed low.
NARRATOR: [long pause]
[sfx: soft fingertip tapping on wood | 3s]
// a note
NARRATOR: Fabric shifted as she settled in.
NARRATOR: The kettle cooled on the stove.
@bed ambience "soft rain"
NARRATOR: Her breathing slowed.
[sfx: fabric rustling softly | 2s]
NARRATOR: Outside, the wind eased.
[sfx: a soft thud of a closed book | 2s]
NARRATOR: The house was still.
NARRATOR: Nothing moved.
NARRATOR: The rain went on.
NARRATOR: She slept.
[sfx: rain on the roof | 4s]"""


def _cue_gaps(text: str) -> list[int]:
    from app.services import story_script

    doc = story_script.parse(text, max_minutes=0)
    spoken = sorted({i.line for i in doc.items if i.kind == "speech" and story_script.silence_seconds(i) is None})
    cues = sorted({i.line for i in doc.items if i.kind == "sfx"})
    return [sum(1 for s in spoken if a < s < b) for a, b in zip(cues, cues[1:], strict=False)]


def test_asmr_triggers_too_close_together_are_dropped():
    from app.providers.openrouter_chat import ASMR_TRIGGER_GAP_LINES
    from app.services import story_script

    assert min(_cue_gaps(DENSE)) < ASMR_TRIGGER_GAP_LINES
    got, dropped = story_script.space_triggers(DENSE, ASMR_TRIGGER_GAP_LINES)
    # Pauses, silent lines, comments and beds aren't spoken lines.
    assert _cue_gaps(got) == [5, 5] and dropped == 3
    kept = [ln for ln in got.splitlines() if ln.startswith("[sfx")]
    assert kept == ["[sfx: gentle rain on glass | 4s]", "[sfx: fabric rustling softly | 2s]",
                    "[sfx: rain on the roof | 4s]"]
    # Everything else is kept as it was, in order.
    assert [ln for ln in got.splitlines() if not ln.startswith("[sfx")] == \
        [ln for ln in DENSE.splitlines() if not ln.startswith("[sfx")]
    # A cue written with spaces inside the bracket is a cue alone too.
    spaced = DENSE.replace("[sfx: pages turning", "[ SFX : pages turning")
    assert story_script.space_triggers(spaced, ASMR_TRIGGER_GAP_LINES)[1] == 3
    # A cue on a spoken line is counted, never cut (the words stay).
    mixed = "NARRATOR: One.\n[sfx: rain | 2s]\nNARRATOR: Two.\n[sfx: pages | 2s] The last page was blank.\n"
    assert story_script.space_triggers(mixed, ASMR_TRIGGER_GAP_LINES) == (mixed, 0)
    # Where chapters join: the chapter before (never changed) carries its
    # last cue and the spoken lines after it into the next chapter's rhythm.
    before = "# Chapter 1\nNARRATOR: One.\nNARRATOR: Two.\n[sfx: rain | 2s]\nNARRATOR: Three.\n"
    nxt = "[sfx: pages | 2s]\nNARRATOR: Four.\nNARRATOR: Five.\nNARRATOR: Six.\n[sfx: tapping | 2s]\n"
    got_next, n = story_script.space_triggers(nxt, ASMR_TRIGGER_GAP_LINES, before=before)
    assert n == 1 and got_next.splitlines()[0] == "NARRATOR: Four."
    # 1 line after chapter 1's cue + 3 here = 4: the tapping is kept.
    assert "[sfx: tapping | 2s]" in got_next
    # Chapter 1 had no cue: the next chapter's first cue is the story's first.
    assert story_script.space_triggers(nxt, ASMR_TRIGGER_GAP_LINES, before="NARRATOR: Zero.\n")[1] == 1
    # Already calm: unchanged.
    assert story_script.space_triggers(got, ASMR_TRIGGER_GAP_LINES) == (got, 0)
    assert story_script.space_triggers(DENSE, 0) == (DENSE, 0)


def test_the_asmr_writer_keeps_the_trigger_rhythm_whatever_the_model_sends(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider
    from app.providers.openrouter_chat import ASMR_TRIGGER_GAP_LINES

    real = MockChatProvider.story_chapter

    def dense(self, **kw):  # noqa: ANN001, ANN003
        # A cue after every spoken line: what a writer asked for "rich sound design" might send.
        out = []
        for ln in real(self, **kw).splitlines():
            if ln.startswith("[sfx"):
                continue
            out.append(ln)
            if ln and not ln.startswith(("(", "@", "#", "//")):
                out.append("[sfx: soft fingertip tapping on wood | 2s]")
        return "\n".join(out)

    monkeypatch.setattr(MockChatProvider, "story_chapter", dense)
    got = _written(auth_client, settings={"style": "asmr", "sfx_density": "high"}, target_minutes=5)
    gaps = _cue_gaps(got["script_text"])
    assert gaps and min(gaps) >= ASMR_TRIGGER_GAP_LINES, gaps
    # Other styles keep what the writer sent.
    cozy = _written(auth_client, settings={"style": "cozy", "sfx_density": "high"}, target_minutes=5)
    assert min(_cue_gaps(cozy["script_text"])) == 1


def test_the_asmr_writer_is_asked_for_no_more_triggers_than_the_rhythm_allows():
    from app.providers.openrouter_chat import (
        ASMR_TRIGGER_GAP_LINES,
        SFX_DENSITY_WORDS,
        sfx_density_words,
        story_chapter_request,
        story_outline_request,
    )

    rhythm = f"at most one every {ASMR_TRIGGER_GAP_LINES + 1} spoken lines"
    for density in ("medium", "high"):
        assert rhythm in sfx_density_words(density, "asmr")
        assert "four or more a minute" not in sfx_density_words(density, "asmr")
        assert sfx_density_words(density, "cozy") == SFX_DENSITY_WORDS[density]
    assert "ambience bed" in sfx_density_words("high", "asmr")
    for density in ("none", "low"):
        assert sfx_density_words(density, "asmr") == SFX_DENSITY_WORDS[density]
    outline = {"title": "Fog", "cast": [], "chapters": [{"title": "One", "summary": "Fog."}]}
    chapter = story_chapter_request(premise="Fog.", outline=outline, index=0, minutes=5, style="asmr",
                                    sfx_density="high")
    plan = story_outline_request(premise="Fog.", title="", minutes=5, style="asmr", sfx_density="high", chapters=1)
    assert rhythm in chapter and rhythm in plan
    assert "thuds" in chapter and "slams" in chapter


# ---------- 11. nothing sudden in ASMR ----------


def test_an_asmr_script_from_the_writer_has_no_exclamation_marks(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider
    from app.services import story_script

    real = MockChatProvider.story_chapter

    def loud(self, **kw):  # noqa: ANN001, ANN003
        return "\n".join(ln.replace(".", "!") if not ln.startswith(("[", "(", "@")) else ln
                         for ln in real(self, **kw).splitlines())

    monkeypatch.setattr(MockChatProvider, "story_chapter", loud)
    got = _written(auth_client, settings={"style": "asmr", "sfx_density": "low"}, target_minutes=5)
    assert "!" not in got["script_text"]
    cozy = _written(auth_client, settings={"style": "cozy", "sfx_density": "low"}, target_minutes=5)
    assert "!" in cozy["script_text"]
    assert story_script.calm_marks("Look! Really?! Oh!!") == "Look. Really? Oh."


def test_flagged_clip_rows_are_consistent(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models

    s = _new(auth_client, script_text=ASMR, settings={"style": "asmr"})
    _refuse(monkeypatch, 400)
    _generate(auth_client, s["id"])
    db = _db()
    try:
        rows = db.query(models.SoundClip).filter(models.SoundClip.story_id == s["id"]).all()
    finally:
        db.close()
    bad = [r for r in rows if r.status == "flagged"]
    assert len(bad) == 1 and bad[0].selected and Path(bad[0].path).exists() and bad[0].cost_usd == 0
    assert bad[0].params_json.get("rejected") is True


# ---------- Codex P2s on #74: paragraph breaks and edge silences ----------


def test_a_cue_between_two_asmr_lines_is_a_line_gap_not_a_paragraph(tmp_path, graphs):
    from app.services import sound_clips

    text = ("@cast NARRATOR [center]: calm adult narrator\n\n# Chapter 1: Wind\n"
            "NARRATOR: The wind came in off the water.\n[sfx: soft wind | 3s | under]\n"
            "NARRATOR: It moved the reeds.\n\nNARRATOR: Later the sky cleared.\n")
    doc = _doc(text)
    clips = [c for c in sound_clips.build(doc, {}, {"style": "asmr"}) if c.kind == "voice"]
    assert len(clips) == 3  # the cue doesn't merge them, the blank line ends the second
    first, second = (doc.items.index(next(i for i in doc.items if i.key == c.item_keys[0])) for c in clips[:2])
    gap1 = sound_clips._asmr_gap(doc, first, clips[0], None)
    gap2 = sound_clips._asmr_gap(doc, second, clips[1], None)
    assert gap1 < sound_clips.ASMR_GAPS["paragraph"] <= gap2


def test_edge_silences_are_kept_in_the_preview_mix(tmp_path, graphs):
    from app.services import sound_clips

    text = ("@cast NARRATOR [center]: calm adult narrator\n\n# Chapter 1: Night\n"
            "NARRATOR: [long pause]\nNARRATOR: The house was still.\nNARRATOR: [long pause]\n")
    doc = _doc(text, style="cozy")
    clips = sound_clips.build(doc, {}, {"style": "cozy"})
    assert len(clips) == 1
    rows = {c.key: SimpleNamespace(path=_wav(tmp_path / f"{c.key}.wav", 1.0), duration_seconds=1.0) for c in clips}
    sound_clips.mix(doc, clips, rows, tmp_path / "out.mp3", style="cozy")
    graph = graphs["graphs"][-1]
    lead = int(round(story_script_seconds("[long pause]") * 1000))
    assert f"adelay={lead}|{lead}" in graph, graph  # starts after the leading silence
    assert "apad=whole_dur=" in graph and float(graph.split("apad=whole_dur=")[1].split("[")[0]) > lead / 1000 + 1.0


def story_script_seconds(tag: str) -> float:
    from app.services import story_script

    doc = story_script.parse(f"NARRATOR: {tag}\n", max_minutes=90)
    return float(story_script.silence_seconds(doc.speech()[0]) or 0.0)


# ---------- ffmpeg 8 dropped -filter_complex_script ----------


@pytest.mark.parametrize("help_text, args", [
    ("... -filter_complex_script filename  deprecated ...", ["-filter_complex_script", "g.txt"]),
    ("... -filter_complex graph_description ...", ["-/filter_complex", "g.txt"]),
])
def test_the_mix_graph_is_read_from_a_file_with_the_installed_ffmpegs_option(monkeypatch, help_text, args):
    import subprocess as sp
    from pathlib import Path as P

    from app.services import sound_clips

    sound_clips._script_option_removed.cache_clear()
    monkeypatch.setattr(sp, "run", lambda *a, **kw: SimpleNamespace(stdout=help_text, returncode=0))
    try:
        assert sound_clips._graph_from_file(P("g.txt")) == args
    finally:
        sound_clips._script_option_removed.cache_clear()
