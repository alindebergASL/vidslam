"""After #70's live re-check: the writer calls ask for low reasoning effort,
not reasoning switched off (a live writer with reasoning off refused an
innocent bedtime outline as REFUSED_MINOR, three times out of three), and
the writer is told to keep a child's bedtime scene's sound cues plain and
cosy (a story judge read locks, zips and a lamp going off with an adult in
the room as grooming)."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from .test_adult_features_off import _reset
from .test_hotfix_writer_room import _provider, _reply
from .test_minor_check import OR, _real_planner


def _writer_that_refuses_with_reasoning_off(req: httpx.Request) -> httpx.Response:
    body = json.loads(req.content)
    if body.get("reasoning") == {"enabled": False}:
        return _reply("REFUSED_MINOR")
    if body.get("reasoning") == {"effort": "low", "exclude": True}:
        if b"opening_line" in req.content:
            return _reply('{"hooks": []}')
        return _reply("NARRATOR: Ellie and Grandpa watch the brightest star.")
    return _reply("DECLINED")


@respx.mock
def test_the_writer_calls_ask_for_low_effort_and_the_bedtime_outline_is_written(client, monkeypatch):
    from app.services.sound_studio import writer_refusal

    _real_planner(monkeypatch)
    route = respx.post(f"{OR}/chat/completions").mock(side_effect=_writer_that_refuses_with_reasoning_off)
    p = _provider()
    out = p._story_call("Plan: a 7-year-old and her grandpa stargazing, then tucked into bed.",
                        note="story outline", max_tokens=4000)
    assert "brightest star" in out and writer_refusal(out) is None
    assert p.enhance_prompt("A rainy harbour.", "image")
    p.hook_ideas(script="One. Two.", hook="One.", n=1, styles=["question"])
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert [b.get("reasoning") for b in bodies] == [{"effort": "low", "exclude": True}] * 3
    assert all(b.get("reasoning") != {"enabled": False} for b in bodies)


@pytest.mark.parametrize("clean", [False, True])
def test_the_writer_is_told_to_keep_a_childs_bedtime_cues_plain(client, monkeypatch, clean):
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
    assert "child at bedtime" in system
    for word in ("deadbolts", "zips", "doors left ajar", "undressing sounds", "lamp going off"):
        assert word in system
    assert "nightlight glowing" in system
