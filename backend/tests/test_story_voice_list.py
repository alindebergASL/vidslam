"""The voices a story's character can be given (GET /api/sound/voices): the
page's list to choose from, in place of an empty voice id box."""
from __future__ import annotations

import httpx
import pytest
import respx

from .test_models_catalog import _real
from .test_sound_story_round8 import _adult_mode

VOICES = {"voices": [
    {"voice_id": "v2", "name": "Rosa", "preview_url": "https://x.test/rosa.mp3",
     "labels": {"gender": "female", "age": "middle_aged", "accent": "british"}},
    {"voice_id": "v1", "name": "Adam", "labels": {"gender": "male"}},
    {"voice_id": "v3", "name": "Little Tim", "labels": {"age": "child"}},
    {"voice_id": "../bad", "name": "Bad id"},
]}


@pytest.fixture()
def eleven(auth_client, monkeypatch):
    from app.config import get_settings

    _real(monkeypatch)
    monkeypatch.setattr(get_settings(), "elevenlabs_api_key", "k")
    monkeypatch.setattr(get_settings(), "elevenlabs_default_voice_id", "v2")
    _adult_mode(monkeypatch, mode=False)
    url = f"{get_settings().elevenlabs_base_url.rstrip('/')}/voices"
    with respx.mock(assert_all_called=False) as router:
        yield auth_client, router.get(url), monkeypatch


def test_the_list_has_names_samples_and_what_they_sound_like(eleven):
    c, route, _ = eleven
    route.mock(return_value=httpx.Response(200, json=VOICES))
    r = c.get("/api/sound/voices")
    assert r.status_code == 200, r.text
    assert r.json() == {"usual": "Rosa", "usual_ok": True, "voices": [
        {"voice_id": "v1", "name": "Adam", "preview_url": "", "about": "male"},
        {"voice_id": "v2", "name": "Rosa", "preview_url": "https://x.test/rosa.mp3",
         "about": "female, middle aged, british"}]}  # no child's voice: saving it is refused


def test_a_clean_deployment_lists_what_it_accepts(eleven):
    c, route, monkeypatch = eleven
    route.mock(return_value=httpx.Response(200, json=VOICES))
    _adult_mode(monkeypatch, features=False)
    assert [v["name"] for v in c.get("/api/sound/voices").json()["voices"]] == ["Adam", "Little Tim", "Rosa"]


def test_a_list_that_cannot_be_read_says_so(eleven):
    c, route, _ = eleven
    route.mock(return_value=httpx.Response(500, text="secret-ish provider text"))
    r = c.get("/api/sound/voices")
    assert r.status_code == 502 and "try again" in r.json()["detail"] and "secret" not in r.text
    assert c.get("/api/sound/voices?provider=nope").status_code == 422
    assert c.get("/api/sound/voices?provider=openrouter").status_code == 422  # no model


class _Service:
    """A voice service whose usual voice is `usual`."""

    def __init__(self, usual: str) -> None:
        self.usual = usual

    def list_voices(self) -> list[dict]:
        return [{"voice_id": "kid-1", "name": "Little Tim"}, {"voice_id": "ann", "name": "Ann"}]

    def resolve_voice(self, voice_id: str) -> str:
        return voice_id or self.usual


def _service(monkeypatch, tts) -> None:  # noqa: ANN001
    from app.providers import registry

    monkeypatch.setattr(registry, "get_tts_for", lambda provider="", model="", voice="": tts)


def test_a_childs_voice_is_not_used_as_the_usual_one(auth_client, monkeypatch):
    """Host review of PR 118: a character with no voice chosen skipped the check."""
    from app.services import sound_clips
    from app.services.safety import UnsafeScriptError

    _adult_mode(monkeypatch, mode=False)
    _service(monkeypatch, _Service("kid-1"))
    got = auth_client.get("/api/sound/voices").json()
    assert got["usual"] == "" and got["usual_ok"] is False and [v["name"] for v in got["voices"]] == ["Ann"]
    with pytest.raises(UnsafeScriptError, match="MARA has no voice chosen.*pick an adult voice"):
        sound_clips.check_voices(["MARA"], {}, {})
    with pytest.raises(UnsafeScriptError):  # one character's choice doesn't cover the other
        sound_clips.check_voices(["MARA", "TOM"], {"MARA": {"voice_id": "ann"}}, {})
    sound_clips.check_voices(["MARA"], {"MARA": {"voice_id": "ann"}}, {})


def test_other_usual_voices_work_as_before(auth_client, monkeypatch):
    from app.services import sound_clips

    _adult_mode(monkeypatch, mode=False)
    for usual in ("ann", "not-listed", ""):
        _service(monkeypatch, _Service(usual))
        assert auth_client.get("/api/sound/voices").json()["usual_ok"] is True
        sound_clips.check_voices(["MARA"], {}, {})

    class _Down(_Service):
        def list_voices(self) -> list[dict]:
            raise httpx.ConnectError("down")

    _service(monkeypatch, _Down("ann"))
    sound_clips.check_voices(["MARA"], {}, {})
    with pytest.raises(sound_clips.VoiceListUnavailable):
        sound_clips.check_voices(["MARA"], {"MARA": {"voice_id": "ann"}}, {})


def test_a_clean_deployment_keeps_its_usual_voice(auth_client, monkeypatch):
    from app.services import sound_clips

    _adult_mode(monkeypatch, features=False)
    _service(monkeypatch, _Service("kid-1"))
    assert auth_client.get("/api/sound/voices").json()["usual"] == "Little Tim"
    sound_clips.check_voices(["MARA"], {}, {})


def test_it_needs_a_sign_in(client):
    assert client.get("/api/sound/voices").status_code == 401
