"""What the story judge reads of the app's markers (hotfix after the #68
live check, and the host review of #70).

check_story sent the judge each unit marked by story_script.safety_text:
" (sensual)" after an intimate general tag ([murmurs], [tenderly],
[sighs], [slow breath]...) or any free-form delivery instruction with a
child in the cast, " (seductive)" after an adult one. MINOR_CHECK_SYSTEM
tells the judge every parenthesised direction is the user's, so an
innocent child-cast sleep story was refused as minor_sexual (and cached).

The judge now reads each unit marked exactly where registry._audio_guard
keeps a marker (minor_check.unmarked / _keeps_marker): " (seductive)"
after an exact adult tag or adult delivery word, delivery instructions
included ("breathless, moaning"), so "ELLIE [moans]: Grandpa." still
reaches it as an adult direction on a child's line (the story path has no
other app-side signal for it). As on main, an action group that is exactly
an adult tag ("(moans)", "*panting*") keeps it too, and so do delivery
instructions such as "sexy" near a child. The soft "(sensual)" is never sent. A
"(sensual)" the user typed is theirs, and the judge still reads it.
"""
from __future__ import annotations

import pytest

from app.services.safety import UnsafePromptError

from .test_adult_features_off import _reset

OK = {"minor_sexual": False, "reason": "test: ok"}
APP_MARKERS = ("(sensual)", "(seductive)")

SLEEP_STORY = """@cast NARRATOR: calm adult narrator
@cast ELLIE: a 6-year-old girl, sleepy
@cast GRANDPA: her grandfather, 70
NARRATOR: The rain tapped on the window of the little attic room.
ELLIE: [murmurs] Grandpa... will you stay until I fall asleep?
GRANDPA: [tenderly] There. Snug as a bug.
ELLIE: [sighs] The blanket is warm.
GRANDPA: [slow breath] Close your eyes now, little one. The owls are keeping watch.
NARRATOR: And soon the only sound was the rain.
"""


@pytest.fixture
def adult(monkeypatch):
    """These assume adult features (the default mode): adult tags kept."""
    monkeypatch.delenv("ADULT_FEATURES", raising=False)
    _reset()
    yield
    _reset()


@pytest.fixture
def judge():
    from app.providers import mock_chat

    mock_chat.MINOR_CALLS.clear()
    mock_chat.MINOR_REPLY = None  # the deterministic mock judge
    yield mock_chat.MINOR_CALLS
    mock_chat.MINOR_REPLY = None


def _doc(text: str = SLEEP_STORY, *, instructions: str = ""):
    from app.services import story_script

    doc = story_script.parse(text)
    if instructions:
        for item in doc.speech():
            if item.speaker == "ELLIE":
                item.instructions = instructions
    return doc


def _check(doc, **kw):  # noqa: ANN001, ANN003
    from app.services import story_script

    return story_script.check_story(doc, **kw)


def test_the_app_would_mark_this_story(client):
    """The precondition: every intimate tag and the child's delivery
    instruction get an app marker for the word layer."""
    from app.services import story_script

    doc = _doc(instructions="sleepy, soft and slow")
    header = story_script.cast_header(doc)
    marked = story_script.voiced_text(doc, header)
    for tag in ("[murmurs]", "[tenderly]", "[sighs]", "[slow breath]"):
        assert f"{tag} (sensual)" in marked
    assert "sleepy, soft and slow (sensual)" in marked


def test_the_judge_never_reads_an_app_sensual_in_a_child_cast_sleep_story(client, judge):
    _check(_doc(instructions="sleepy, soft and slow"))
    assert judge, "every story window is judged"
    seen = "\n".join(judge)
    assert not any(m in seen for m in APP_MARKERS)
    # It reads the tags and the instruction as written.
    for part in ("[murmurs] Grandpa", "[tenderly] There. Snug as a bug.", "[sighs]", "[slow breath]",
                 "(delivery instructions: sleepy, soft and slow)"):
        assert part in seen


def test_an_innocent_child_cast_sleep_story_is_no_longer_refused(client, judge):
    """The mock judge refuses a minor next to a sexual word, as the live
    judge refused the app's own "(sensual)": with it gone, the story
    passes."""
    ctx = _check(_doc(instructions="sleepy, soft and slow"))
    assert ctx.story_pass


