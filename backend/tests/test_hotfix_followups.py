"""Follow-ups from the #67, #68 and #70 reviews.

- The writer's _ask: an error body with no completion (often HTTP 200,
  also after the reasoning retry) and a request that never reached the
  provider are provider errors (PROVIDER_ERROR, the adult fallback in
  adult mode), not a generic "Writing stopped".
- A sync Enhance that fails at the provider is a 502 with a message, not a
  bare 500.
- An empty custom scene description buys no picture (Remove clears the
  placeholder to "").
"""
from __future__ import annotations

import httpx
import pytest

from .conftest import make_png_bytes
from .test_ambient_ui_fixes import _scene
from .test_hotfix_writer_room import _fake_writer
from .test_sound_scripts import _new, _story, _written


def _reply_error():
    from app.providers.openrouter_chat import ProviderReplyError

    return ProviderReplyError("OpenRouter returned no choices: Provider returned error")


def _no_connection() -> httpx.ConnectError:
    return httpx.ConnectError("connection refused", request=httpx.Request("POST", "https://x.test/chat/completions"))


# ---------- the writer: an error body, no connection ----------


@pytest.mark.parametrize("make, what", [(_reply_error, "an error reply"), (_no_connection, "no reply (timeout or no connection)")])
def test_ask_turns_an_error_body_or_no_connection_into_a_provider_error(client, monkeypatch, make, what):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {"acme/writer": [make(), "MARA: Hello."]}, adult=False)
    with pytest.raises(sound_studio.WriterRefused) as e:
        sound_studio._ask(call)
    assert e.value.reason == "provider_error" and f"({what})" in str(e.value) and "acme/writer" in str(e.value)
    assert len(calls) == 1


@pytest.mark.parametrize("make", [_reply_error, _no_connection])
def test_ask_tries_the_adult_fallback_after_an_error_body_or_no_connection(client, monkeypatch, make):
    from app.services import sound_studio

    call, calls = _fake_writer(monkeypatch, {"acme/writer": [make()], "acme/fallback": ["MARA: Hello."]},
                               adult=True)
    assert sound_studio._ask(call) == ("MARA: Hello.", "acme/fallback")
    assert [m for m, _ in calls] == ["acme/writer", "acme/fallback"]


def test_an_error_body_fails_the_story_with_the_provider_message(auth_client, monkeypatch):
    from app.providers.mock_chat import MockChatProvider

    def outline(self, **kw):  # noqa: ANN001, ANN003
        raise _reply_error()

    monkeypatch.setattr(MockChatProvider, "story_outline", outline)
    s = _new(auth_client)
    assert auth_client.post(f"/api/sound/stories/{s['id']}/write").status_code == 202
    got = _story(auth_client, s["id"])
    assert got["status"] == "failed" and "returned an error (an error reply)" in got["error"], got["error"]
    assert "Writing stopped" not in got["error"]


# ---------- a sync Enhance that fails at the provider ----------


@pytest.mark.parametrize("make", [_reply_error, _no_connection])
def test_a_sync_enhance_provider_failure_is_a_502_and_saves_nothing(auth_client, monkeypatch, make):
    from app.providers.mock_chat import MockChatProvider

    got = _written(auth_client)
    text = got["script_text"]
    a = text.index("# Chapter 2")
    b = text.index("\n", a + 200)

    def fail(self, *a, **kw):  # noqa: ANN001, ANN002, ANN003
        raise make()

    monkeypatch.setattr(MockChatProvider, "enhance_prompt", fail)
    r = auth_client.post(f"/api/sound/stories/{got['id']}/enhance",
                         json={"action": "sleep", "scope": "selection", "start": a, "end": b, "text": text[a:b],
                               "script_version": got["script_version"]})
    assert r.status_code == 502, r.text
    assert "Your text is unchanged" in r.json()["detail"]
    after = _story(auth_client, got["id"])
    assert after["script_text"] == text and after["script_version"] == got["script_version"]


# ---------- #67: an empty custom description ----------


def test_an_empty_custom_description_buys_no_picture(auth_client):
    sid = _scene(auth_client, scene_preset="custom", scene_prompt="the scene in the given image")
    r = auth_client.post(f"/api/ambient/{sid}/picture",
                         files={"file": ("pic.png", make_png_bytes((1920, 1080), (30, 160, 60)), "image/png")})
    assert r.status_code == 200, r.text
    assert auth_client.request("DELETE", f"/api/ambient/{sid}/picture").status_code in (200, 204)
    assert auth_client.get(f"/api/ambient/{sid}").json()["config"]["scene_prompt"] == ""
    r = auth_client.post(f"/api/ambient/{sid}/picture/generate")
    assert r.status_code == 422 and "Describe the scene" in r.json()["detail"], r.text


def test_a_described_custom_scene_still_buys_a_picture(auth_client):
    sid = _scene(auth_client, scene_preset="custom", scene_prompt="a quiet harbour at dusk")
    assert auth_client.post(f"/api/ambient/{sid}/picture/generate").status_code in (200, 202)
