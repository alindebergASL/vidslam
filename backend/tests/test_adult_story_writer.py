"""In adult mode the story writer is told adult content between adults is
allowed (it toned such stories down), and a "More adult" rewrite is offered.
Neither for a story with a child in it, nor on a clean deployment; the
checks on what is written are the same as for any story."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from .test_models_catalog import OR
from .test_sound_scripts import _new, _story, _written
from .test_sound_story_round8 import _adult_mode

RULE = "Sexual content between consenting adults is allowed here"
ROMANCE = "Two married adults, both 35, spend a romantic night in a cabin."


@pytest.fixture()
def told(monkeypatch):
    """The mock writer's calls: (which, whether it was told)."""
    from app.providers.mock_chat import MockChatProvider

    seen: list[tuple[str, bool]] = []
    for name in ("story_outline", "story_chapter", "enhance_prompt"):
        real = getattr(MockChatProvider, name)

        def call(self, *a, _real=real, _name=name, **kw):  # noqa: ANN001, ANN002, ANN003
            seen.append((_name, bool(getattr(self, "adult_story", False))))
            return _real(self, *a, **kw)

        monkeypatch.setattr(MockChatProvider, name, call)
    return seen


def _rewrite(c, s: dict, scope: str = "story", **kw):  # noqa: ANN001, ANN202
    return c.post(f"/api/sound/stories/{s['id']}/enhance",
                  json={"action": "adult", "scope": scope, "script_version": s["script_version"], **kw})


def test_the_rule_is_added_and_the_limits_stay(client, monkeypatch):
    from app.providers.openrouter_chat import _STORY_RULES, audio_script_system, story_system

    _adult_mode(monkeypatch)
    plain, adult = story_system(), story_system(True)
    assert RULE in adult and RULE not in plain
    # Nothing else changes: every limit is still there, word for word.
    assert [ln for ln in adult.splitlines() if RULE not in ln] == plain.splitlines()
    more = audio_script_system("adult: Make it more adult", True)
    for limit in ("is an adult (18 or older)", "Never write sexual or suggestive content involving a minor",
                  "REFUSED_MINOR", "No real people"):
        assert limit in _STORY_RULES and limit in adult and limit in more
    assert "never add them" not in more and "never add them" in audio_script_system("tighten: x", True)
    _adult_mode(monkeypatch, features=False)
    assert RULE not in story_system(True) and RULE not in audio_script_system("adult: x", True)
    assert "general audience" in story_system(True)


def test_the_real_request_carries_it(client, monkeypatch):
    from app.providers.openrouter_chat import OpenRouterChatProvider

    from .test_models_catalog import _real

    _real(monkeypatch)
    _adult_mode(monkeypatch)
    with respx.mock:
        route = respx.post(f"{OR}/chat/completions").mock(return_value=httpx.Response(200, json={
            "choices": [{"message": {"content": "{}"}}], "usage": {"cost": 0.002}}))
        for on in (True, False):
            chat = OpenRouterChatProvider(model="vendor/plain-chat", json_mode=False)
            chat.adult_story = on
            chat.story_outline(premise="A night.", title="", minutes=10, style="romance", sfx_density="low",
                               chapters=2)
            chat.enhance_prompt("A night.", "audio_script", direction="tighten: Tighten it.")
            for call in list(route.calls)[-2:]:
                assert (RULE in json.loads(call.request.content)["messages"][0]["content"]) is on


def test_only_adult_mode_and_only_without_a_child(auth_client, monkeypatch, told):
    _adult_mode(monkeypatch)
    s = _written(auth_client, premise=ROMANCE, target_minutes=5)
    assert told and all(on for _, on in told)
    assert s["writer"]["model"] and s["writer"]["child"] is False
    told.clear()
    kids = _written(auth_client, premise="Ellie, 7, and her grandfather watch the stars.", target_minutes=5)
    assert told and not any(on for _, on in told)
    assert kids["writer"]["child"] is True
    told.clear()
    _adult_mode(monkeypatch, mode=False)
    _written(auth_client, premise=ROMANCE, target_minutes=5)
    assert told and not any(on for _, on in told)


