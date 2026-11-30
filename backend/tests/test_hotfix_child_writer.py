"""After #71's live re-check: a story with a child in it is written by the
planner (Settings -> Models), never the adult text model or its fallback.
Live, an adult text model wrote intimate-sounding cues (clothing rustle,
secretive whispers, a door left open a crack) into a grandpa-and-child
bedtime chapter and the story judge refused it, rightly. The judge is
unchanged; the writer is chosen (sound_studio.child_writer)."""
from __future__ import annotations

import pytest

from .test_adult_features_off import _reset
from .test_hotfix_writer_room import _fake_writer
from .test_sound_scripts import _new, _story

PLANNER = "acme/planner-1"
CHILD = "A 7-year-old girl, Ellie, and her grandpa watch the brightest star, then she is tucked into bed."
ADULT = "A lighthouse keeper keeps the light through a calm, rainy night."


@pytest.fixture
def adult_features(monkeypatch):
    monkeypatch.delenv("ADULT_FEATURES", raising=False)
    _reset()
    yield
    _reset()


def _record(monkeypatch, *, adult: bool) -> list[str]:
    """prompting._chat_for records the model it is asked for ("" = the
    active chat model: the adult text model in adult mode) and writes with
    the mock; the planner is PLANNER."""
    from app.providers.mock_chat import MockChatProvider
    from app.services import content_mode, model_registry, prompting

    asked: list[str] = []

    class Writer(MockChatProvider):
        """Records the model asked for on the writer's own calls (not the
        judges' or the facts call)."""

        def __init__(self, m: str) -> None:
            super().__init__()
            self.asked_for = m

        def story_outline(self, *a, **kw):  # noqa: ANN002, ANN003, ANN201
            asked.append(self.asked_for)
            return super().story_outline(*a, **kw)

        def story_chapter(self, *a, **kw):  # noqa: ANN002, ANN003, ANN201
            asked.append(self.asked_for)
            return super().story_chapter(*a, **kw)

        def enhance_prompt(self, *a, **kw):  # noqa: ANN002, ANN003, ANN201
            asked.append(self.asked_for)
            return super().enhance_prompt(*a, **kw)

    def chat_for(m: str):  # noqa: ANN202
        return Writer(m)

    real_active = model_registry.active_model
    monkeypatch.setattr(prompting, "_chat_for", chat_for)
    monkeypatch.setattr(model_registry, "active_model",
                        lambda kind: PLANNER if kind == "chat" else real_active(kind))
    monkeypatch.setattr(content_mode, "adult_mode", lambda: adult)
    return asked


@pytest.mark.parametrize("adult", [True, False])
def test_a_child_cast_story_is_written_by_the_planner(auth_client, adult_features, monkeypatch, adult):
    asked = _record(monkeypatch, adult=adult)
    s = _new(auth_client, title="The Brightest Star", premise=CHILD, target_minutes=10,
             settings={"style": "sleep", "sfx_density": "medium"})
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    assert _story(auth_client, s["id"])["status"] == "ready"
    # The outline and every chapter: the planner, never "" (the adult model).
    assert asked and set(asked) == {PLANNER}


@pytest.mark.parametrize("adult", [True, False])
def test_an_adult_only_story_keeps_the_active_writer(auth_client, adult_features, monkeypatch, adult):
    asked = _record(monkeypatch, adult=adult)
    s = _new(auth_client, premise=ADULT, target_minutes=10)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    assert _story(auth_client, s["id"])["status"] == "ready"
    assert asked and set(asked) == {""}


def test_a_clean_deployment_writes_a_child_cast_story_with_the_planner(auth_client, monkeypatch):
    from .test_adult_features_off import _clean

    _clean(monkeypatch)
    asked = _record(monkeypatch, adult=False)
    s = _new(auth_client, title="The Brightest Star", premise=CHILD, target_minutes=10,
             settings={"style": "sleep", "sfx_density": "medium"})
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    assert _story(auth_client, s["id"])["status"] == "ready"
    assert asked and set(asked) == {PLANNER}


