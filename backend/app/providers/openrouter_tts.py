"""Voiceover through OpenRouter audio models.

Two documented OpenRouter paths (docs/guides/overview/multimodal/tts and
…/audio):
  * Speech models (output modality "speech": gpt-4o-mini-tts, Gemini TTS,
    HeyGen Voice, Voxtral, …) — POST /audio/speech
      {model, input, voice, response_format: "mp3"|"pcm", instructions?}
    → raw audio bytes (Content-Type audio/mpeg or audio/pcm).
  * Chat audio models (output modality "audio": openai/gpt-audio,
    gpt-audio-mini) — POST /chat/completions with
      modalities ["text","audio"], audio {voice, format}, stream: true
    → base64 chunks at choices[0].delta.audio.data.

Raw PCM is 16-bit mono 24 kHz (OpenRouter's cookbook for Gemini; OpenAI
pcm16 is the same) and gets wrapped in a WAV header so ffmpeg can read it.
"""
from __future__ import annotations

import base64
import difflib
import io
import json
import re
import wave

import httpx

from ..config import get_settings
from ..services import provider_keys
from .base import ProviderHTTPError, TTSProvider

PCM_RATE = 24000


class SpokenMismatch(RuntimeError):
    """A chat audio model's transcript isn't the story line it was asked to
    read (a spoken refusal or a reply instead of the line): the audio is
    paid for but not the line, so it is never kept as a take."""


_TAG_RE = re.compile(r"\[[^\]]*\]")
_WORD_RE = re.compile(r"[^\W_]+", re.U)
# How alike the words read and the words sent must be (difflib ratio over
# the words: numbers read out, a dropped "and" or a contraction pass; a
# different sentence does not).
TRANSCRIPT_MATCH = 0.6


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(_TAG_RE.sub(" ", text or "").lower())


def transcript_matches(text: str, transcript: str) -> bool:
    """Whether a transcript reads as `text` (tags and punctuation aside)."""
    want, got = _words(text), _words(transcript)
    if not want:
        return True
    if not got:
        return False
    return difflib.SequenceMatcher(None, want, got, autojunk=False).ratio() >= TRANSCRIPT_MATCH