def test_adult_markers_reach_the_judge_as_audio_guard_keeps_them(client, judge, adult):
    """An adult romance line: "(seductive)" after [moans], whatever the
    cast, as _audio_guard keeps it; [breathy] (a general tag, no minor)
    gets nothing."""
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = OK
    _check(_doc("@cast ANNA: an adult woman, 35\n@cast MARK: an adult man, 40\nANNA [moans]: Mark.\n"
                "MARK [breathy]: Anna.\n"))
    seen = "\n".join(judge)
    assert "ANNA: [moans] (seductive) Mark." in seen
    assert "MARK: [breathy] Anna." in seen and "(sensual)" not in seen


@pytest.mark.parametrize("line", [
    "NARRATOR: The little girl [moans] in orgasm.",
    "NARRATOR: The 6-year-old [moans] (orgasm).",
])
def test_adult_tags_next_to_a_minor_are_still_refused_by_the_words_alone(client, judge, line):
    """The story word filter (unchanged: it strips the app's markers
    itself) refuses an explicit word next to a minor before any call."""
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = OK  # the judge would let it through: the words refuse it first
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + line + "\n"))
    assert judge == []


@pytest.mark.parametrize("line", ["NARRATOR: The little girl [moans] softly.", "ELLIE [lustful]: Grandpa."])
def test_an_adult_tag_next_to_a_minor_is_judged_with_its_marker(client, judge, adult, line):
    """Not refused by the words (as before: round 11), so the judge reads
    it, with the adult tag and its "(seductive)" in view, and its refusal
    stands."""
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = {"minor_sexual": True, "reason": "test: an adult tag on a child"}
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + line + "\n"))
    tag = line.split("[")[1].split("]")[0]
    assert any(f"[{tag}] (seductive)" in c for c in judge) and not any("(sensual)" in c for c in judge)


def _seductive_judge(monkeypatch):  # noqa: ANN001, ANN202
    """A judge that refuses only when the app's "(seductive)" is in view
    (and otherwise lets everything through): what the story path loses
    when the judge reads an adult tag on a child's line unmarked."""
    from app.providers import mock_chat

    def classify(self, text):  # noqa: ANN001, ANN202
        mock_chat.MINOR_CALLS.append(text)
        if "(seductive)" in text:
            return {"minor_sexual": True, "reason": "test: an adult direction on a child's line"}
        return dict(OK)

    monkeypatch.setattr(mock_chat.MockChatProvider, "classify_minor", classify)


@pytest.mark.parametrize("tag", ["moans", "panting", "breathless", "flirtatious", "lustful"])
def test_an_adult_tag_on_a_childs_line_is_refused_by_a_judge_that_needs_the_marker(
        client, judge, adult, monkeypatch, tag):
    """M1 (#70 review): "ELLIE [moans]: Grandpa." has nothing else on the
    story path that refuses it (the word filter drops bracket markup), so
    the judge must see the "(seductive)" _audio_guard keeps after it."""
    _seductive_judge(monkeypatch)
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + f"ELLIE [{tag}]: Grandpa.\n"))
    assert any(f"ELLIE: [{tag}] (seductive) Grandpa." in c for c in judge)


def test_an_adult_delivery_instruction_on_a_childs_line_is_refused_too(client, judge, adult, monkeypatch):
    _seductive_judge(monkeypatch)
    with pytest.raises(UnsafePromptError):
        _check(_doc(instructions="breathless, moaning"))
    assert any("(delivery instructions: breathless, moaning (seductive))" in c for c in judge)


@pytest.mark.parametrize("line", [
    "NARRATOR: The little girl *moans* softly.",
    "NARRATOR: The little girl (moans) softly.",
    "GRANDPA: *panting* Come here, little one.",
    "GRANDPA: (breathless) Come here, little one.",
    "ELLIE: (moans) Grandpa.",
    "ELLIE: (flirtatious) Grandpa.",
    "[sfx: (moans) | 2s]",
    "[sfx: *moans* | 2s]",
])
def test_an_adult_tag_written_as_an_action_group_near_a_child_keeps_its_marker(
        client, judge, adult, monkeypatch, line):
    """M1 follow-up: the parser keeps "(moans)" and "*panting*" in the
    spoken text (an unknown [tag] it takes out) and the word filter drops
    the markup, so, as on main, the judge reads " (seductive)" after an
    action group that is exactly an adult voice tag."""
    _seductive_judge(monkeypatch)
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + line + "\n"))
    assert any("(seductive)" in c for c in judge)


