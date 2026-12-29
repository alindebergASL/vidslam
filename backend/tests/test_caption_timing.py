"""Captions that follow the voice (services/caption_timing.py)."""
from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import Client, MockTransport

from app.providers.base import TimedSpeech
from app.services import caption_timing as ct
from app.services.captions import chunk_script, chunk_texts, word_weight

SCRIPT = "The lake was quiet that night. Nobody spoke, not even Ana. Then the lights came on!"


def _recording(path: Path, script: str, *, rate: float = 14.0, pauses: dict[str, float], lead: float = 0.0):
    """A tone where `script` is spoken, evenly at `rate`, and silence after
    each word in `pauses`. Returns when each word starts."""
    parts, starts, at = [], [], lead
    if lead:
        parts.append(f"anullsrc=r=44100:cl=mono,atrim=duration={lead}")
    run = 0.0
    for w in script.split():
        starts.append(at)
        d = word_weight(w) / rate
        run, at = run + d, at + d
        if w in pauses:
            parts += [f"sine=frequency=220:sample_rate=44100:duration={run:.4f}",
                      f"anullsrc=r=44100:cl=mono,atrim=duration={pauses[w]}"]
            run, at = 0.0, at + pauses[w]
    if run:
        parts.append(f"sine=frequency=220:sample_rate=44100:duration={run:.4f}")
    graph = ";".join(f"{p}[a{i}]" for i, p in enumerate(parts))
    graph += ";" + "".join(f"[a{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[o]"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-filter_complex", graph, "-map", "[o]", str(path)], check=True)
    return starts


def _times(text: str, step: float = 0.1) -> list[tuple[float, float]]:
    return [(i * step, (i + 1) * step) for i in range(len(text))]


# ---------- the texts ----------


def test_a_caption_ends_where_a_sentence_does():
    assert chunk_texts("One two three four five six. Seven eight. Nine!") == [
        "One two three", "four five six.", "Seven eight.", "Nine!"]
    assert chunk_texts("Stop. Look at this now.") == ["Stop. Look at this now."]
    assert chunk_texts("No. We went home. Yes, we did.") == ["No. We went home.", "Yes, we did."]
    assert chunk_texts("We met Dr. Lee at 3.5 miles.") == ["We met Dr. Lee", "at 3.5 miles."]
    assert chunk_texts("In 1912, a small observatory in the Andes recorded something strange.") == [
        "In 1912, a small", "observatory in the Andes", "recorded something strange."]
    assert chunk_texts("Try it tomorrow, before your first coffee, and tell me what you see.") == [
        "Try it tomorrow,", "before your first coffee,", "and tell me", "what you see."]
    assert chunk_texts("") == [] and chunk_script("  ", 5) == []


def test_every_word_is_kept_in_order_and_five_at_most():
    text = " ".join(f"w{i}{'.' if i % 7 == 3 else ''}" for i in range(80))
    parts = chunk_texts(text)
    assert " ".join(parts) == text and max(len(p.split()) for p in parts) <= 5
    hints = [c.start_hint for c in chunk_script(text, 30)]
    assert hints[0] == 0 and hints == sorted(set(hints)) and hints[-1] < 30


# ---------- from the pauses ----------


def test_captions_start_with_their_words(tmp_path):
    f = tmp_path / "v.wav"
    starts = _recording(f, SCRIPT, pauses={"night.": 0.9, "spoke,": 0.3, "Ana.": 1.4})
    texts = chunk_texts(SCRIPT)
    timed = ct.follow(texts, ct.spoken_words(SCRIPT, f))
    at = 0
    for c in timed:
        assert abs(c.start - starts[at]) < 0.12, (c, starts[at])
        at += len(c.text.split())
    # A short gap is bridged, a long one isn't, and the last ends with the voice.
    assert [c.text for c in timed] == texts and all(a.end <= b.start for a, b in zip(timed, timed[1:], strict=False))
    before = next(c for c in timed if c.text.endswith("Ana."))
    after = timed[timed.index(before) + 1]
    assert after.start - before.end == pytest.approx(1.4 - 0.4, abs=0.1)
    end = starts[-1] + word_weight("on!") / 14.0
    assert timed[-1].end == pytest.approx(end + 0.4, abs=0.1)


def test_a_breath_inside_a_sentence_is_not_its_end(tmp_path):
    f = tmp_path / "v.wav"
    starts = _recording(f, SCRIPT, pauses={"was": 0.35, "night.": 0.6, "Ana.": 0.6})
    words = ct.spoken_words(SCRIPT, f)
    assert [w.text for w in words] == SCRIPT.split()
    assert max(abs(w.start - s) for w, s in zip(words, starts, strict=True)) < 0.15


def test_a_late_start_waits_for_the_voice(tmp_path):
    f = tmp_path / "v.wav"
    _recording(f, SCRIPT, pauses={"night.": 0.6}, lead=2.0)
    assert ct.follow(chunk_texts(SCRIPT), ct.spoken_words(SCRIPT, f))[0].start == pytest.approx(2.0, abs=0.1)


@pytest.mark.parametrize("silences, total", [
    ([(0.0, 6.0)], 6.0),  # silent (a stand-in voice)
    ([], 0.5),  # far too short for the script
    ([], 90.0),  # far too long: music, or another text
])
def test_a_recording_that_cannot_be_it(silences, total):
    assert ct.by_pauses(SCRIPT.split(), total, silences) is None


def test_a_long_script_is_quick():
    import time

    words = (SCRIPT + " ").split() * 60
    per = 1 / 14.0
    at, silences = 0.0, []
    for w in words:
        at += word_weight(w) * per
        if w[-1] in ".!,":
            silences.append((at, at + 0.4))
            at += 0.4
    t = time.monotonic()
    out = ct.by_pauses(words, at, silences)
    assert len(out) == len(words) and time.monotonic() - t < 10


# ---------- captions that say something else ----------


def test_only_captions_that_say_what_the_voice_says():
    said = [ct.Spoken(w, i * 0.4, i * 0.4 + 0.35) for i, w in enumerate(SCRIPT.split())]
    texts = chunk_texts(SCRIPT)
    # Capitals and marks don't matter, nor one other word.
    loud = [t.upper().replace(",", "").replace("NOBODY", "NO-ONE") for t in texts]
    assert [c.start for c in ct.follow(loud, said)] == [c.start for c in ct.follow(texts, said)]
    assert ct.follow(["Buy now", "and save a lot"], said) is None
    assert ct.follow(texts[:2], said) is None  # half of it
    assert ct.follow(texts, None) is None and ct.follow([], said) is None


def test_an_emoji_does_not_cost_the_timing(tmp_path):
    script = "You lose money every day. Follow for more! 👇"
    assert chunk_texts(script) == ["You lose money every day.", "Follow for more! 👇"]
    assert chunk_texts("🔥 Stop now. Look — here -") == ["🔥 Stop now.", "Look — here -"]
    assert chunk_texts("👇") == ["👇"]
    f = tmp_path / "v.wav"
    starts = _recording(f, "You lose money every day. Follow for more!", pauses={"day.": 0.7})
    spoken = ct.spoken_words(script, f)
    # The planner's captions, some only an emoji.
    for texts in (chunk_texts(script), ["You lose money every day.", "Follow for more!", "👇"],
                  ["🔥", "You lose money every day.", "👀", "Follow for more!"]):
        timed = ct.follow(texts, spoken)
        assert len(timed) == 2 and " ".join(c.text for c in timed) == " ".join(texts)
        assert timed[1].start == pytest.approx(starts[5], abs=0.12)
    assert ct.follow(["👇"], spoken) is None


def test_no_recording_can_fail_a_video(tmp_path, monkeypatch):
    from app.services import hook_lab
    from app.services.pipeline import base_captions

    plain, tagged = tmp_path / "plain.wav", tmp_path / "tagged.wav"
    _recording(plain, SCRIPT, pauses={"night.": 0.9})
    # A title in cp1252, as old recorders write it.
    title = "Aufnahme für Zoë".encode("cp1252") + b"\0\0"
    tag = b"LIST" + (4 + 8 + len(title)).to_bytes(4, "little") + b"INFOINAM" + len(title).to_bytes(4, "little") + title
    raw = plain.read_bytes() + tag
    tagged.write_bytes(raw[:4] + (len(raw) - 8).to_bytes(4, "little") + raw[8:])
    assert ct.spoken_words(SCRIPT, tagged) == ct.spoken_words(SCRIPT, plain) is not None

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("ffmpeg", 120)

    monkeypatch.setattr(hook_lab, "detect_silences", slow)
    plan = SimpleNamespace(caption_chunks=chunk_script(SCRIPT, 12.0), cleaned_voice_script=SCRIPT)
    assert [c.start for c in base_captions(plan, 12.0, plain)] == [c.start_hint for c in plan.caption_chunks]


# ---------- the provider's own times ----------


def test_the_providers_times_are_kept_with_their_audio(tmp_path):
    f = tmp_path / "v.m4a"
    data = TimedSpeech(b"sound")
    data.times = _times("Hi there — you.")
    f.write_bytes(data)
    ct.keep_times(f, data, "Hi there — you.")
    assert [(w.text, round(w.start, 2), round(w.end, 2)) for w in ct.spoken_words("ignored", f)] == [
        ("Hi", 0.0, 0.2), ("there —", 0.3, 0.8), ("you.", 1.1, 1.4)]
    f.write_bytes(b"another recording")
    assert ct._kept(f) is None
    ct.keep_times(f, b"plain", "x")
    assert not ct._times_path(f).exists()


def _elevenlabs(monkeypatch, answers):
    from app.providers import elevenlabs_tts

    asked = []

    def handler(request):
        asked.append(request.url.path.rsplit("/", 1)[-1])
        return answers[len(asked) - 1]

    monkeypatch.setattr(elevenlabs_tts.httpx, "Client",
                        lambda **kw: Client(transport=MockTransport(handler)))
    monkeypatch.setattr("app.services.spend.record_rate_card", lambda *a, **k: None)
    return elevenlabs_tts.ElevenLabsTTSProvider(api_key="k"), asked


def test_elevenlabs_sends_the_times_with_the_voice(monkeypatch):
    import httpx

    def answer(chars):
        return httpx.Response(200, json={"audio_base64": base64.b64encode(b"mp3").decode(), "alignment": {
            "characters": list(chars), "character_start_times_seconds": [i / 10 for i in range(len(chars))],
            "character_end_times_seconds": [(i + 1) / 10 for i in range(len(chars))]}})

    p, asked = _elevenlabs(monkeypatch, [answer("Hey"), answer("Hey you"), httpx.Response(200, content=b"plain")])
    got = p.synthesize(text="Hey", voice_id="v", settings={"with_times": True})
    assert got == b"mp3" and got.times == [(0.0, 0.1), (0.1, 0.2), (0.2, 0.3)]
    other = p.synthesize(text="Hey", voice_id="v", settings={"with_times": True})
    assert other == b"mp3" and other.times == []  # times of another text
    assert p.synthesize(text="Hey", voice_id="v") == b"plain"
    assert asked == ["with-timestamps", "with-timestamps", "v"]


def test_a_model_without_times_still_gives_a_voice(monkeypatch):
    import httpx

    p, asked = _elevenlabs(monkeypatch, [httpx.Response(400, json={}), httpx.Response(200, content=b"plain")])
    assert p.synthesize(text="Hey", voice_id="v", settings={"with_times": True}) == b"plain"
    assert asked == ["with-timestamps", "v"]
    # Any other refusal is one, as before: it isn't asked (or paid for) twice.
    p, asked = _elevenlabs(monkeypatch, [httpx.Response(500, json={})])
    with pytest.raises(httpx.HTTPStatusError):
        p.synthesize(text="Hey", voice_id="v", settings={"with_times": True})
    assert len(asked) == 1


# ---------- in a video ----------


def test_a_videos_captions(tmp_path):
    from app.services.pipeline import base_captions

    f = tmp_path / "v.wav"
    starts = _recording(f, SCRIPT, pauses={"night.": 0.9, "Ana.": 1.4})
    plan = SimpleNamespace(caption_chunks=chunk_script(SCRIPT, 12.0), cleaned_voice_script=SCRIPT)
    timed = base_captions(plan, 12.0, f)
    nobody = next(c for c in timed if c.text.startswith("Nobody"))
    assert nobody.start == pytest.approx(starts[SCRIPT.split().index("Nobody")], abs=0.12)
    # Without a voice, or with one that says something else: as planned.
    spread = [(c.start_hint) for c in plan.caption_chunks]
    assert [c.start for c in base_captions(plan, 12.0)] == spread
    assert [c.start for c in base_captions(plan, 12.0, f, "")] == spread
    assert [c.start for c in base_captions(plan, 12.0, tmp_path / "gone.wav")] == spread


def test_a_hook_variants_captions_keep_the_rest_where_the_voice_says_it(tmp_path):
    from app.services.hook_lab import hook_captions, rest_of_script

    f = tmp_path / "v.wav"
    starts = _recording(f, SCRIPT, pauses={"night.": 0.9, "Ana.": 1.4})
    at = starts[SCRIPT.split().index("Nobody")]
    timed = hook_captions("You won't believe this lake.", rest_of_script(SCRIPT), at - 0.3, 12.0, 1.5,
                          script=SCRIPT, audio=f)
    then = next(c for c in timed if c.text.startswith("Then"))
    assert then.start == pytest.approx(starts[SCRIPT.split().index("Then")], abs=0.12)
    assert timed[0].start == 0.0 and all(a.end <= b.start for a, b in zip(timed, timed[1:], strict=False))