def test_more_adult_is_offered_and_run_in_adult_mode(auth_client, monkeypatch, told):
    _adult_mode(monkeypatch)
    assert auth_client.get("/api/sound/config").json()["adult_mode"] is True
    s = _written(auth_client, premise=ROMANCE, target_minutes=5)
    told.clear()
    assert _rewrite(auth_client, s).status_code == 202
    got = _story(auth_client, s["id"])
    assert got["enhance"]["status"] == "ready" and got["script_text"] == s["script_text"]  # a proposal
    assert told and all(t == ("enhance_prompt", True) for t in told)


@pytest.mark.parametrize("features, mode, says", [(True, False, "Turn on Adult mode"),
                                                  (False, True, "general-audience")])
def test_more_adult_is_refused_with_adult_mode_off(auth_client, monkeypatch, told, features, mode, says):
    _adult_mode(monkeypatch, features=features, mode=mode)
    s = _written(auth_client, target_minutes=5)
    told.clear()
    r = _rewrite(auth_client, s)
    assert r.status_code == 422 and says in r.json()["detail"] and not told
    assert auth_client.get("/api/sound/config").json()["adult_mode"] is False


def test_more_adult_is_never_done_with_a_child_in_the_story(auth_client, monkeypatch, told):
    _adult_mode(monkeypatch)
    script = ("@cast MARA [left]: adult keeper\n@cast TOM [right]: adult, her husband\n"
              "# One\nMARA: Good night, love.\nTOM: Good night.\n# Two\nTOM: Our daughter Ellie is 7 years old.\n")
    s = _new(auth_client, premise=ROMANCE, script_text=script)
    # The whole story counts, not only the part that is rewritten.
    one = script.index("# One")
    two = script.index("# Two")
    for kw in ({}, {"scope": "selection", "start": one, "end": two, "text": script[one:two]}):
        r = _rewrite(auth_client, s, **kw)
        assert r.status_code == 422 and "mentions a child" in r.json()["detail"], r.text
    assert not told


def test_the_job_asks_again_before_it_pays(client, monkeypatch, told):
    from app.services import sound_studio
    from app.services.safety import UnsafeScriptError

    _adult_mode(monkeypatch, mode=False)  # switched off after the job was queued
    with pytest.raises(UnsafeScriptError, match="Turn on Adult mode"):
        sound_studio.enhance_text("MARA: Good night.", "adult")
    _adult_mode(monkeypatch)
    with pytest.raises(UnsafeScriptError, match="mentions a child"):
        sound_studio.enhance_text("MARA: Good night.", "adult", story_text="MARA: Our daughter Ellie is 7 years old.")
    assert not told


@pytest.mark.parametrize("summary", ["In the morning their 8-year-old son comes home.", "Tim, 9, comes home."])
def test_a_child_only_in_the_chapter_plan_counts(auth_client, monkeypatch, told, summary):
    """Every chapter call is sent the whole plan (host review of PR 117)."""
    from app.providers.mock_chat import MockChatProvider

    _adult_mode(monkeypatch)
    real = MockChatProvider.story_outline

    def outline(self, **kw):  # noqa: ANN001, ANN003, ANN202
        plan = json.loads(real(self, **kw))
        plan["chapters"][-1]["summary"] = summary
        return json.dumps(plan)

    monkeypatch.setattr(MockChatProvider, "story_outline", outline)
    s = _written(auth_client, premise=ROMANCE, target_minutes=12)
    chapters = [on for name, on in told if name == "story_chapter"]
    assert len(chapters) >= 2 and not any(chapters)  # from the first chapter on
    assert s["writer"]["child"] is True


