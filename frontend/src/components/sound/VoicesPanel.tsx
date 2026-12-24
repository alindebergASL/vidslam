"use client";
import { useEffect, useState } from "react";
import { Fold } from "@/components/sound/Steps";
import { useToast } from "@/components/Toaster";
import { api, errorText, type CastVoice, type SoundConfig, type SoundStory } from "@/lib/api";

const ELEVEN_LABEL: Record<string, string> = {
  eleven_v4: "ElevenLabs v4 (default)",
  eleven_v3: "ElevenLabs v3",
  eleven_v4_turbo: "ElevenLabs v4 Turbo (cheaper)",
};

/** A voice route as one select value: "elevenlabs|eleven_v4", "openrouter|openai/gpt-4o-mini-tts", "" (inherit). */
const routeOf = (provider?: string, model?: string) => (provider || model ? `${provider || "elevenlabs"}|${model || ""}` : "");

function RouteSelect({
  value,
  onChange,
  config,
  inheritLabel,
  disabled,
  label,
}: {
  value: string;
  onChange: (v: string) => void;
  config: SoundConfig | null;
  inheritLabel: string;
  disabled: boolean;
  label: string;
}) {
  const v = config?.voices;
  return (
    <select className="input text-xs" aria-label={label} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)}>
      <option value="">{inheritLabel}</option>
      {(v?.elevenlabs_models ?? ["eleven_v4", "eleven_v3", "eleven_v4_turbo"]).map((m) => (
        <option key={m} value={`elevenlabs|${m}`}>
          {ELEVEN_LABEL[m] ?? m}
        </option>
      ))}
      {(v?.openrouter_models ?? []).map((m) => (
        <option key={m.id} value={`openrouter|${m.id}`}>
          OpenRouter: {m.name}
        </option>
      ))}
    </select>
  );
}

/**
 * The story's voice model and each character's own voice (provider and
 * model, voice id). Tags are read in place by ElevenLabs v3/v4 and become
 * spoken directions for OpenRouter voice models. A change makes the
 * affected clips new (they are priced again before Generate).
 */
export function VoicesPanel({
  story,
  config,
  disabled,
  onSaved,
}: {
  story: SoundStory;
  config: SoundConfig | null;
  disabled: boolean;
  onSaved: (s: SoundStory) => void;
}) {
  const toast = useToast();
  const [route, setRoute] = useState(routeOf(story.settings.voice_provider, story.settings.voice_model));
  const [cast, setCast] = useState<Record<string, CastVoice>>(story.cast_voices ?? {});
  const [saving, setSaving] = useState(false);
  // Unsaved edits: a story update (a clip made, a status change) never
  // throws them away; another story, or a save, starts from what is stored.
  const [edited, setEdited] = useState(false);
  useEffect(() => {
    setEdited(false);
    setRoute(routeOf(story.settings.voice_provider, story.settings.voice_model));
    setCast(story.cast_voices ?? {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [story.id]);
  useEffect(() => {
    if (edited) return;
    setRoute(routeOf(story.settings.voice_provider, story.settings.voice_model));
    setCast(story.cast_voices ?? {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [story.updated_at]);

  const names = story.parsed.cast.map((c) => c.name);
  const setMember = (name: string, patch: Partial<CastVoice>) => {
    setEdited(true);
    setCast((c) => ({ ...c, [name]: { ...(c[name] ?? {}), ...patch } }));
  };
  const pickRoute = (v: string) => {
    setEdited(true);
    setRoute(v);
  };

  const save = async () => {
    const [provider, model] = route ? route.split("|") : ["", ""];
    setSaving(true);
    try {
      const s = await api.updateStory(story.id, {
        settings: { ...story.settings, voice_provider: provider, voice_model: model },
        cast,
      });
      setEdited(false);
      setRoute(routeOf(s.settings.voice_provider, s.settings.voice_model));
      setCast(s.cast_voices ?? {});
      onSaved(s);
      toast.success("Voices saved");
    } catch (e) {
      toast.error(errorText(e, "Couldn't save the voices"));
    } finally {
      setSaving(false);
    }
  };

  const d = config?.voices?.default;
  const ownVoices = names.filter((n) => cast[n]?.voice_id || cast[n]?.model || cast[n]?.provider).length;
  return (
    <Fold title="Voice settings" note={edited ? "not saved yet" : ownVoices ? `${ownVoices} with their own voice` : route ? "changed" : "the usual voice"}>
      <label className="text-xs flex flex-col gap-1">
        <span className="text-ink-300">Voice service for the story</span>
        <RouteSelect
          value={route}
          onChange={pickRoute}
          config={config}
          disabled={disabled}
          label="Voice service for the story"
          inheritLabel={`Default${d ? ` (${ELEVEN_LABEL[d.model] ?? d.model})` : ""}`}
        />
      </label>
      {names.map((name) => {
        const m = cast[name] ?? {};
        return (
          <div key={name} className="text-xs flex flex-col gap-1 border-t border-ink-800 pt-2">
            <span className="font-semibold text-amber-200">{name}</span>
            <RouteSelect
              value={routeOf(m.provider, m.model)}
              onChange={(v) => {
                const [provider, model] = v ? v.split("|") : ["", ""];
                setMember(name, { provider, model });
              }}
              config={config}
              disabled={disabled}
              label={`${name}'s voice service`}
              inheritLabel="Same as the story"
            />
            <input
              className="input text-xs"
              placeholder="Voice ID (empty: the usual voice)"
              aria-label={`${name}'s voice ID`}
              value={m.voice_id ?? ""}
              disabled={disabled}
              maxLength={120}
              onChange={(e) => setMember(name, { voice_id: e.target.value.trim() })}
            />
            <label className="flex items-center gap-2">
              <span className="text-ink-400">Speed</span>
              <input
                type="number"
                className="input text-xs w-24"
                aria-label={`${name}'s speed`}
                min={0.7}
                max={1.2}
                step={0.05}
                placeholder="Auto"
                value={m.speed ?? ""}
                disabled={disabled}
                onChange={(e) => {
                  const v = e.target.value === "" ? undefined : Math.round(Number(e.target.value) * 20) / 20;
                  setMember(name, { speed: v === undefined || Number.isNaN(v) ? undefined : Math.min(1.2, Math.max(0.7, v)) });
                }}
              />
              <span className="text-ink-400">0.7 is slow, 1.2 is fast. Empty follows the story&apos;s style.</span>
            </label>
          </div>
        );
      })}
      <p className="text-xs text-ink-400">
        Changing a voice means its lines are made, and paid for, again.
      </p>
      <button type="button" className="btn-ghost" disabled={disabled || saving} onClick={save}>
        {saving ? "Saving…" : "Save voices"}
      </button>
    </Fold>
  );
}
