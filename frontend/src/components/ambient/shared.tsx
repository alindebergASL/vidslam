"use client";
import clsx from "clsx";
import type { ReactNode } from "react";
import { api } from "@/lib/api";
import type {
  AmbientConfig,
  AmbientPresets,
  AmbientScene,
  Corner,
  LoopPlan,
  ModelChoice,
  PhotoRewrite,
  ScenePreset,
  SeamTreatment,
} from "@/lib/api";

/** "3600" → "1h", "5400" → "1h 30m", "600" → "10m", "20" → "20s". */
export function fmtDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h && m) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (h) return `${h}h`;
  if (m && sec) return `${m}m ${String(sec).padStart(2, "0")}s`;
  if (m) return `${m}m`;
  return `${sec}s`;
}

/** "about $4.50" ("nothing" when free): a rate-card or ledger amount in USD. */
export function aboutUsd(n: number | null | undefined): string {
  return !n || n < 0.005 ? "nothing" : `about $${n.toFixed(2)}`;
}

/** The loop clips that are already made, and about what they cost. */
export function loopAtStakeText(scene: AmbientScene): string {
  const stake = scene.loop_at_stake;
  if (!stake) return "";
  const what = stake.partial ? "the clips already made for this loop" : "the loop you already made";
  return `${what} (${stake.cost >= 0.005 ? `about $${stake.cost.toFixed(2)} to make` : "it cost nothing to make"})`;
}

/**
 * Run an action that may discard loop clips that are already made, asking
 * first. `discards`: the page already knows it does (a new picture, a
 * setting that needs a new clip). Otherwise the server decides: it refuses
 * (409) and we ask then. `fn(true)` tells the server to go ahead. Resolves
 * to null when the user says no.
 */
export async function askBeforeDiscard<T>(
  scene: AmbientScene,
  discards: boolean,
  action: string,
  fn: (discardLoop: boolean) => Promise<T>
): Promise<T | null> {
  const after = "You will need to make the loop again. Continue?";
  if (discards && scene.loop_at_stake) {
    return window.confirm(`${action} discards ${loopAtStakeText(scene)}. ${after}`) ? fn(true) : null;
  }
  try {
    return await fn(false);
  } catch (e: any) {
    const refused = /^409: (This would discard .*?) Confirm to go ahead/.exec(String(e?.message || ""));
    if (!refused) throw e;
    return window.confirm(`${refused[1]} ${after}`) ? fn(true) : null;
  }
}

export function sceneStatusLabel(s: AmbientScene): string {
  if (s.status === "generating") {
    return s.loop_status === "completed" ? "Making the video…" : "Making the loop…";
  }
  if (s.status === "completed") return "Finished";
  if (s.status === "planned") return "Loop ready";
  if (s.status === "failed") return "Failed";
  if (s.status === "cancelled") return "Cancelled";
  return "Draft";
}

export function statusTone(s: AmbientScene): string {
  if (s.status === "completed") return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
  if (s.status === "failed") return "bg-red-500/20 text-red-300 border-red-500/40";
  if (s.status === "generating") return "bg-amber-500/20 text-amber-300 border-amber-500/40";
  if (s.status === "planned") return "bg-iris/20 text-iris-soft border-iris/40";
  return "bg-ink-700 text-ink-200 border-ink-600";
}

export function presetFor(presets: ScenePreset[] | null, id: string): ScenePreset | undefined {
  return presets?.find((p) => p.id === id);
}

const FALLBACK_PALETTE: [string, string] = ["#1b1e2d", "#7c5cff"];

/**
 * Gradient "scene art" used wherever a scene has no thumbnail yet. Two
 * layered radial washes from the preset palette, breathing very slowly —
 * the same barely-there motion the finished loops have. Pass `still` to
 * freeze it (dense grids, reduced-motion contexts).
 */
export function SceneArt({
  palette,
  emoji,
  className,
  still = false,
  image,
  children,
}: {
  palette?: [string, string];
  emoji?: string;
  className?: string;
  still?: boolean;
  /** Generated preset preview (absolute URL). Replaces the gradient art. */
  image?: string | null;
  children?: ReactNode;
}) {
  const [a, b] = palette || FALLBACK_PALETTE;
  if (image) {
    return (
      <div className={clsx("relative overflow-hidden bg-ink-900", className)} aria-hidden>
        <img
          src={image}
          alt=""
          className={clsx("absolute inset-0 w-full h-full object-cover", !still && "animate-breathe motion-reduce:animate-none")}
        />
        {children}
      </div>
    );
  }
  return (
    <div className={clsx("relative overflow-hidden bg-ink-900", className)} aria-hidden>
      <div
        className={clsx("absolute inset-[-8%]", !still && "animate-breathe motion-reduce:animate-none")}
        style={{
          background: [
            `radial-gradient(70% 60% at 22% 18%, ${b}cc, transparent 62%)`,
            `radial-gradient(60% 55% at 80% 85%, ${b}66, transparent 60%)`,
            `linear-gradient(150deg, ${a} 0%, #05060b 100%)`,
          ].join(","),
        }}
      />
      {/* Horizon haze: a faint band that reads as atmosphere, not texture. */}
      <div
        className="absolute inset-x-0 bottom-0 h-1/2"
        style={{ background: "linear-gradient(to top, rgba(5,6,11,0.55), transparent)" }}
      />
      {emoji && (
        <div className="absolute inset-0 flex items-center justify-center text-4xl md:text-5xl drop-shadow-[0_6px_24px_rgba(0,0,0,0.6)] select-none">
          {emoji}
        </div>
      )}
      {children}
    </div>
  );
}