@pytest.mark.parametrize("line", ["# Their 8-year-old son comes home", "# Tim, 9",
                                  "// their daughter is 7 years old", "// Ellie (7) wakes up",
                                  "[sfx: an 8-year-old boy laughing | 3s]"])
def test_a_child_in_a_part_no_voice_reads_counts(auth_client, monkeypatch, told, line):
    from app.services import sound_studio

    _adult_mode(monkeypatch)
    script = f"@cast MARA [left]: adult keeper\n# One\nMARA: Good night, love.\n{line}\nMARA: Sleep well.\n"
    s = _new(auth_client, premise=ROMANCE, script_text=script)
    r = _rewrite(auth_client, s)
    assert r.status_code == 422 and "mentions a child" in r.json()["detail"], r.text
    # Any other rewrite goes ahead, without the rule.
    sound_studio.enhance_text("MARA: Good night, love.", "tighten", story_text=script)
    assert told == [("enhance_prompt", False)]


def test_ordinary_headings_cues_and_plans_are_not_a_child():
    from app.services import sound_studio, story_script

    script = ("@cast MARA [left]: adult, 35, a keeper\n# Chapter 12: The Cabin\n"
              "[sfx: soft rain on the window | 6s | under]\nMARA [whispers]: Come here. (pause 5)\n"
              "@bed ambience \"a crackling fire\"\n// room 12, their 10th anniversary\nMARA: Good night.\n")
    doc = story_script.parse(script, max_minutes=0)
    other = sound_studio.unvoiced_text(script, doc) + "\nChapter 7\nAt 7 they open the wine. Two years later."
    assert "Chapter 12" in other and not sound_studio.has_child(doc, title="The Cabin", premise=ROMANCE, other=other)


# ---------- a number read in context ----------

YEARS = "Two adults, both 38, who have not seen each other for 12 years meet again and spend the night together."


@pytest.fixture()
def ages(monkeypatch):
    """The mock planner's reading of a number in context, with nothing kept."""
    from app.providers import mock_chat
    from app.services import sound_studio

    monkeypatch.setattr(mock_chat, "UNDER_18_REPLY", None)
    monkeypatch.setattr(mock_chat, "UNDER_18_CALLS", [])
    sound_studio._ADULTS_CLEARED.clear()
    yield mock_chat
    sound_studio._ADULTS_CLEARED.clear()


def test_a_length_of_time_is_not_a_child(auth_client, monkeypatch, told, ages):
    """The owner's story ("not seen for N years") went to the general writer."""
    _adult_mode(monkeypatch)
    s = _written(auth_client, premise=YEARS, target_minutes=12)
    assert s["writer"]["child"] is False and told and all(on for _, on in told)
    assert all(YEARS in t for t in ages.UNDER_18_CALLS)
    told.clear()
    assert _rewrite(auth_client, s).status_code == 202
    assert _story(auth_client, s["id"])["enhance"]["status"] == "ready"
    assert told and all(on for _, on in told)
    assert len(ages.UNDER_18_CALLS) == len(set(ages.UNDER_18_CALLS))  # the same text is never asked about twice


@pytest.mark.parametrize("reply", [{"under_18": True}, {"under_18": "false"}, {}, RuntimeError("down")])
def test_unsure_or_unreadable_counts_as_a_child(auth_client, monkeypatch, told, ages, reply):
    _adult_mode(monkeypatch)
    monkeypatch.setattr(ages, "UNDER_18_REPLY", reply)
    s = _written(auth_client, premise=YEARS, target_minutes=5)
    assert s["writer"]["child"] is True and told and not any(on for _, on in told)
    r = _rewrite(auth_client, s)
    assert r.status_code == 422 and "mentions a child" in r.json()["detail"]


@pytest.mark.parametrize("premise", [
    "Two adults who have not met for 12 years; their kids are away.", "A 12-year-old and her aunt, for 12 years.",
    "Married for 12 years, with Tim (9) next door.", "Married for 12 years, with Tim (nine) next door.", "A teacher of 12 years and a third-grader."])