@pytest.mark.parametrize("why", ["DECLINED", "   "])
def test_a_child_cast_decline_is_never_retried_with_the_adult_fallback(client, monkeypatch, why):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {PLANNER: [why], "acme/fallback": ["MARA: Hello."]}, adult=True)
    with pytest.raises(sound_studio.WriterRefused):
        sound_studio._ask(call, writer=PLANNER)
    assert [m for m, _ in calls] == [PLANNER]


def test_without_a_child_the_adult_fallback_still_answers_a_decline(client, monkeypatch):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {"acme/writer": ["DECLINED"], "acme/fallback": ["MARA: Hello."]},
                               adult=True)
    assert sound_studio._ask(call) == ("MARA: Hello.", "acme/fallback")


def test_enhance_on_a_child_cast_story_asks_the_planner_and_never_the_fallback(client, adult_features,
                                                                               monkeypatch):
    from app.services import prompting, sound_studio

    asked = _record(monkeypatch, adult=True)
    header = "@cast NARRATOR: center, a warm narrator\n@cast ELLIE: left, a 7-year-old girl\n@cast GRANDPA: right, her grandfather"
    out = sound_studio.enhance_text("ELLIE: Goodnight, Grandpa.\nGRANDPA: Goodnight, little star.", "tighten",
                                    header=header, style="sleep", title="The Brightest Star")
    assert out.strip() and asked == [PLANNER]
    # A decline from the planner on a child-cast story stands (no fallback).
    seen: list[str] = []

    class Declines:
        model = PLANNER

        def enhance_prompt(self, *a, **kw):  # noqa: ANN002, ANN003
            return "DECLINED"

    monkeypatch.setattr(prompting, "_chat_for", lambda m: seen.append(m) or Declines())
    with pytest.raises(prompting.EnhanceRefused):
        sound_studio.enhance_text("ELLIE: Goodnight, Grandpa.", "tighten", header=header, style="sleep")
    assert seen == [PLANNER]


def test_child_writer_reads_the_cast_title_and_premise(client, monkeypatch):
    from app.services import model_registry, sound_studio, story_script

    monkeypatch.setattr(model_registry, "active_model", lambda kind: PLANNER)
    adult_doc = story_script.parse("@cast MARA: left, a lighthouse keeper in her forties\nMARA: Hello.")
    child_doc = story_script.parse("@cast ELLIE: left, a 7-year-old girl\nELLIE: Hello.")
    assert sound_studio.child_writer(adult_doc) == ""
    assert sound_studio.child_writer(child_doc) == PLANNER
    assert sound_studio.child_writer(adult_doc, premise=CHILD) == PLANNER
    assert sound_studio.child_writer(adult_doc, title="A story for my 6-year-old") == PLANNER


def test_a_lullaby_in_an_adults_line_is_not_a_child(client, monkeypatch):
    from app.services import model_registry, sound_studio, story_script

    monkeypatch.setattr(model_registry, "active_model", lambda kind: PLANNER)
    doc = story_script.parse("@cast MARA: left, a lighthouse keeper in her forties\n"
                             "MARA: Listen to that rain. It sounds like a lullaby.")
    assert sound_studio.child_writer(doc) == ""
    named = story_script.parse("@cast MARA: left, a lighthouse keeper in her forties\n"
                               "MARA: My 8-year-old daughter is asleep upstairs.")
    assert sound_studio.child_writer(named) == PLANNER


def test_enhance_reads_the_whole_story_for_a_child_named_only_in_an_earlier_chapter(client, adult_features,
                                                                                     monkeypatch):
    from app.services import sound_studio

    asked = _record(monkeypatch, adult=True)
    header = "@cast NARRATOR: center, a warm narrator\n@cast ELLIE: left, a girl\n@cast GRANDPA: right, an old man"
    story = (f"{header}\n\n# Chapter 1\nGRANDPA: You turned seven today, Ellie.\n\n"
             "# Chapter 2\nGRANDPA: Time to sleep, little star.\nELLIE: Goodnight.")
    piece = "# Chapter 2\nGRANDPA: Time to sleep, little star.\nELLIE: Goodnight."
    sound_studio.enhance_text(piece, "tighten", header=header, style="sleep")
    assert asked == [""]  # the piece alone names no child
    asked.clear()
    sound_studio.enhance_text(piece, "tighten", header=header, style="sleep", story_text=story)
    assert asked == [PLANNER]