/** Pill-row chooser used for loop/total/aspect/mood choices. */
export function ChipRow<T extends string | number>({
  options,
  value,
  onChange,
  label,
  render,
  className,
}: {
  options: T[];
  value: T;
  onChange: (v: T) => void;
  label: string;
  render?: (v: T) => ReactNode;
  className?: string;
}) {
  return (
    <div role="group" aria-label={label} className={clsx("flex flex-wrap gap-2", className)}>
      {options.map((o) => (
        <button
          key={String(o)}
          type="button"
          onClick={() => onChange(o)}
          aria-pressed={value === o}
          className={clsx("chip", value === o && "chip-active")}
        >
          {render ? render(o) : String(o)}
        </button>
      ))}
    </div>
  );
}

/** 27 → "27 seconds", 1.5 → "1.5 seconds". */
export const secondsText = (n: number) => `${Number(n.toFixed(1))} second${Number(n.toFixed(1)) === 1 ? "" : "s"}`;

/** 3600 → "1 hour", 5400 → "1 hour 30 minutes", 81 → "1 minute 21 seconds". */
export function durationText(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  const part = (n: number, unit: string) => (n ? `${n} ${unit}${n === 1 ? "" : "s"}` : "");
  return (
    [part(Math.floor(s / 3600), "hour"), part(Math.floor((s % 3600) / 60), "minute"), part(s % 60, "second")]
      .filter(Boolean)
      .join(" ") || "0 seconds"
  );
}

/** "27 seconds of video, played 134 times = 1 hour". */
export function loopSentence(plan: LoopPlan, total: number): string {
  const unit = secondsText(plan.unit_seconds);
  const k = plan.variants ?? 1;
  if (k > 1) {
    return (plan.repeat_every_seconds ?? 0) > plan.unit_seconds
      ? `${k} clips of ${unit}, played in turn for ${durationText(total)}`
      : `${k} clips of ${unit}, each repeated for about ${durationText(total / k)} = ${durationText(total)}`;
  }
  const times = plan.repeats === 1 ? "once" : `${plan.repeats} times`;
  return `${unit} of video, played ${times} = ${durationText(total)}`;
}

/** "16:9 wide": the shapes a scene can have, as New project names them. */
export const shapeText = (aspect: string) =>
  ({ "16:9": "16:9 wide", "9:16": "9:16 upright", "1:1": "1:1 square" } as Record<string, string>)[aspect] ?? aspect;

/** How the loop's join reads, for a badge: label, tone and a sentence. Null
 *  when there's nothing measured to say (not measured yet; a slow-moving picture). */
export function seamVerdictView(
  t: SeamTreatment | null | undefined
): { label: string; tone: "good" | "warn" | "bad"; title: string } | null {
  if (!t || t.basis !== "measured" || !t.verdict) return null;
  const smoothed = t.blend_seconds > 0;
  const over = `smoothed over ${secondsText(t.blend_seconds)}`;
  const size = `(${t.ratio ?? "?"} times the usual change from one frame to the next)`;
  if (t.loop_point) {
    const how =
      t.verdict === "seamless" ? "repeats smoothly" : `${t.verdict === "slight_jump" ? "jumps slightly" : "still jumps"} ${size}`;
    return {
      label: t.verdict === "seamless" ? "Repeats smoothly" : t.verdict === "slight_jump" ? "Slight jump" : "Loop jumps",
      tone: t.verdict === "seamless" ? "good" : t.covers ? "warn" : "bad",
      title: `The video repeats the part of the clip that fits best; it ${how}${smoothed ? `, ${over}` : ""}.`,
    };
  }
  if (t.verdict === "seamless") {
    return {
      label: "Repeats smoothly",
      tone: "good",
      title: `The end and the start meet smoothly${smoothed ? `; they are still ${over}, to be safe` : ""}.`,
    };
  }
  if (t.verdict === "slight_jump") {
    return {
      label: smoothed ? "Slight jump, smoothed" : "Slight jump",
      tone: "warn",
      title: `The clip jumps slightly where it starts again ${size}${smoothed ? `; the full video has it ${over}` : ""}.`,
    };
  }
  if (t.verdict === "snap") {
    return {
      label: "Loop jumps at the end",
      tone: "bad",
      title: "The clip jumps to its last frame at the very end; smoothing that would show two pictures at once.",
    };
  }
  return {
    label: t.covers ? "Jump, smoothed" : "Loop jumps",
    tone: t.covers ? "warn" : "bad",
    title: `The clip jumps visibly where it starts again ${size}; ${smoothed ? `being ${over} won't hide it` : "nothing smooths it"}.`,
  };
}