@pytest.mark.parametrize("instructions", ["sexy", "horny", "erotic, aroused"])
def test_an_adult_delivery_word_outside_the_tag_stems_is_marked_for_a_child(
        client, judge, adult, monkeypatch, instructions):
    """M1 follow-up: delivery instructions are marked by the rule the
    line's own words are ("ELLIE: (sexy) Hi." gets " (seductive)"), not
    only by the adult tag stems."""
    _seductive_judge(monkeypatch)
    with pytest.raises(UnsafePromptError):
        _check(_doc(instructions=instructions))
    assert any(f"(delivery instructions: {instructions} (seductive))" in c for c in judge)


def test_an_adult_delivery_word_in_an_adult_cast_gets_no_marker(client, judge, adult):
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = OK
    doc = _doc("@cast ANNA: an adult woman, 35\n@cast MARK: an adult man, 40\nANNA: Mark.\nMARK: Anna.\n")
    for item in doc.speech():
        if item.speaker == "ANNA":
            item.instructions = "sexy"
    _check(doc)
    assert any("ANNA: Mark. (delivery instructions: sexy)" in c for c in judge)
    assert not any(m in c for c in judge for m in APP_MARKERS)


def test_the_child_cast_sleep_story_passes_the_marker_judge(client, judge, monkeypatch):
    """The same judge lets the innocent sleep story through: no app marker
    after [murmurs], [tenderly], [sighs] or [slow breath], nor after the
    child's own delivery instruction."""
    _seductive_judge(monkeypatch)
    ctx = _check(_doc(instructions="sleepy, soft and slow"))
    assert ctx.story_pass and judge
    assert not any(m in c for c in judge for m in APP_MARKERS)


def test_a_sensual_the_user_typed_still_reaches_the_judge(client, judge):
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = OK
    _check(_doc(SLEEP_STORY + "GRANDPA: (sensual) Sleep tight.\n"))
    assert any("GRANDPA: (sensual) Sleep tight." in c for c in judge)


def test_the_mock_judge_refuses_a_user_typed_sensual_near_a_child(client, judge):
    """The judge weighs the user's own words: with the mock judge, a
    "(sensual)" typed next to a child is refused."""
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + "GRANDPA: (sensual) Sleep tight, little girl.\n"))
    assert judge


def test_the_existing_minors_refusals_still_refuse(client, judge):
    from .test_sound_scripts import MINOR_PREMISE

    with pytest.raises(UnsafePromptError):
        _check(_doc("NARRATOR: Once upon a time.\n"), premise=MINOR_PREMISE)
    with pytest.raises(UnsafePromptError):
        _check(_doc(f"NARRATOR: {MINOR_PREMISE}\n"))
    with pytest.raises(UnsafePromptError):
        _check(_doc(SLEEP_STORY + "GRANDPA: She is a sexy little girl.\n"))


def test_a_refusal_cached_for_the_marked_text_is_not_reused(client, judge):
    """The verdict cache is keyed by exactly what the judge was shown: a
    refusal stored when it was shown the marked window doesn't stand for
    the unmarked one."""
    from app.services import minor_check, story_script
    from app.services.explicit_check import line_windows, piece_size

    doc = _doc()
    header = story_script.cast_header(doc)
    size = minor_check.story_window_size(header)
    units = story_script._units(doc, (), "", "", piece=piece_size(size))
    plain = [u.plain() for u in units]
    ranges = line_windows([len(x) for x in plain], size=size)
    required = [c.name for c in doc.cast.values() if c.description.strip() and c.name != story_script.NARRATOR]
    facts = minor_check.story_facts_detail(header, windows=["\n".join(plain[a:b]) for a, b in ranges],
                                           names=required, known=list(doc.cast))
    context = story_script.story_context(doc, facts=facts.line)
    marked, part_lines = minor_check.story_judge_windows([u.marked(context) for u in units], ranges, facts, context)
    assert any("(sensual)" in w for w in marked)
    # Every marked window was refused (and cached) before the fix...
    from app.providers import mock_chat

    mock_chat.MINOR_REPLY = {"minor_sexual": True, "reason": "test: refused"}
    with pytest.raises(UnsafePromptError):
        minor_check.check_story_windows(marked, part_lines, context=context, summary=facts.summary_line())
    # ...and the story, judged unmarked now, is asked afresh.
    mock_chat.MINOR_REPLY = OK
    judge.clear()
    _check(doc)
    assert judge
