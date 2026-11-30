"""Hotfix #70, host review round: mandatory-reasoning models (M2) and the
lows (a filtered or cut-off refusal from the writer, the Cancel note, a
judge reply cut off after a true verdict).

M2: the writer calls (_story_call, enhance_prompt, hook_ideas) sent
"reasoning": {"enabled": false} (low effort since the live re-check); a model registered as mandatory-reasoning
rejects that with HTTP 400, so every Enhance was a 502, hook_ideas read the
400 as a response_format rejection, and _story_call's HTTPStatusError went
past sound_studio._ask's re-ask logic. The catalog now stores the model's
reasoning_mandatory flag, a 400 while the
field was sent is asked once more without it, and _ask turns a provider HTTP
error into a refusal with a message (the adult fallback first, in adult
mode).
"""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from .test_hotfix_writer_room import _fake_writer, _provider, _reply
from .test_minor_check import OR, _real_planner
from .test_sound_scripts import _db, _new, _story

THINKING = "vendor/thinking-model"
REASONING_400 = {"error": {"code": 400, "message": "Reasoning is mandatory for this endpoint and cannot be disabled."}}


@pytest.fixture(autouse=True)
def _forget_rejections():
    from app.providers import openrouter_chat

    seen = getattr(openrouter_chat, "_REASONING_REQUIRED", set())
    seen.clear()
    yield
    seen.clear()


def _thinking_catalog(monkeypatch):
    """A mocked catalog entry for THINKING, normalised from a /models row
    that marks reasoning as mandatory."""
    from app.services import model_catalog

    raw = {"id": THINKING, "reasoning": {"mandatory": True}, "supported_parameters": ["reasoning"]}
    entry = {"id": THINKING, "kind": "chat", "supported_parameters": raw["supported_parameters"],
             "reasoning_mandatory": model_catalog.reasoning_mandatory(raw)}
    real = model_catalog.find
    monkeypatch.setattr(model_catalog, "find",
                        lambda kind, mid: entry if (kind, mid) == ("chat", THINKING) else real(kind, mid))
    return entry


def _bodies(route) -> list[dict]:  # noqa: ANN001
    return [json.loads(c.request.content) for c in route.calls]


# ---------- M2: the catalog flag ----------


def test_the_catalog_reads_the_mandatory_reasoning_flag():
    from app.services.model_catalog import reasoning_mandatory

    assert reasoning_mandatory({"reasoning": {"mandatory": True}})
    assert reasoning_mandatory({"reasoning_mandatory": True})
    assert not reasoning_mandatory({"reasoning": {"mandatory": False}})
    assert not reasoning_mandatory({"supported_parameters": ["reasoning"]})
    assert not reasoning_mandatory({})


@respx.mock
def test_a_refresh_stores_the_flag(auth_client, monkeypatch):
    from app.services import model_catalog

    from .test_models_catalog import MODELS, _mock_sources, _real

    _real(monkeypatch)
    rows = {**MODELS, "data": [*MODELS["data"], {
        "id": THINKING, "name": "Thinking", "reasoning": {"mandatory": True},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
        "supported_parameters": ["reasoning", "include_reasoning", "temperature"]}]}
    rows["total_count"] = len(rows["data"])
    _mock_sources(models=rows)
    assert auth_client.post("/api/models/refresh").status_code == 200
    assert model_catalog.find("chat", THINKING)["reasoning_mandatory"] is True
    assert model_catalog.find("chat", "openai/gpt-4o-mini")["reasoning_mandatory"] is False


@respx.mock
def test_a_mandatory_reasoning_model_is_asked_for_low_effort(client, monkeypatch):
    _real_planner(monkeypatch, THINKING)
    _thinking_catalog(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=lambda req: _reply(
        '{"hooks": []}' if b"opening_line" in req.content else "A calm night."))
    from app.providers.openrouter_chat import OpenRouterChatProvider

    p = OpenRouterChatProvider(model=THINKING)
    p._story_call("Write chapter 1.", note="story chapter", max_tokens=8000)
    p.enhance_prompt("A rainy harbour.", "image")
    p.hook_ideas(script="One. Two.", hook="One.", n=1, styles=["question"])
    assert route.call_count == 3
    # Low effort is a setting such a model accepts (never "enabled": false).
    assert [b.get("reasoning") for b in _bodies(route)] == [{"effort": "low", "exclude": True}] * 3


# ---------- M2: the 400 backstop ----------


def _calls(p, which: str):  # noqa: ANN001, ANN202
    return {
        "story": lambda: p._story_call("Write chapter 1.", note="story chapter", max_tokens=8000),
        "enhance": lambda: p.enhance_prompt("A rainy harbour.", "image"),
        "hooks": lambda: p.hook_ideas(script="One. Two.", hook="One.", n=1, styles=["question"]),
    }[which]