/** The blend the render will use at the join for these settings (the
 *  backend's seam_treatment rule, so an unsaved form shows the real value).
 *  A seamless join takes min(setting, 0.5): a shorter setting is the
 *  person's explicit choice and wins (0 = no blend stays 0). */
export function seamBlendFor(cfg: AmbientConfig, treatment: SeamTreatment | null | undefined): number {
  if (cfg.source === "image_drift") return 0;
  const user = Math.max(0, cfg.crossfade_seconds || 0);
  if (!treatment || treatment.basis !== "measured" || !treatment.verdict || cfg.seam_mode === "blend") return user;
  // A found loop stretch: sized from its join (and the room either side), as the server says.
  if (treatment.loop_point) return treatment.blend_seconds;
  if (treatment.verdict === "seamless") return Math.min(user, 0.5);
  if (treatment.verdict === "slight_jump") return Math.max(user, 1.5);
  return Math.max(user, 2.0);
}

/** One line under the smoothing slider: what the full video will actually do. */
export function seamBlendHint(cfg: AmbientConfig, treatment: SeamTreatment | null | undefined): string {
  if (cfg.source === "image_drift") return "Not needed: a slow-moving picture already repeats smoothly.";
  const blend = seamBlendFor(cfg, treatment);
  const does = blend > 0 ? `smooths it over ${secondsText(blend)}` : "doesn't smooth it";
  const measured = treatment?.basis === "measured" && treatment.verdict;
  if (!measured) {
    return cfg.seam_mode === "blend"
      ? `The full video ${does}.`
      : `The full video ${does}, until the loop is made and checked; a loop that jumps gets longer smoothing.`;
  }
  const what =
    treatment!.verdict === "seamless"
      ? "repeats smoothly"
      : treatment!.verdict === "slight_jump"
        ? "jumps slightly"
        : treatment!.verdict === "snap"
          ? "jumps at the very end"
          : "jumps visibly";
  if (treatment!.loop_point) {
    return cfg.seam_mode === "blend"
      ? `The full video repeats the best part of the clip and ${does}, as you set it (or as far as the clip allows).`
      : `The best part of the clip ${what}; the full video ${does}.`;
  }
  if (cfg.seam_mode === "blend") return `The loop ${what}; the full video ${does}, as you set it.`;
  return blend === cfg.crossfade_seconds
    ? `The loop ${what}; the full video ${does}.`
    : `The loop ${what}, so the full video ${does} (not ${secondsText(cfg.crossfade_seconds)}).`;
}

const SEAM_TONE = {
  good: "border-emerald-500/40 bg-emerald-500/10 text-emerald-200",
  warn: "border-amber-500/40 bg-amber-500/10 text-amber-200",
  bad: "border-red-500/40 bg-red-500/10 text-red-200",
} as const;

/** The measured seam verdict as a small badge (nothing before a reading). */
export function SeamBadge({ treatment, className }: { treatment: SeamTreatment | null | undefined; className?: string }) {
  const v = seamVerdictView(treatment);
  if (!v) return null;
  return (
    <span
      className={clsx("inline-flex items-center rounded-full border px-2 py-0.5 text-xs", SEAM_TONE[v.tone], className)}
      title={v.title}
    >
      {v.label}
    </span>
  );
}

/** Plan notes that start with this are for Technical details; every other
 *  note is a warning or a limit and stays in view (services.ambient.HOW_NOTE). */
const HOW_NOTE = "How it's made: ";

/**
 * What the scene does, from the server's plan: "27 seconds of video, played
 * 134 times = 1 hour", with any warnings. How the loop is put together sits
 * in a closed Technical details. Shown in the builder (live, from the cost
 * estimate) and on the scene page (compact: the sentence only; detailsOnly:
 * everything but the sentence).
 */
