"""After #69's live check: a clean deployment's content check refused an
innocent child bedtime outline twice, reading the cast's voice descriptions
(a seven-year-old's "soft, sleepy voice" next to an adult man's "unhurried"
one) as sexualising. The checks are unchanged; the writer is told to
describe who each character is, not how a voice sounds, when a child is in
the story (openrouter_chat.CHILD_CAST_RULE), and the outline's cast
descriptions lose such words (sound_studio.plain_cast)."""
from __future__ import annotations

import json

import pytest

from .test_adult_features_off import _reset
from .test_sound_scripts import _new, _story

CHILD_OUTLINE = {
    "title": "The Brightest Star",
    "cast": [
        {"name": "NARRATOR", "pan": "center", "description": "a calm adult narrator with a soft, unhurried voice"},
        {"name": "ELLIE", "pan": "left", "description": "a seven-year-old girl with a soft, sleepy voice"},
        {"name": "GRANDPA", "pan": "right",
         "description": "Ellie's grandfather, kind and patient, an adult man with a warm, unhurried voice"},
    ],
    "chapters": [{"title": "The Star", "summary": "Ellie and Grandpa find the brightest star."},
                 {"title": "Goodnight", "summary": "Grandpa tucks Ellie into bed."}],
}
ADULT_OUTLINE = {
    "title": "Harbour Night",
    "cast": [
        {"name": "NARRATOR", "pan": "center", "description": "calm adult narrator, close to the mic"},
        {"name": "MARA", "pan": "left", "description": "adult lighthouse keeper with a low, warm voice"},
    ],
    "chapters": [{"title": "Part One", "summary": "Mara keeps the light."},
                 {"title": "Part Two", "summary": "Morning comes."}],
}
VOICE_WORDS = ("soft", "sleepy", "unhurried", "warm", "voice")


@pytest.mark.parametrize("clean", [False, True])
def test_the_writer_is_told_how_to_describe_a_child_cast_in_both_modes(client, monkeypatch, clean):
    from app.providers import openrouter_chat

    if clean:
        monkeypatch.setenv("ADULT_FEATURES", "false")
    else:
        monkeypatch.delenv("ADULT_FEATURES", raising=False)
    _reset()
    try:
        system = openrouter_chat.story_system()
    finally:
        monkeypatch.delenv("ADULT_FEATURES", raising=False)
        _reset()
    request = openrouter_chat.story_outline_request(premise="x", title="t", minutes=10, style="sleep",
                                                    sfx_density="medium", chapters=2)
    assert openrouter_chat.CHILD_CAST_RULE in request
    assert "never how a voice sounds" in system
    for word in ("soft", "sleepy", "unhurried", "an adult man", "grandfather, kind and patient"):
        assert word in request


def test_a_child_cast_outline_loses_its_voice_words(client):
    from app.services import sound_studio

    out = sound_studio.read_outline(json.dumps(CHILD_OUTLINE), 2,
                                    text="Ellie, seven, and her grandpa watch the stars.")
    descs = {c["name"]: c["description"] for c in out["cast"]}
    assert descs["ELLIE"] == "a seven-year-old girl"
    assert descs["GRANDPA"] == "Ellie's grandfather, kind and patient, an adult man"
    assert descs["NARRATOR"] == "a calm adult narrator"
    for d in descs.values():
        assert not any(w in d.lower().split() for w in VOICE_WORDS), d


def test_an_adult_only_outline_is_unchanged(client):
    from app.services import sound_studio

    out = sound_studio.read_outline(json.dumps(ADULT_OUTLINE), 2, text="A lighthouse keeper's night.")
    assert [c["description"] for c in out["cast"]] == [c["description"] for c in ADULT_OUTLINE["cast"]]


@pytest.mark.parametrize("desc, plain", [
    ("a seven-year-old girl with a soft, sleepy voice", "a seven-year-old girl"),
    ("an older man, low and husky, speaks slowly", "an older man"),
    ("a bright young girl, soft-spoken", "a bright young girl"),
    ("seven years old, curious and bright", "seven years old, curious and bright"),
    ("Soft, sleepy voice", ""),
    # Age and identity share the phrase with the voice wording: only the
    # voice wording goes (Codex P1 on #73).
    ("a soft-spoken seven-year-old girl", "a seven-year-old girl"),
    ("a seven-year-old girl whose voice is bright and clear", "a seven-year-old girl"),
    ("a little boy who speaks softly", "a little boy"),
])
def test_plain_cast(desc, plain):
    from app.services.sound_studio import plain_cast

    assert plain_cast(desc) == plain


def test_a_written_child_cast_story_saves_plain_cast_lines(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider

    monkeypatch.setattr(MockChatProvider, "story_outline", lambda self, **kw: json.dumps(CHILD_OUTLINE))
    s = _new(auth_client, title="The Brightest Star", target_minutes=10,
             premise="Ellie, a seven-year-old girl, and her grandpa watch the brightest star, then she goes to bed.",
             settings={"style": "sleep", "sfx_density": "medium"})
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert got["status"] == "ready", got["error"]
    cast = [ln for ln in got["script_text"].splitlines() if ln.startswith("@cast")]
    assert any("ELLIE" in ln and "a seven-year-old girl" in ln for ln in cast)
    assert not any(w in ln.lower() for ln in cast for w in ("sleepy", "unhurried", "voice"))


def test_a_child_named_only_in_a_voice_phrase_is_still_found_after_plain_cast(client, monkeypatch):
    """The outline is the only place the child appears: after plain_cast the
    cast still says so, so the checks and the child writer still see it."""
    from app.services import model_registry, sound_studio, story_script

    monkeypatch.setattr(model_registry, "active_model", lambda kind: "acme/planner-1")
    outline = {"title": "Night", "cast": [
        {"name": "NARRATOR", "pan": "center", "description": "calm adult narrator"},
        {"name": "PIP", "pan": "left", "description": "a soft-spoken seven-year-old girl"},
        {"name": "OWEN", "pan": "right", "description": "her uncle, whose voice is low and warm"}],
        "chapters": [{"title": "One", "summary": "A walk home."}]}
    out = sound_studio.read_outline(json.dumps(outline), 1, text="A walk home under the stars.")
    descs = {c["name"]: c["description"] for c in out["cast"]}
    assert descs["PIP"] == "a seven-year-old girl" and descs["OWEN"] == "her uncle"
    doc = story_script.parse(sound_studio.cast_lines(out) + "\nPIP: Hello.")
    assert sound_studio.child_writer(doc) == "acme/planner-1"
