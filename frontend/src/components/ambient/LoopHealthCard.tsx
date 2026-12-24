"use client";
import { useEffect, useState } from "react";
import clsx from "clsx";
import { useToast } from "@/components/Toaster";
import { secondsText } from "@/components/ambient/shared";
import { api, AmbientScene, LoopHealth, LoopHealthResult, LoopLevel, errorText } from "@/lib/api";

const DOT: Record<LoopLevel, string> = {
  good: "bg-emerald-400",
  warn: "bg-amber-400",
  bad: "bg-red-400",
};

/** 3.2 -> "0:03" */
function clock(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** How the loop repeats in the full video, in plain words (services.loop_health.out says the same). */
function seamText(seam: LoopHealth["seam"]): string {
  const blend = seam.blend_seconds ?? 0;
  const over = `smoothed over ${secondsText(blend)}`;
  if (seam.treatment?.loop_point) {
    const v = seam.treatment.verdict;
    if (v === "seamless") return "Repeats smoothly, using the part of the clip that fits best";
    if (v === "slight_jump") return `A slight jump where it starts again${blend > 0 ? `, ${over}` : ""}`;
    return "Still jumps where it starts again, even with the part of the clip that fits best";
  }
  switch (seam.verdict) {
    case "seamless":
      return "Repeats smoothly";
    case "slight_jump":
      return `A slight jump where the clip starts again${blend > 0 ? `; the full video has it ${over}` : ""}`;
    case "visible_jump":
      return `A visible jump where the clip starts again${
        blend > 0 ? `. Smoothing it over ${secondsText(blend)} won't hide it, so the loop will jump` : ""
      }`;
    case "snap":
      return "The clip jumps to its last frame at the very end. Smoothing can't hide that, so the loop will jump";
    default:
      return seam.text;
  }
}

function Reading({ level, text }: { level: LoopLevel; text: string }) {
  return (
    <li className="flex items-start gap-2 text-sm">
      <span className={clsx("mt-1.5 w-2 h-2 rounded-full shrink-0", DOT[level])} aria-hidden="true" />
      <span>
        <span className="sr-only">{level === "good" ? "Good: " : level === "warn" ? "Worth a look: " : "Problem: "}</span>
        {text}
      </span>
    </li>
  );
}

/** The last seconds of the loop then its first seconds, on repeat, with a marker at the join. */
function SeamPlayer({ health, aspect }: { health: LoopHealth; aspect: string }) {
  const [duration, setDuration] = useState(health.join_at_seconds * 2);
  const [t, setT] = useState(0);
  const [failed, setFailed] = useState(false);
  const join = health.join_at_seconds;
  const pct = (x: number) => `${Math.min(100, Math.max(0, (x / (duration || 1)) * 100))}%`;
  // The URL already carries ?shot_id=…; measured_at changes when the clip does.
  const src = `${api.mediaUrl(health.seam_preview_url)}&v=${encodeURIComponent(health.measured_at)}`;
  if (failed)
    return <div className="text-xs text-red-300">Couldn&apos;t show the join. Tap Check again.</div>;
  return (
    <div className="space-y-1.5">
      <div className="bg-black rounded-md overflow-hidden">
        <video
          key={src}
          src={src}
          autoPlay
          loop
          muted
          playsInline
          preload="auto"
          className={clsx("mx-auto max-h-[40vh]", aspect === "9:16" ? "h-[40vh]" : "w-full")}
          onLoadedMetadata={(e) => {
            const d = e.currentTarget.duration;
            if (Number.isFinite(d) && d > 0) setDuration(d);
          }}
          onTimeUpdate={(e) => setT(e.currentTarget.currentTime)}
          onError={() => setFailed(true)}
          aria-label={`The end of the loop, then its start. They meet at ${clock(join)}.`}
        />
      </div>
      <div className="relative h-1.5 rounded-full bg-ink-800" aria-hidden="true">
        <div className="absolute inset-y-0 left-0 rounded-full bg-ink-500" style={{ width: pct(t) }} />
        <div className="absolute -top-1 -bottom-1 w-0.5 bg-amber-300" style={{ left: pct(join) }} />
      </div>
      <div className="flex justify-between text-xs text-ink-400">
        <span>End of the loop</span>
        <span className="text-amber-300">Starts again at {clock(join)}</span>
        <span>Start of the loop</span>
      </div>
    </div>
  );
}

/** "Loop check": how the loop joins, flickers, freezes and drifts. Measured locally, free. */
export function LoopHealthCard({
  scene,
  disabled,
  onMeasured,
}: {
  scene: AmbientScene;
  /** The scene is being made: checking waits until it's done. */
  disabled: boolean;
  onMeasured: (r: LoopHealthResult) => void;
}) {
  const toast = useToast();
  const shots = scene.loop_shot ? [scene.loop_shot, ...(scene.variant_shots ?? [])] : [];
  const healths = [scene.loop_health ?? null, ...(scene.variant_loop_health ?? [])];
  const labels = scene.plan.variant_labels ?? [];
  const multi = shots.length > 1 && labels.length > 1;
  const [pick, setPick] = useState(0);
  const [showSeam, setShowSeam] = useState(false);
  const [busy, setBusy] = useState(false);
  const idx = pick < shots.length ? pick : 0;
  const health = healths[idx] ?? null;
  const clipReady = (i: number) => !!shots[i]?.clip_path && (i === 0 || shots[i]?.status === "completed");

  // A different variation or a new reading: open the seam player when the
  // join isn't seamless (that's what to look at), else start it closed.
  const seamVerdict = health?.seam.verdict;
  useEffect(() => {
    setShowSeam(!!seamVerdict && seamVerdict !== "seamless");
  }, [idx, health?.measured_at, seamVerdict]);

  const measure = async () => {
    setBusy(true);
    try {
      const r = await api.measureLoopHealth(scene.id);
      onMeasured(r);
      toast.success("Loop checked again");
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't check the loop"));
    } finally {
      setBusy(false);
    }
  };

  if (!shots.length) return null;

  return (
    <div className="px-4 py-3 border-t border-ink-800 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-medium">Loop check</h3>
          <div className="text-xs text-ink-400">
            Does it repeat smoothly, without flicker, freezing or colour changes? Free.
          </div>
        </div>
        <button
          type="button"
          className="btn-ghost text-xs disabled:opacity-50"
          onClick={measure}
          disabled={busy || disabled}
          title={disabled ? "Check once the loop is ready." : "Checks every variation again. Free."}
        >
          <span>
            {busy ? "Checking…" : health || scene.loop_health_outdated?.[idx] ? "Check again" : "Check now"}
            <span className="text-ink-300"> · free</span>
          </span>
        </button>
      </div>

      {multi && (
        <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="Variation">
          {shots.map((s, i) => (
            <button
              key={s.id}
              type="button"
              role="tab"
              aria-selected={i === idx}
              className={clsx("chip text-xs py-0.5 inline-flex items-center gap-1.5", i === idx && "chip-active")}
              onClick={() => setPick(i)}
            >
              {healths[i] && (
                <span
                  className={clsx(
                    "w-1.5 h-1.5 rounded-full",
                    DOT[
                      (["bad", "warn"] as LoopLevel[]).find((l) =>
                        [healths[i]!.seam, healths[i]!.flicker, healths[i]!.frozen, healths[i]!.drift].some(
                          (r) => r.level === l
                        )
                      ) ?? "good"
                    ]
                  )}
                  aria-hidden="true"
                />
              )}
              {labels[i] ?? `Variation ${i + 1}`}
            </button>
          ))}
        </div>
      )}

      {health ? (
        <>
          <ul className="space-y-1">
            <Reading level={health.seam.level} text={seamText(health.seam)} />
            <Reading level={health.flicker.level} text={health.flicker.text} />
            <Reading level={health.frozen.level} text={health.frozen.text} />
            <Reading level={health.drift.level} text={health.drift.text} />
          </ul>
          <div className="text-xs text-ink-400">
            Checked {new Date(health.measured_at).toLocaleString()}.
          </div>
          {showSeam ? (
            <div className="space-y-1.5">
              <SeamPlayer health={health} aspect={scene.aspect_ratio} />
              <button type="button" className="btn-ghost text-xs" onClick={() => setShowSeam(false)}>
                Hide the join
              </button>
            </div>
          ) : (
            <button type="button" className="btn-ghost text-xs" onClick={() => setShowSeam(true)}>
              Watch the join
            </button>
          )}
        </>
      ) : (
        <div className="text-xs text-ink-400">
          {!clipReady(idx)
            ? "This variation has no clip yet."
            : scene.loop_health_outdated?.[idx]
              ? "This loop was checked with an older version of the check. Check it again to see how it repeats."
              : "Not checked yet, or the loop has changed since. Check it now to see how it repeats."}
        </div>
      )}
    </div>
  );
}