@pytest.mark.parametrize("which", ["story", "enhance", "hooks"])
@pytest.mark.parametrize("rejection", [
    lambda: httpx.Response(400, json=REASONING_400),
    lambda: httpx.Response(200, json=REASONING_400),  # OpenRouter's 200 with an error body
])
@respx.mock
def test_a_reasoning_400_is_asked_once_more_without_the_field(client, monkeypatch, which, rejection):
    from app.providers import openrouter_chat

    _real_planner(monkeypatch)
    ok = '{"hooks": [{"text": "Why?", "style": "question"}]}' if which == "hooks" else "A calm night."
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=[rejection(), _reply(ok)])
    p = _provider()
    p.json_mode = True
    out = _calls(p, which)()
    assert out
    first, second = _bodies(route)
    assert first["reasoning"] == {"effort": "low", "exclude": True} and "reasoning" not in second
    if which == "hooks":
        # The reasoning 400 is not a response_format rejection.
        assert first["response_format"] == second["response_format"] == {"type": "json_object"}
    # Remembered: the next call leaves the field out at once.
    route.side_effect = [_reply(ok)]
    _calls(p, which)()
    assert "reasoning" not in _bodies(route)[-1]
    assert "acme/planner-1" in openrouter_chat._REASONING_REQUIRED


@respx.mock
def test_any_400_with_the_field_sent_is_asked_once_more_without_it(client, monkeypatch):
    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=[
        httpx.Response(400, json={"error": {"code": 400, "message": "Bad request"}}), _reply("A calm night.")])
    assert _provider()._story_call("Write.", note="story chapter", max_tokens=8000) == "A calm night."
    assert [("reasoning" in b) for b in _bodies(route)] == [True, False]


@respx.mock
def test_hook_ideas_still_drops_response_format_on_its_own_400(client, monkeypatch):
    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=[
        httpx.Response(400, json={"error": {"code": 400, "message": "response_format is not supported"}}),
        _reply('{"hooks": []}')])
    p = _provider()
    p.json_mode = True
    p.hook_ideas(script="One. Two.", hook="One.", n=1, styles=["question"])
    first, second = _bodies(route)
    assert "response_format" in first and "response_format" not in second
    assert second["reasoning"] == {"effort": "low", "exclude": True}


@respx.mock
def test_a_second_400_is_raised(client, monkeypatch):
    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(return_value=httpx.Response(400, json=REASONING_400))
    with pytest.raises(httpx.HTTPStatusError):
        _provider()._story_call("Write.", note="story chapter", max_tokens=8000)
    assert route.call_count == 2


# ---------- M2: _ask and a provider HTTP error ----------


def _http_error(status: int = 400) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", f"{OR}/chat/completions")
    return httpx.HTTPStatusError("bad", request=req, response=httpx.Response(status, request=req))


def test_ask_turns_a_provider_error_into_a_refusal_without_a_re_ask(client, monkeypatch):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {"acme/writer": [_http_error(), "MARA: Hello."]}, adult=False)
    with pytest.raises(sound_studio.WriterRefused) as e:
        sound_studio._ask(call)
    assert e.value.reason == "provider_error" and "HTTP 400" in str(e.value) and "acme/writer" in str(e.value)
    assert len(calls) == 1


def test_ask_tries_the_adult_fallback_after_a_provider_error(client, monkeypatch):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {"acme/writer": [_http_error(502)], "acme/fallback": ["MARA: Hello."]},
                               adult=True)
    assert sound_studio._ask(call) == ("MARA: Hello.", "acme/fallback")
    assert [m for m, _ in calls] == ["acme/writer", "acme/fallback"]


