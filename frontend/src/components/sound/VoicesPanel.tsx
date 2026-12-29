"use client";
import { useEffect, useState } from "react";
import { Fold } from "@/components/sound/Steps";
import { useToast } from "@/components/Toaster";
import { VoiceSampleButton } from "@/components/VoiceSampleButton";
import { api, errorText, type CastVoice, type SoundConfig, type SoundStory, type StoryVoice } from "@/lib/api";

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

/** What a route's voices belong to: ElevenLabs' models share theirs, an OpenRouter model has its own. */
const serviceOf = (route: string) => (route.startsWith("openrouter|") ? route : "elevenlabs");

// One read of a service's voices per page load, shared by the characters.
type VoiceList = Awaited<ReturnType<typeof api.soundVoices>>;
const voiceLists = new Map<string, Promise<VoiceList>>();
function voiceList(route: string) {
  const service = serviceOf(route);
  let got = voiceLists.get(service);
  if (!got) {
    const [provider, model] = service.split("|");
    got = api.soundVoices(provider, model);
    voiceLists.set(service, got);
    // A failed read is asked for again next time.
    got.catch(() => voiceLists.delete(service));
  }
  return got;
}

/** A character's voice: its name, a free sample, and the list to choose from. */
function VoiceChoice({
  name,
  route,
  value,
  disabled,
  onChange,
}: {
  name: string;
  route: string;
  value: string;
  disabled: boolean;
  onChange: (id: string) => void;
}) {
  const [list, setList] = useState<VoiceList | null>(null);
  const [error, setError] = useState("");
  const [tries, setTries] = useState(0);
  const [open, setOpen] = useState(false);
  const [find, setFind] = useState("");
  const [typed, setTyped] = useState("");
  const service = serviceOf(route);
  useEffect(() => setList(null), [service]); // never another service's voices
  useEffect(() => {
    let on = true;
    setError("");
    voiceList(route).then(
      (l) => on && setList(l),
      (e) => on && setError(errorText(e, "Couldn't load the voices")),
    );
    return () => {
      on = false;
    };
  }, [route, tries]);

  const usual: StoryVoice = {
    voice_id: "",
    name: list?.usual ? `The usual voice (${list.usual})` : "The usual voice",
    preview_url: list?.voices.find((v) => v.name === list.usual)?.preview_url ?? "",
    about: "",
  };
  // The app refuses this service's usual voice: one has to be chosen.
  const mustChoose = list?.usual_ok === false;
  const now = value ? list?.voices.find((v) => v.voice_id === value) : usual;
  const words = find.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const shown = [...(mustChoose ? [] : [usual]), ...(list?.voices ?? [])].filter((v) =>
    words.every((w) => `${v.name} ${v.about}`.toLowerCase().includes(w)),
  );
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-2">
        {mustChoose && !value ? (
          <span className="flex-1 min-w-0 text-amber-200">Choose a voice</span>
        ) : (
          <span className="flex-1 min-w-0 truncate text-ink-100">{now?.name ?? `Voice ${value.slice(0, 8)}…`}</span>
        )}
        <VoiceSampleButton url={now?.preview_url} name={now?.name} />
        <button
          type="button"
          className="btn-ghost text-xs"
          aria-expanded={open}
          aria-label={open ? `Close ${name}'s voices` : `Choose ${name}'s voice`}
          disabled={disabled}
          onClick={() => {
            if (!open && error) setTries((n) => n + 1); // the last read failed: ask again
            setOpen(!open);
          }}
        >
          {open ? "Close" : "Choose…"}
        </button>
      </div>
      {open && !disabled && (
        <>
          {error ? (
            <p className="text-amber-200">
              {error}{" "}
              <button type="button" className="underline" onClick={() => setTries((n) => n + 1)}>
                Try again
              </button>
            </p>
          ) : !list ? (
            <p className="text-ink-400">Loading the voices…</p>
          ) : (
            <>
              {list.voices.length > 8 && (
                <input
                  className="input text-xs"
                  type="search"
                  placeholder="Find a voice: name, female, british…"
                  aria-label={`Find a voice for ${name}`}
                  value={find}
                  onChange={(e) => setFind(e.target.value)}
                />
              )}
              <ul className="max-h-64 overflow-y-auto rounded-md border border-ink-700 divide-y divide-ink-800" aria-label={`Voices for ${name}`}>
                {shown.map((v) => (
                  <li key={v.voice_id || "usual"} className="flex items-center gap-2 px-2 py-1.5">
                    <VoiceSampleButton url={v.preview_url} name={v.name} />
                    <span className="flex-1 min-w-0">
                      <span className="block truncate text-ink-100">{v.name}</span>
                      {v.about && <span className="block truncate text-ink-400">{v.about}</span>}
                    </span>
                    {v.voice_id === value ? (
                      <span className="chip text-xs py-0.5 chip-active">In use</span>
                    ) : (
                      <button
                        type="button"
                        className="btn-ghost text-xs"
                        aria-label={`Use ${v.name} for ${name}`}
                        onClick={() => {
                          onChange(v.voice_id);
                          setOpen(false);
                        }}
                      >
                        Use
                      </button>
                    )}
                  </li>
                ))}
                {!shown.length && <li className="px-2 py-1.5 text-ink-400">No voice matches.</li>}
              </ul>
              {list.voices.length > 0 && !list.voices.some((v) => v.preview_url) && (
                <p className="text-ink-400">This service has no free samples. Make a preview to hear a voice.</p>
              )}
            </>
          )}
          <form
            className="flex items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (!typed) return;
              onChange(typed);
              setTyped("");
              setOpen(false);
            }}
          >
            <input
              className="input text-xs flex-1 min-w-0"
              placeholder="Or paste a voice ID"
              aria-label={`A voice ID for ${name}`}
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              value={typed}
              maxLength={64}
              onChange={(e) => setTyped(e.target.value.trim())}
            />
            <button type="submit" className="btn-ghost text-xs" disabled={!typed}>
              Use
            </button>
          </form>
          {typed && list && !list.voices.some((v) => v.voice_id === typed) && service === "elevenlabs" && (
            <p className="text-ink-400">
              Not in the list above. Add the voice to your voices at ElevenLabs first, or it may be refused when you
              save.{" "}
              <button
                type="button"
                className="underline"
                onClick={() => {
                  voiceLists.delete(service);
                  setTries((n) => n + 1);
                }}
              >
                Refresh the list
              </button>
            </p>
          )}
        </>
      )}
    </div>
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
    if (serviceOf(v) !== serviceOf(route)) {
      // Characters that follow the story change service with it.
      setCast((c) =>
        Object.fromEntries(
          Object.entries(c).map(([n, m]) => [n, m.provider || m.model ? m : { ...m, voice_id: "" }]),
        ),
      );
    }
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
                // A voice belongs to its service: another service's doesn't know it.
                const moved = serviceOf(v || route) !== serviceOf(routeOf(m.provider, m.model) || route);
                setMember(name, moved ? { provider, model, voice_id: "" } : { provider, model });
              }}
              config={config}
              disabled={disabled}
              label={`${name}'s voice service`}
              inheritLabel="Same as the story"
            />
            <VoiceChoice
              // Another service has other voices: the list starts again.
              key={routeOf(m.provider, m.model) || route}
              name={name}
              route={routeOf(m.provider, m.model) || route}
              value={m.voice_id ?? ""}
              disabled={disabled}
              onChange={(id) => setMember(name, { voice_id: id })}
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
        ▶ plays a voice&apos;s free sample. Changing a voice means its lines are made, and paid for, again.
      </p>
      <button type="button" className="btn-ghost" disabled={disabled || saving} onClick={save}>
        {saving ? "Saving…" : "Save voices"}
      </button>
    </Fold>
  );
}