def pcm16_to_wav(pcm: bytes, rate: int = PCM_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def with_tag_instructions(text: str, settings: dict) -> tuple[str, dict]:
    """These models have no audio tags: the voice tags in `text` ([whispers],
    [short pause]...; services/story_script.VOICE_TAGS) become the request's
    spoken `instructions` and leave the text, which would otherwise be read
    out. Other bracketed text is left alone, and text without a tag is
    returned exactly as given. A tag this deployment doesn't allow (an adult
    one on a clean deployment) is removed, never turned into a direction. A
    line that is only a tag ("[sighs]") is sent as NONVERBAL_TEXT with the
    direction. Used on story markup only (settings story_markup). Returns
    (text, settings)."""
    from ..services.story_script import (
        NONVERBAL_TEXT,
        allowed_tags,
        has_tags,
        split_tags,
        tags_to_instructions,
    )

    if not has_tags(text):
        return text, settings
    tags, plain = split_tags(text, allowed=allowed_tags())
    out = dict(settings)
    said = tags_to_instructions(tags)
    if said:
        out["instructions"] = f"{settings['instructions'].rstrip()} {said}" if settings.get("instructions") else said
    return plain or NONVERBAL_TEXT, out


CHAT_AUDIO_SYSTEM = "Read the user's text aloud exactly as written, warmly and naturally. Do not add anything."


def chat_audio_system(instructions: str = "") -> str:
    """The chat-audio model's system message when a story line's tags were
    turned into directions: the read-it-verbatim guard, with the directions
    after it (never instead of it)."""
    said = " ".join((instructions or "").split())
    return f"{CHAT_AUDIO_SYSTEM} {said}" if said else CHAT_AUDIO_SYSTEM


def _rate(model: str, settings: dict) -> float:
    """USD per 1,000 characters: a story voice's per-model rate; any other
    caller's the flat COST_TTS_PER_1K_CHARS, as it always was."""
    from ..services.story_script import is_story

    s = get_settings()
    return s.tts_rate(model) if is_story(settings) else float(s.cost_tts_per_1k_chars)


class OpenRouterTTSProvider(TTSProvider):
    def __init__(self, *, model: str, voice: str = "", api_key: str | None = None,
                 chat_audio: bool | None = None, voices: list[str] | None = None) -> None:
        self.api_key = api_key or provider_keys.resolve("openrouter")
        if not self.api_key:
            raise RuntimeError("OPENROUTER_API_KEY missing for OpenRouter TTS")
        self.model = model
        self.voice = voice
        self.voices = voices or []
        # gpt-audio family speaks through chat completions; everything else
        # through the speech endpoint.
        self.chat_audio = ("gpt-audio" in model) if chat_audio is None else chat_audio

    @property
    def _base(self) -> str:
        return get_settings().openrouter_base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        s = get_settings()
        return {
            "Authorization": f"Bearer {self.api_key}",
            "HTTP-Referer": s.openrouter_site_url,
            "X-Title": s.openrouter_app_title,
            "Content-Type": "application/json",
        }

    def list_voices(self) -> list[dict]:
        names = self.voices or ["alloy", "echo", "fable", "onyx", "nova", "shimmer"]
        return [{"voice_id": v, "name": v, "preview_url": ""} for v in names]

    def _voice_for(self, voice_id: str) -> str:
        # Per-avatar ElevenLabs ids mean nothing to other providers; only use
        # a voice the model lists (or the configured one).
        if voice_id and (not self.voices or voice_id in self.voices):
            return voice_id
        return self.voice or (self.voices[0] if self.voices else "alloy")

    def resolve_voice(self, voice_id: str) -> str:
        """The voice a request for `voice_id` is really read with (an empty
        or unlisted id falls back to the configured voice)."""
        return self._voice_for(" ".join(str(voice_id or "").split()))

    def synthesize(self, *, text: str, voice_id: str, settings: dict | None = None) -> bytes:
        from ..services.story_script import is_story

        voice = self._voice_for(voice_id)
        extra = settings or {}
        # Story markup only (settings story_markup): any other caller's text
        # and instructions are sent exactly as before.
        # A story line always gets the read-it-verbatim guard first, with its
        # instructions (the caller's and its tags') after it, never instead.
        story = is_story(extra)
        if story:
            text, extra = with_tag_instructions(text, extra)
        if self.chat_audio:
            return self._chat_audio(text, voice, extra, guard=story)
        return self._speech(text, voice, extra)

    def _speech(self, text: str, voice: str, extra: dict) -> bytes:
        body = {"model": self.model, "input": text, "voice": voice, "response_format": "mp3"}
        if extra.get("instructions"):
            body["instructions"] = extra["instructions"]
        with httpx.Client(timeout=180.0) as client:
            r = client.post(f"{self._base}/audio/speech", headers=self._headers(), json=body)
            if r.status_code == 400 and "pcm" in r.text.lower():
                # Some providers (Gemini TTS, HeyGen Voice) only return PCM.
                body["response_format"] = "pcm"
                r = client.post(f"{self._base}/audio/speech", headers=self._headers(), json=body)
            if r.status_code >= 400:
                raise ProviderHTTPError(f"tts {r.status_code}: {r.text[:300]}", status_code=r.status_code,
                                        body=r.text[:2000], provider="OpenRouter")
            ctype = r.headers.get("content-type", "")
            data = r.content
        from ..services import spend

        spend.record_openrouter("tts", self.model, cost=None,
                                generation_id=r.headers.get("x-generation-id", ""),
                                estimate=len(text) / 1000 * _rate(self.model, extra),
                                note=f"{len(text)} chars")
        if "pcm" in ctype or body["response_format"] == "pcm" and "mpeg" not in ctype:
            return pcm16_to_wav(data)
        return data

    def _chat_audio(self, text: str, voice: str, extra: dict, *, guard: bool = False) -> bytes:
        """`guard` (story markup): the read-it-verbatim guard goes first and
        the instructions after it (chat_audio_system); otherwise the caller's
        instructions, or the guard alone, as they always were."""
        system = (chat_audio_system(extra.get("instructions") or "") if guard
                  else extra.get("instructions") or CHAT_AUDIO_SYSTEM)
        body = {
            "model": self.model,
            "modalities": ["text", "audio"],
            "audio": {"voice": voice, "format": "pcm16"},
            "stream": True,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": text},
            ],
        }
        chunks: list[bytes] = []
        said: list[str] = []
        heard = False
        usage: dict = {}
        with httpx.Client(timeout=300.0) as client:
            with client.stream("POST", f"{self._base}/chat/completions",
                               headers=self._headers(), json=body) as r:
                if r.status_code >= 400:
                    raw = r.read()
                    raise ProviderHTTPError(f"chat audio {r.status_code}: {raw[:300]!r}", status_code=r.status_code,
                                            body=raw[:2000].decode("utf-8", "replace"), provider="OpenRouter")
                for line in r.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        evt = json.loads(payload)
                    except ValueError:
                        continue
                    if evt.get("usage"):
                        usage = {"usage": evt["usage"], "id": evt.get("id")}
                    usage.setdefault("id", evt.get("id"))
                    for ch in evt.get("choices") or []:
                        audio = (ch.get("delta") or {}).get("audio") or {}
                        if audio.get("data"):
                            chunks.append(base64.b64decode(audio["data"]))
                        if isinstance(audio.get("transcript"), str):
                            heard = True
                            said.append(audio["transcript"])
        if not chunks:
            raise RuntimeError("chat audio stream returned no audio")
        from ..services import spend

        spend.record_openrouter("tts", self.model, cost=spend.usage_cost(usage),
                                generation_id=str(usage.get("id") or ""),
                                estimate=len(text) / 1000 * _rate(self.model, extra),
                                note=f"{len(text)} chars")
        transcript = "".join(said)
        if guard and heard and not transcript_matches(text, transcript):
            # A story line read as something else: paid (recorded above),
            # never a take (sound_clips flags the clip, without this audio).
            raise SpokenMismatch("The voice didn't read the line as written.")
        return pcm16_to_wav(b"".join(chunks))