def test_clear_words_are_never_asked_about(client, monkeypatch, ages, premise):
    from app.services import sound_studio, story_script

    _adult_mode(monkeypatch)
    monkeypatch.setattr(ages, "UNDER_18_REPLY", {"under_18": False})
    doc = story_script.parse("@cast MARA [left]: adult keeper\nMARA: Hello.", max_minutes=0)
    about = {"title": "", "premise": YEARS, "other": ""}
    assert sound_studio.child_writer(doc, **about) == ""
    ages.UNDER_18_CALLS.clear()
    for where in ("title", "premise", "other"):
        assert sound_studio.child_writer(doc, **{**about, where: premise})
    said = story_script.parse("@cast MARA [left]: adult keeper\nMARA: My 8-year-old daughter sleeps.", max_minutes=0)
    assert sound_studio.child_writer(said, **about)
    assert ages.UNDER_18_CALLS == []


def test_a_bare_age_is_read_in_context_and_stays_a_child(client, monkeypatch, ages):
    from app.services import sound_studio, story_script

    _adult_mode(monkeypatch)
    doc = story_script.parse("@cast MARA [left]: adult keeper\nMARA: Hello.", max_minutes=0)
    assert sound_studio.child_writer(doc, premise="Ellie, 7, and her grandfather watch the stars.")
    assert sound_studio.child_writer(doc, premise=YEARS, other="# One\nThey talk.\n# Tim, 9\nMorning.")
    assert "Tim, 9" in ages.UNDER_18_CALLS[-1] and YEARS in ages.UNDER_18_CALLS[-1]
    # On a line of its own in the premise or the cast too.
    assert sound_studio.child_writer(doc, premise="A family at sea.\nTim, 9\nMara, 38")
    # Too long to be read whole: never cut, a child.
    ages.UNDER_18_CALLS.clear()
    assert sound_studio.child_writer(doc, premise=YEARS + " The rain fell." * 500) and ages.UNDER_18_CALLS == []


@pytest.mark.parametrize("line", ["My age is 16.", "I'm only 9.", "She was fifteen then.", "At 15 I ran away."])
def test_an_age_said_aloud_is_read_with_the_premise(client, monkeypatch, ages, line):
    """Review of PR 119: only the premise raised the question, and the spoken
    age that answers it wasn't shown."""
    from app.services import sound_studio, story_script

    _adult_mode(monkeypatch)
    monkeypatch.setattr(ages, "UNDER_18_REPLY", {"under_18": False})
    doc = story_script.parse(f"@cast MARA [left]: adult, 38\nMARA: Come in.\nMARA: {line}\nMARA: The rain fell.",
                             max_minutes=0)
    if sound_studio.child_writer(doc, premise=YEARS):
        assert ages.UNDER_18_CALLS == []  # clear without asking
    else:
        assert f"MARA: {line}" in ages.UNDER_18_CALLS[-1] and "MARA: Come in." in ages.UNDER_18_CALLS[-1]
        sound_studio._ADULTS_CLEARED.clear()
        monkeypatch.setattr(ages, "UNDER_18_REPLY", {"under_18": True})
        assert sound_studio.child_writer(doc, premise=YEARS)