export function PlanSummary({
  plan,
  total,
  compact = false,
  detailsOnly = false,
  treatment,
}: {
  plan: LoopPlan | null | undefined;
  total: number;
  compact?: boolean;
  detailsOnly?: boolean;
  /** The scene's seam treatment: once the join is measured, its verdict replaces the planned one. */
  treatment?: SeamTreatment | null;
}) {
  if (!plan) {
    return <div className="h-12 skeleton" aria-hidden />;
  }
  const drift = plan.strategy === "drift";
  const measured = seamVerdictView(treatment);
  const k = plan.variants ?? 1;
  const inView = plan.notes.filter((n) => !n.startsWith(HOW_NOTE));
  const how = [
    `${drift ? "Slow-moving picture" : plan.segments.length > 1 ? "Clips" : "Clip"}: ${plan.segments
      .map((s) => `${s} s`)
      .join(" + ")}${k > 1 ? `, for each of ${k} variations` : ""}.`,
    drift
      ? "It ends exactly where it starts, so there is nothing to smooth."
      : measured
        ? measured.title
        : plan.seam_crossfade > 0
          ? `Where the loop starts again it is smoothed over ${secondsText(plan.seam_crossfade)}, until the clip is made and checked.`
          : "Nothing smooths the place where the loop starts again.",
    ...(drift
      ? []
      : [
          `This video model makes clips of up to ${plan.max_clip_seconds} seconds${plan.caps_known ? "" : " (assumed)"}.`,
        ]),
    `Pictures and clips to make: up to ${plan.provider_calls}.`,
    ...plan.notes.filter((n) => n.startsWith(HOW_NOTE)).map((n) => n.slice(HOW_NOTE.length)),
  ];
  return (
    <div className="space-y-2">
      {!detailsOnly && (
        <>
          <p className="text-sm text-ink-100">{loopSentence(plan, total)}</p>
          {k > 1 && (
            <p className="text-xs text-ink-300">
              {plan.variant_labels?.length ? `${plan.variant_labels.join(" → ")}. ` : ""}
              {plan.repeat_every_seconds && plan.repeat_every_seconds > plan.unit_seconds
                ? `The picture repeats every ${durationText(plan.repeat_every_seconds)}.`
                : ""}
            </p>
          )}
        </>
      )}
      {!compact && inView.length > 0 && (
        <ul className="text-xs text-ink-300 space-y-1">
          {inView.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
      {!compact && (
        <details className="text-xs text-ink-400">
          <summary className="w-fit cursor-pointer text-ink-300 hover:text-ink-100 pointer-coarse:py-3">
            Technical details
          </summary>
          <ul className="mt-1.5 space-y-1">
            {how.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/** Absolute URL for a preset's cached preview, if it has one. */
export function previewSrc(preset?: ScenePreset | null): string | null {
  if (!preset?.preview_url) return null;
  return api.presetPreviewUrl(preset.preview_url);
}

export const MUSIC_LENGTHS: { secs: number; label: string }[] = [
  { secs: 0, label: "Auto (about 1 min)" },
  { secs: 180, label: "3 min" },
  { secs: 600, label: "10 min" },
  { secs: 1200, label: "20 min" },
];

// ---------- Look, light & weather, nature sound (shared by new + scene pages) ----------

type CfgSetter = <K extends keyof AmbientConfig>(k: K, v: AmbientConfig[K]) => void;

const FALLBACK_LOOKS = [
  { id: "photoreal", label: "Photoreal" }, { id: "cinematic", label: "Cinematic film" },
  { id: "painterly", label: "Painterly" }, { id: "watercolor", label: "Watercolor" },
  { id: "anime", label: "Hand-drawn anime" }, { id: "claymation", label: "Claymation" },
  { id: "dreamy", label: "Dreamy" },
];

function strengthLabel(v: number): string {
  return v < 0.34 ? "Subtle" : v <= 0.67 ? "Balanced" : "Strong";
}

/** Art style (realistic → stylized), its strength, and light/weather. */
export function LookControls({
  cfg,
  set,
  presets,
  idPrefix = "look",
  hideLook = false,
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  presets: AmbientPresets | null;
  idPrefix?: string;
  /** The scene's own picture sets the look (ownPictureVideo): show light and weather only. */
  hideLook?: boolean;
}) {
  const looks = presets?.looks?.length ? presets.looks : FALLBACK_LOOKS;
  const times = presets?.times_of_day ?? [];
  const weathers = presets?.weathers ?? [];
  return (
    <div className="space-y-3">
      {hideLook ? (
        <p className="text-xs text-ink-400">Your picture sets the look. Time of day and weather still guide the motion.</p>
      ) : (
      <div>
        <div className="label">Look</div>
        <ChipRow
          label="Look"
          options={looks.map((l) => l.id as AmbientConfig["look"])}
          value={cfg.look}
          onChange={(v) => set("look", v)}
          render={(id) => looks.find((l) => l.id === id)?.label ?? id}
          className="text-xs"
        />
        {cfg.look !== "photoreal" && (
          <>
            <label className="label mt-3" htmlFor={`${idPrefix}-strength`}>
              Style strength · {strengthLabel(cfg.look_strength)}
            </label>
            <input
              id={`${idPrefix}-strength`}
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={cfg.look_strength}
              onChange={(e) => set("look_strength", Number(e.target.value))}
              className="w-full accent-iris"
              aria-valuetext={strengthLabel(cfg.look_strength)}
            />
            <div className="flex justify-between text-xs text-ink-400">
              <span>Mostly realistic</span>
              <span>Fully stylized</span>
            </div>
          </>
        )}
      </div>
      )}
      {times.length > 0 && cfg.variety === "day_night" ? (
        <div>
          <div className="label">Time of day</div>
          <p className="text-xs text-ink-400">Set by Day to night (Less repetition, below).</p>
        </div>
      ) : times.length > 0 && (
        <div>
          <div className="label">Time of day</div>
          <ChipRow
            label="Time of day"
            options={times.map((t) => t.id)}
            value={cfg.time_of_day}
            onChange={(v) => set("time_of_day", v)}
            render={(id) => times.find((t) => t.id === id)?.label ?? id}
            className="text-xs"
          />
        </div>
      )}
      {weathers.length > 0 && (
        <div>
          <div className="label">Weather</div>
          <ChipRow
            label="Weather"
            options={weathers.map((w) => w.id)}
            value={cfg.weather}
            onChange={(v) => set("weather", v)}
            render={(id) => weathers.find((w) => w.id === id)?.label ?? id}
            className="text-xs"
          />
        </div>
      )}
    </div>
  );
}

const VARIETY: { id: AmbientConfig["variety"]; label: string; desc: string }[] = [
  { id: "none", label: "One loop", desc: "The same loop, repeated for the whole video." },
  {
    id: "takes",
    label: "Mix of takes",
    desc: "Several clips of the scene, played in turn, so the picture repeats far less often.",
  },
  {
    id: "day_night",
    label: "Day to night",
    desc: "The same place as the light changes, from day into night, slowly fading from one to the next.",
  },
];

/** Less repetition: one loop, several takes, or day → night. */
export function VarietyControls({
  cfg,
  set,
  labels,
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  labels?: string[];
}) {
  // Takes need a video model; a drift scene is one still.
  const options = VARIETY.filter((v) => v.id !== "takes" || cfg.source === "video");
  const current = VARIETY.find((v) => v.id === cfg.variety) ?? VARIETY[0];
  return (
    <div>
      <div className="label">Less repetition</div>
      <ChipRow
        label="Less repetition"
        options={options.map((v) => v.id)}
        value={cfg.variety}
        onChange={(v) => set("variety", v)}
        render={(id) => VARIETY.find((v) => v.id === id)?.label ?? id}
        className="text-xs"
      />
      <p className="text-xs text-ink-400 mt-2">{current.desc}</p>
      {cfg.variety !== "none" && (
        <div className="mt-3">
          <div className="label">Variations</div>
          <ChipRow
            label="Number of variations"
            options={[2, 3, 4, 5]}
            value={cfg.variations}
            onChange={(v) => set("variations", v)}
            className="text-xs"
          />
          <p className="text-xs text-ink-400 mt-2">
            {labels?.length ? `${labels.join(" → ")}. ` : ""}
            Each variation is a loop of its own, so you pay for {cfg.variations} loops. Making the full video
            is still free.
          </p>
        </div>
      )}
    </div>
  );
}

const CORNERS: { id: Corner; label: string }[] = [
  { id: "top_left", label: "Top left" },
  { id: "top_right", label: "Top right" },
  { id: "bottom_left", label: "Bottom left" },
  { id: "bottom_right", label: "Bottom right" },
];

/** Title, watermark and timer drawn over the full video. */
export function OverlayControls({
  cfg,
  set,
  idPrefix = "overlay",
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  idPrefix?: string;
}) {
  return (
    <div className="space-y-3">
      <div>
        <label className="label" htmlFor={`${idPrefix}-title`}>
          Title
        </label>
        <input
          id={`${idPrefix}-title`}
          className="input w-full"
          maxLength={120}
          placeholder="For example: Rainy forest · 1 hour"
          value={cfg.overlay_title}
          onChange={(e) => set("overlay_title", e.target.value)}
        />
        {cfg.overlay_title.trim() && (
          <>
            <label className="label mt-2" htmlFor={`${idPrefix}-title-secs`}>
              Shown for the first {cfg.title_seconds} seconds
            </label>
            <input
              id={`${idPrefix}-title-secs`}
              type="range"
              min={2}
              max={30}
              step={1}
              value={cfg.title_seconds}
              onChange={(e) => set("title_seconds", Number(e.target.value))}
              className="w-full accent-iris"
            />
          </>
        )}
      </div>
      <div>
        <label className="label" htmlFor={`${idPrefix}-wm`}>
          Watermark
        </label>
        <input
          id={`${idPrefix}-wm`}
          className="input w-full"
          maxLength={60}
          placeholder="For example: @yourchannel"
          value={cfg.watermark}
          onChange={(e) => set("watermark", e.target.value)}
        />
        {cfg.watermark.trim() && (
          <ChipRow
            label="Watermark position"
            options={CORNERS.map((c) => c.id)}
            value={cfg.watermark_position}
            onChange={(v) => set("watermark_position", v)}
            render={(id) => CORNERS.find((c) => c.id === id)?.label ?? id}
            className="text-xs mt-2"
          />
        )}
      </div>
      <div>
        <div className="label">Timer</div>
        <ChipRow
          label="Timer"
          options={["none", "countdown", "elapsed"] as AmbientConfig["timer"][]}
          value={cfg.timer}
          onChange={(v) => set("timer", v)}
          render={(v) => (v === "none" ? "None" : v === "countdown" ? "Time left" : "Time played")}
          className="text-xs"
        />
        {cfg.timer !== "none" && (
          <>
            <ChipRow
              label="Timer position"
              options={CORNERS.map((c) => c.id)}
              value={cfg.timer_position}
              onChange={(v) => set("timer_position", v)}
              render={(id) => CORNERS.find((c) => c.id === id)?.label ?? id}
              className="text-xs mt-2"
            />
            <p className="text-xs text-ink-400 mt-2">
              The clock changes every second, so making the full video takes several minutes longer for each hour.
              Still free.
            </p>
          </>
        )}
      </div>
      <p className="text-xs text-ink-400">All of these are free. You can change them later by making the full video again, also free.</p>
    </div>
  );
}

/** Status of each variation's clip on the scene page. */
export function VariantStrip({ scene }: { scene: AmbientScene }) {
  const labels = scene.plan.variant_labels ?? [];
  if (labels.length < 2 || !scene.loop_shot) return null;
  const shots = [scene.loop_shot, ...(scene.variant_shots ?? [])];
  // The first clip's status reads "completed" only once every variation is done.
  const done = (i: number) => (i === 0 ? !!shots[0]?.clip_path : shots[i]?.status === "completed");
  return (
    <ul className="flex flex-wrap gap-1.5 text-xs" aria-label="Variations">
      {labels.map((label, i) => (
        <li
          key={label}
          className={clsx(
            "rounded-full border px-2 py-0.5",
            done(i)
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200"
              : shots[i]?.status === "failed"
              ? "border-red-500/40 bg-red-500/10 text-red-200"
              : "border-ink-600 text-ink-300"
          )}
        >
          {done(i) ? "✓ " : ""}
          {label}
        </li>
      ))}
    </ul>
  );
}

/** Nature sound (rain, waves, fire…), separate from the music. */
export function SoundControls({
  cfg,
  set,
  presets,
  idPrefix = "sound",
  children,
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  presets: AmbientPresets | null;
  idPrefix?: string;
  /** Shown under the sound settings (e.g. a "save, then generate" hint). */
  children?: ReactNode;
}) {
  const sounds = presets?.sounds ?? [];
  const options = ["none", "auto", ...sounds.map((s) => s.id)];
  const label = (id: string) =>
    id === "none" ? "Off" : id === "auto" ? "Match the scene" : sounds.find((s) => s.id === id)?.label ?? id;
  return (
    <div>
      <div className="label">Nature sound</div>
      <ChipRow
        label="Nature sound"
        options={options}
        value={cfg.sound}
        onChange={(v) => set("sound", v)}
        render={label}
        className="text-xs"
      />
      {cfg.sound !== "none" && (
        <>
          <label className="label mt-3" htmlFor={`${idPrefix}-volume`}>
            Sound volume · {Math.round(cfg.sound_volume * 100)}%
          </label>
          <input
            id={`${idPrefix}-volume`}
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={cfg.sound_volume}
            onChange={(e) => set("sound_volume", Number(e.target.value))}
            className="w-full accent-iris"
          />
          <p className="text-xs text-ink-400 mt-1">
            Plays under the music, or on its own when the music is set to &ldquo;No music&rdquo;.
          </p>
          <label className="label mt-3" htmlFor={`${idPrefix}-prompt`}>
            Describe the sound <span className="text-ink-400 normal-case tracking-normal">(optional)</span>
          </label>
          <textarea
            id={`${idPrefix}-prompt`}
            className="input min-h-[60px] text-xs"
            maxLength={500}
            value={cfg.sound_prompt}
            placeholder={
              sounds.find((s) => s.id === cfg.sound)?.prompt ||
              (cfg.sound === "auto" ? "Matches the scene and weather, for example gentle rain on leaves" : "")
            }
            onChange={(e) => set("sound_prompt", e.target.value)}
          />
          {cfg.sound === "auto" && !cfg.sound_prompt.trim() && presets && !autoSoundMatches(cfg, presets) && (
            <p className="text-xs text-amber-300 mt-1">
              &ldquo;Match the scene&rdquo; has nothing to match here: pick a sound or describe one.
            </p>
          )}
        </>
      )}
      {children}
    </div>
  );
}

/** SHA-1 of a string's UTF-8 bytes, hex. Synchronous (crypto.subtle is
 *  async and missing outside secure contexts), for matching the backend's
 *  rewrite fingerprint while rendering. */
function sha1Hex(text: string): string {
  const bytes = new TextEncoder().encode(text);
  const len = bytes.length;
  const words = new Uint32Array((((len + 8) >> 6) + 1) * 16);
  for (let i = 0; i < len; i++) words[i >> 2] |= bytes[i] << (24 - (i % 4) * 8);
  words[len >> 2] |= 0x80 << (24 - (len % 4) * 8);
  words[words.length - 1] = len * 8; // strings here are far below 512 MB
  let [h0, h1, h2, h3, h4] = [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0];
  const w = new Uint32Array(80);
  const rotl = (x: number, n: number) => (x << n) | (x >>> (32 - n));
  for (let off = 0; off < words.length; off += 16) {
    for (let t = 0; t < 16; t++) w[t] = words[off + t];
    for (let t = 16; t < 80; t++) w[t] = rotl(w[t - 3] ^ w[t - 8] ^ w[t - 14] ^ w[t - 16], 1);
    let [a, b, c, d, e] = [h0, h1, h2, h3, h4];
    for (let t = 0; t < 80; t++) {
      const [f, k] =
        t < 20 ? [(b & c) | (~b & d), 0x5a827999]
        : t < 40 ? [b ^ c ^ d, 0x6ed9eba1]
        : t < 60 ? [(b & c) | (b & d) | (c & d), 0x8f1bbcdc]
        : [b ^ c ^ d, 0xca62c1d6];
      const tmp = (rotl(a, 5) + f + e + k + w[t]) >>> 0;
      e = d;
      d = c;
      c = rotl(b, 30) >>> 0;
      b = a;
      a = tmp;
    }
    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
  }
  return [h0, h1, h2, h3, h4].map((h) => h.toString(16).padStart(8, "0")).join("");
}

/** services.ambient._text_fingerprint: which text a stored rewrite was made from. */
export function textFingerprint(text: string): string {
  return sha1Hex(text.trim()).slice(0, 16);
}

const OWN_PICTURE = ["upload", "studio", "asset"];

/** A video scene built from a picture the user brought, with no stills of
 *  its own to make (services.ambient.own_picture_video): its preset, look and
 *  Picture model don't reach the clip. */
/** Whether "Match the scene" finds a sound (services.ambient.resolve_sound_prompt). */
export function autoSoundMatches(cfg: AmbientConfig, presets: AmbientPresets): boolean {
  return !!(presets.auto_sound_by_weather?.[cfg.weather] || presets.auto_sound_by_scene?.[cfg.scene_preset]);
}

export function ownPictureVideo(cfg: AmbientConfig): boolean {
  return cfg.source === "video" && OWN_PICTURE.includes(cfg.picture_origin) && cfg.variety !== "day_night";
}

/** Whether a photo rewrite is made for this config (services.ambient.ensure_photo_rewrite). */
export function rewriteApplies(cfg: AmbientConfig): boolean {
  return (
    cfg.look === "photoreal" && cfg.rewrite_prompt && !!cfg.scene_prompt.trim() && !OWN_PICTURE.includes(cfg.picture_origin)
  );
}

/** The stored rewrite when it was made from exactly this text (services.ambient.active_rewrite). */
export function activeRewrite(cfg: AmbientConfig): PhotoRewrite | null {
  const rw = cfg.photo;
  if (!rewriteApplies(cfg) || !rw || !rw.scene.trim() || rw.source !== textFingerprint(cfg.scene_prompt)) return null;
  return rw;
}

/** "Rewrite it as a real photograph" for a typed description (photoreal only),
 *  and, on a saved scene, what the image model actually receives. */
export function PhotoRewriteControl({
  cfg,
  set,
  idPrefix = "rewrite",
  saved,
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  idPrefix?: string;
  /** The saved scene's config: shows what the picture model reads while it matches. */
  saved?: AmbientConfig;
}) {
  // A picture you brought (not a generated preview) sets the scene; the text only describes motion.
  const ownPicture = OWN_PICTURE.includes(cfg.picture_origin);
  if (cfg.look !== "photoreal" || !cfg.scene_prompt.trim() || ownPicture) return null;
  // Only a saved rewrite of exactly this text is what the picture model reads:
  // one kept from older text (say, saved under another look) waits for a new one.
  const rw = saved ? activeRewrite({ ...cfg, photo: saved.photo }) : null;
  const current = !!saved && saved.rewrite_prompt && !!rw;
  const chosenLight = cfg.time_of_day !== "any" || cfg.weather !== "any";
  const showResult = !!saved;
  return (
    <div className="mt-2 space-y-1.5">
      <label className="flex items-start gap-2 text-xs text-ink-200" htmlFor={`${idPrefix}-on`}>
        <input
          id={`${idPrefix}-on`}
          type="checkbox"
          className="accent-iris mt-0.5"
          checked={cfg.rewrite_prompt}
          onChange={(e) => set("rewrite_prompt", e.target.checked)}
        />
        <span>
          Rewrite it as a real photograph before the picture is made (recommended). Words like
          &ldquo;magical&rdquo;, &ldquo;8k&rdquo; or &ldquo;turquoise&rdquo; make pictures look AI-made; your text is kept as typed.
        </span>
      </label>
      {showResult && current && rw && (
        <p className="text-xs text-ink-400 border-l-2 border-ink-700 pl-2">
          <span className="text-ink-300">What the picture is made from:</span> {rw.scene}{" "}
          {chosenLight ? "(light from your time of day and weather)" : rw.light} {rw.camera}
        </p>
      )}
      {showResult && !current && cfg.rewrite_prompt && (
        <p className="text-xs text-ink-400">The rewrite is made when you save.</p>
      )}
    </div>
  );
}

/** A catalog model, as the model dropdowns list it. */
export type ModelOption = { id: string; name: string };

/** "about $0.13 per picture", "free"; "" when the rate card doesn't say. */
function priceTag(c: ModelChoice | undefined, unit: string): string {
  if (!c || c.est_cost == null) return "";
  return c.est_cost < 0.0005 ? "free" : `about $${c.est_cost.toFixed(c.est_cost < 0.1 ? 3 : 2)} ${unit}`;
}

function choiceLabel(c: ModelChoice, unit: string): string {
  const tags = [c.recommended && "recommended", c.experimental && "still being tested"].filter(Boolean).join(", ");
  return [tags ? `${c.label} (${tags})` : c.label, priceTag(c, unit)].filter(Boolean).join(" · ");
}

function others(list: ModelOption[], curated: ModelChoice[]): ModelOption[] {
  return list.filter((m) => !curated.some((c) => c.id === m.id));
}

/** Picture (still) model and video model for a scene: a few suggested
 *  choices with notes first, then every other model in the catalog. */
export function ModelControls({
  cfg,
  set,
  presets,
  imageModels,
  videoModels,
  idPrefix = "models",
  hideStill = false,
}: {
  cfg: AmbientConfig;
  set: CfgSetter;
  presets: AmbientPresets | null;
  imageModels: ModelOption[];
  videoModels: ModelOption[];
  idPrefix?: string;
  /** The scene makes no pictures (ownPictureVideo): leave the Picture model out. */
  hideStill?: boolean;
}) {
  const stills = presets?.still_models ?? [];
  const videos = presets?.video_models ?? [];
  const drift = cfg.source === "image_drift";
  // Older Still + drift scenes kept their image model in model_override; a
  // video model left there from before the switch is ignored for stills
  // (services.ambient.still_model_chain), so don't show it as the Picture model.
  const legacyIsVideo =
    !!cfg.model_override &&
    (videos.some((c) => c.id === cfg.model_override) ||
      videoModels.some((m) => m.id === cfg.model_override) ||
      cfg.model_override === presets?.default_video_model);
  const stillValue = cfg.still_model || (drift && !legacyIsVideo ? cfg.model_override : "");
  const defaultStill = stills.find((c) => c.id === presets?.default_still_model);
  const defaultVideo = videos.find((c) => c.id === presets?.default_video_model);
  const stillChoice = stills.find((c) => c.id === stillValue) ?? (stillValue ? undefined : defaultStill);
  const videoChoice = videos.find((c) => c.id === cfg.model_override) ?? (cfg.model_override ? undefined : defaultVideo);
  const known = (v: string, curated: ModelChoice[], list: ModelOption[]) =>
    !v || curated.some((c) => c.id === v) || list.some((m) => m.id === v);
  const dayNight = cfg.variety === "day_night" && cfg.variations > 1;
  const usage = !cfg.picture_origin
    ? ""
    : dayNight
      ? "Makes the other times of day from your picture."
      : cfg.picture_origin === "generated"
        ? "Used when you make a new scene picture."
        : "Not used: the scene starts from your picture.";
  const stillHelp = [
    usage,
    usage.startsWith("Not used") ? "" : stillChoice?.note,
    usage.startsWith("Not used") || stillValue ? "" : "If it fails, the cheaper model is tried instead.",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div className="grid md:grid-cols-2 gap-4">
      {!hideStill && (
      <div>
        <label className="label" htmlFor={`${idPrefix}-still`}>
          Picture model
        </label>
        <select
          id={`${idPrefix}-still`}
          className="input"
          value={stillValue}
          onChange={(e) => {
            set("still_model", e.target.value);
            if (drift && cfg.model_override) set("model_override", "");
          }}
        >
          <option value="">
            Recommended{defaultStill ? ` · ${defaultStill.label}` : ""}
            {priceTag(defaultStill, "per picture") ? ` · ${priceTag(defaultStill, "per picture")}` : ""}
            {presets?.default_still_off ? " (switched off in Settings)" : ""}
          </option>
          {stills.length > 0 && (
            <optgroup label="Suggested">
              {stills.map((c) => (
                <option key={c.id} value={c.id}>
                  {choiceLabel(c, "per picture")}
                </option>
              ))}
            </optgroup>
          )}
          {others(imageModels, stills).length > 0 && (
            <optgroup label="All picture models">
              {others(imageModels, stills).map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </optgroup>
          )}
          {!known(stillValue, stills, imageModels) && <option value={stillValue}>{stillValue} (not available)</option>}
        </select>
        {stillHelp && <p className="text-xs text-ink-400 mt-1">{stillHelp}</p>}
      </div>
      )}
      {!drift && (
        <div>
          <label className="label" htmlFor={`${idPrefix}-video`}>
            Video model
          </label>
          <select
            id={`${idPrefix}-video`}
            className="input"
            value={cfg.model_override}
            onChange={(e) => set("model_override", e.target.value)}
          >
            <option value="">
              Default{defaultVideo ? ` · ${defaultVideo.label}` : presets?.default_video_model ? ` · ${presets.default_video_model}` : ""}
              {priceTag(defaultVideo, "per second") ? ` · ${priceTag(defaultVideo, "per second")}` : ""}
              {presets?.default_video_off ? " (switched off in Settings)" : ""}
            </option>
            {videos.length > 0 && (
              <optgroup label="Suggested">
                {videos.map((c) => (
                  <option key={c.id} value={c.id}>
                    {choiceLabel(c, "per second")}
                  </option>
                ))}
              </optgroup>
            )}
            {others(videoModels, videos).length > 0 && (
              <optgroup label="All video models">
                {others(videoModels, videos).map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </optgroup>
            )}
            {!known(cfg.model_override, videos, videoModels) && (
              <option value={cfg.model_override}>{cfg.model_override} (not available)</option>
            )}
          </select>
          {videoChoice?.note && <p className="text-xs text-ink-400 mt-1">{videoChoice.note}</p>}
        </div>
      )}
    </div>
  );
}