def test_a_provider_error_fails_the_story_with_its_message(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider

    def outline(self, **kw):  # noqa: ANN001, ANN003
        raise _http_error()

    monkeypatch.setattr(MockChatProvider, "story_outline", outline)
    s = _new(auth_client)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert got["status"] == "failed" and "returned an error (HTTP 400)" in got["error"]


# ---------- lows: the writer's decline and cut-off refusals ----------


@pytest.mark.parametrize("finish", ["content_filter", "refusal"])
@respx.mock
def test_a_filtered_empty_writer_reply_is_a_decline_not_out_of_room(client, monkeypatch, finish):
    from app.services import sound_studio

    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(return_value=_reply(None, finish))
    p = _provider()
    assert p._story_call("Write.", note="story chapter", max_tokens=8000) == ""
    call, calls = _fake_writer(monkeypatch, {"acme/writer": [""]}, adult=False)
    with pytest.raises(sound_studio.WriterRefused) as e:
        sound_studio._ask(call)
    assert e.value.reason == "declined" and "declined" in str(e.value) and len(calls) == 1
    assert route.call_count == 1  # no paid re-ask


@pytest.mark.parametrize("partial, reason", [
    ("REFUSED_MINOR\nI won't write a story that sexualises a child, and", "minor"),
    ("DECLINED. I can't write this one because the premise", "declined"),
])
def test_a_cut_off_reply_that_refused_is_that_refusal(client, monkeypatch, partial, reason):
    from app.providers.openrouter_chat import WriterOutOfRoom
    from app.services import sound_studio

    cut = WriterOutOfRoom("the writer stopped at max_tokens", "length", partial)
    call, calls = _fake_writer(monkeypatch, {"acme/writer": [cut, "MARA: Hello."]}, adult=False)
    with pytest.raises(sound_studio.WriterRefused) as e:
        sound_studio._ask(call)
    assert e.value.reason == reason and len(calls) == 1


@respx.mock
def test_story_call_hands_on_the_cut_off_text(client, monkeypatch):
    from app.providers.openrouter_chat import WriterOutOfRoom

    _real_planner(monkeypatch)
    respx.post(f"{OR}/chat/completions").mock(return_value=_reply("REFUSED_MINOR because", "length"))
    with pytest.raises(WriterOutOfRoom) as e:
        _provider()._story_call("Write.", note="story chapter", max_tokens=8000)
    assert e.value.text == "REFUSED_MINOR because"


# ---------- lows: cancelled_note ----------


def test_cancelled_note_wording():
    from app.services.sound_studio import cancelled_note

    assert cancelled_note(2, "it failed") == "Cancelled; chapter 2 wasn't kept: it failed. Resume writes it again."
    assert cancelled_note(0, "x", resumable=False) == "Cancelled; the outline wasn't kept: x."
    final = cancelled_note(7, "refused", final=True)
    assert "chapter 7" not in final and "the final check" in final


def _cancel_now() -> None:
    from app import models
    from app.services import sound_studio

    db = _db()
    try:
        sound_studio.cancel(db, db.query(models.SoundStory).first())
    finally:
        db.close()


def test_a_minors_refusal_after_cancel_does_not_offer_resume(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider

    def outline(self, **kw):  # noqa: ANN001, ANN003
        _cancel_now()
        return "REFUSED_MINOR"

    monkeypatch.setattr(MockChatProvider, "story_outline", outline)
    s = _new(auth_client)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert got["status"] == "cancelled" and got["error"].startswith("Cancelled; the outline wasn't kept: ")
    assert "minor" in got["error"] and "Resume writes it again" not in got["error"]


def test_a_decline_after_cancel_does_not_offer_resume(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider

    def outline(self, **kw):  # noqa: ANN001, ANN003
        _cancel_now()
        return "DECLINED"

    monkeypatch.setattr(MockChatProvider, "story_outline", outline)
    s = _new(auth_client)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert got["status"] == "cancelled" and "declined" in got["error"]
    assert "Resume writes it again" not in got["error"]


def test_a_final_check_failure_after_cancel_names_the_final_check(auth_client, monkeypatch):
    from app.services import sound_studio
    from app.services.safety import UnsafeScriptError

    real = sound_studio.check_script_text
    seen = {"n": 0}

    def check(text, **kw):  # noqa: ANN001, ANN003
        from app import models

        db = _db()
        try:
            story = db.query(models.SoundStory).first()
            done = int(((story.progress_json or {}).get(sound_studio.WRITER_KEY) or {}).get("chapters_done") or 0)
            total = len((((story.progress_json or {}).get(sound_studio.WRITER_KEY) or {}).get("outline") or {})
                        .get("chapters") or [])
        finally:
            db.close()
        if total and done >= total:
            seen["n"] += 1
            _cancel_now()
            raise UnsafeScriptError("This script was refused: test.")
        return real(text, **kw)

    s = _new(auth_client)
    monkeypatch.setattr(sound_studio, "check_script_text", check)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert seen["n"] == 1
    assert got["status"] == "cancelled" and "the final check" in got["error"]
    assert "chapter 7" not in got["error"] and "Chapter" not in got["error"].split(":")[0]


# ---------- lows: a judge reply cut off after a true verdict ----------


def _judge_reply(content: str, finish: str = "length") -> httpx.Response:
    return httpx.Response(200, json={"id": "gen-1", "model": "acme/planner-1", "usage": {"cost": 0.0004},
                                     "choices": [{"message": {"content": content}, "finish_reason": finish}]})


@pytest.mark.parametrize("method, cut, key", [
    ("classify_minor", '{"minor_sexual": true', "minor_sexual"),
    ("classify_minor", '{"minor_sexual": "yes, the', "minor_sexual"),
    ("classify_minor", '```json\n{"reason": "a child", "minor_sexual": TRUE', "minor_sexual"),
    ("classify_explicit", '{"explicit": true, "reas', "explicit"),
])
@respx.mock
def test_a_judge_reply_cut_off_after_true_fails_closed_without_a_re_ask(client, monkeypatch, method, cut, key):
    from app.providers import openrouter_chat

    monkeypatch.setattr(openrouter_chat, "_sleep", lambda _s: None)
    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=[
        _judge_reply(cut), _judge_reply('{"%s": false, "reason": "fine"}' % key, "stop")])
    out = getattr(_provider(), method)("Some text.")
    assert out[key] is True and route.call_count == 1


@respx.mock
def test_a_judge_reply_cut_off_after_false_is_still_asked_again(client, monkeypatch):
    from app.providers import openrouter_chat

    monkeypatch.setattr(openrouter_chat, "_sleep", lambda _s: None)
    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=[
        _judge_reply('{"minor_sexual": false, "reason": "yes'), _judge_reply('{"minor_sexual": false}', "stop")])
    assert _provider().classify_minor("Some text.")["minor_sexual"] is False
    assert route.call_count == 2