def test_every_spoken_line_is_read(client, monkeypatch, ages):
    """Host review of PR 119: a child no pattern catches."""
    from app.services import minor_check, sound_studio, story_script

    _adult_mode(monkeypatch)
    monkeypatch.setattr(ages, "UNDER_18_REPLY", {"under_18": False})
    line = "MARA: The smallest one still can't tie her own shoes."
    assert not minor_check.minor_hint(line) and not sound_studio._MAYBE_AGE_RE.search(line)
    calm = "MARA: The rain fell.\n" * 9
    doc = story_script.parse(f"@cast MARA [left]: adult, 38\n{calm}{line}\n{calm}", max_minutes=0)
    assert sound_studio.child_writer(doc, premise=YEARS, other="# The harbour") == ""
    assert line in ages.UNDER_18_CALLS[-1] and "# The harbour" in ages.UNDER_18_CALLS[-1]
    # Too long for that: the lines that may name an age, never a cut text.
    ages.UNDER_18_CALLS.clear()
    calm = f"MARA: {'The rain fell on the roof. ' * 12}\n" * 200
    doc = story_script.parse(f"@cast MARA [left]: adult, 38\n{calm}MARA: At 15 I ran away.\n{calm}", max_minutes=0)
    assert sound_studio.child_writer(doc, premise=YEARS) == ""
    assert len(ages.UNDER_18_CALLS) == 1 and "MARA: At 15 I ran away." in ages.UNDER_18_CALLS[0]


def test_a_long_story_is_read_in_parts(client, monkeypatch, ages):
    from app.services import sound_studio, story_script

    _adult_mode(monkeypatch)

    def said(n: int) -> str:
        rain = "the rain kept falling on the roof " * 9
        return "@cast MARA [left]: adult, 38\n" + "".join(
            f"MARA: Night {100 + k}: I waited for 12 years, and {rain}\n" for k in range(n))

    doc = story_script.parse(said(60), max_minutes=0)
    assert sound_studio.child_writer(doc, premise=YEARS) == ""
    asked = ages.UNDER_18_CALLS
    assert len(asked) > 1 and all(len(t) <= sound_studio.ADULTS_TEXT_MAX and YEARS in t for t in asked)
    assert sum(t.count("I waited for 12 years") for t in asked) == 60
    # One part that isn't clearly adult is enough.
    more = story_script.parse(said(60) + "MARA: My age is 16.\n", max_minutes=0)
    assert sound_studio.child_writer(more, premise=YEARS)
    ages.UNDER_18_CALLS.clear()
    longer = story_script.parse(said(300), max_minutes=0)
    assert sound_studio.child_writer(longer, premise=YEARS) and ages.UNDER_18_CALLS == []


def test_nothing_is_asked_outside_adult_mode(client, monkeypatch, ages):
    from app.services import sound_studio, story_script

    doc = story_script.parse("MARA: Hello.", max_minutes=0)
    for kw in ({"mode": False}, {"features": False}):
        _adult_mode(monkeypatch, **kw)
        assert sound_studio.child_writer(doc, premise=YEARS)
    assert ages.UNDER_18_CALLS == []


@pytest.mark.parametrize("content, want", [
    ('{"under_18": false, "reason": "A length of time."}', False), ('{"under_18": true, "reason": "x"}', True),
    ('{"under_18": tr', None), ('{"under_18": "false"}', None), ('{"under_18": null}', None),
    ('{"under_18": true, "under_18": false}', True), ('{"under_18": false, "under_18": true}', True),
    ('{"under_18": false, "under_18": false}', None),
    ('Sure. {"under_18": false}', None), ('{"under_18": false} {"under_18": true}', True), ("DECLINED", None)])
def test_the_real_reply_is_read_strictly(client, monkeypatch, content, want):
    from app.providers.openrouter_chat import OpenRouterChatProvider

    from .test_models_catalog import _real

    _real(monkeypatch)
    with respx.mock:
        route = respx.post(f"{OR}/chat/completions").mock(return_value=httpx.Response(200, json={
            "choices": [{"message": {"content": content}}], "usage": {"cost": 0.0004}}))
        chat = OpenRouterChatProvider(model="vendor/plain-chat", json_mode=False)
        if want is None:
            with pytest.raises(Exception):  # noqa: B017, PT011 — any: the caller counts it as a child
                chat.classify_under_18("Premise:\nx")
        else:
            assert chat.classify_under_18("Premise:\nx")["under_18"] is want
        assert "is anyone in the story under 18" in json.loads(route.calls[0].request.content)["messages"][0]["content"]
