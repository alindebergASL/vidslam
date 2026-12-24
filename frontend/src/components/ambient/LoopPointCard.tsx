"use client";
import { useEffect, useState } from "react";
import { useToast } from "@/components/Toaster";
import { secondsText } from "@/components/ambient/shared";
import { api, AmbientScene, errorText } from "@/lib/api";

const VERDICT = {
  seamless: "Repeats smoothly",
  slight_jump: "A slight jump where it starts again",
  visible_jump: "A visible jump where it starts again",
  snap: "Jumps at the very end",
} as const;

/**
 * "Find a smoother repeat": a free, local search for the stretch of the
 * loop clip whose end matches its start best. The render then loops that
 * stretch (opening on the clip's own first frames); "Use the whole clip"
 * goes back.
 */
export function LoopPointCard({
  scene,
  disabled,
  onChanged,
}: {
  scene: AmbientScene;
  /** The scene is being made: the search waits until it's done. */
  disabled: boolean;
  /** Reload the scene (the blend, the plan and the seam card follow). */
  onChanged: () => void | Promise<void>;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const lp = scene.loop_point ?? null;
  const state = scene.loop_point_state ?? null;
  const running = state?.status === "running";
  const t = scene.seam_treatment;

  // A search on the job queue: reload until it has finished. `scene` is a
  // new object after every reload, so this re-arms each time while the
  // search is still running (the page's own poll is off: nothing is in flight).
  useEffect(() => {
    if (!running) return;
    const h = window.setTimeout(() => void onChanged(), 2000);
    return () => window.clearTimeout(h);
  }, [running, scene, onChanged]);

  if (scene.config.source !== "video" || !scene.loop_shot) return null;

  const find = async () => {
    setBusy(true);
    try {
      await api.findLoopPoint(scene.id);
      await onChanged();
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't look for a smoother repeat"));
    } finally {
      setBusy(false);
    }
  };

  const wholeClip = async (whole: boolean) => {
    if (!whole) return find();
    setBusy(true);
    try {
      await api.useWholeClip(scene.id);
      await onChanged();
      toast.success("Using the whole clip");
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't switch back to the whole clip"));
    } finally {
      setBusy(false);
    }
  };

  const applies = lp ? lp.applies : scene.loop_point_applies ?? true;
  const inUse = !!lp && !lp.off && lp.applies;
  const perHour = lp && lp.loop_seconds > 0 ? Math.round(3600 / lp.loop_seconds) : null;
  // In / out are the clip's own seconds; a slowed scene plays the stretch
  // longer in the finished video, so the two are labelled apart.
  const clipSpan = lp ? lp.out_seconds - lp.in_seconds : 0;
  const slowed = !!lp && Math.abs(lp.loop_seconds - clipSpan) > 0.05;

  return (
    <div className="px-4 py-3 border-t border-ink-800 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-medium">Smoother repeat</h3>
          <div className="text-xs text-ink-400">
            Finds the part of the clip whose end fits its start best, and repeats only that part. Free.
          </div>
        </div>
        {applies && (
          <button
            type="button"
            className="btn-ghost text-xs disabled:opacity-50"
            onClick={find}
            disabled={busy || running || disabled}
            title={disabled ? "Look once the loop is ready." : "Looks for the part of the clip that repeats best. Free."}
          >
            <span>
              {running ? "Looking…" : "Find a smoother repeat"}
              <span className="text-ink-300"> · free</span>
            </span>
          </button>
        )}
      </div>

      {!applies && (
        <p className="text-xs text-ink-400">This works for single-clip scenes for now; variations play their whole clips.</p>
      )}

      {lp && applies && (
        <div className="space-y-1.5">
          <p className="text-sm" aria-live="polite">
            {inUse ? "Repeats" : "Found"} the part from {secondsText(lp.in_seconds)} to {secondsText(lp.out_seconds)} of
            the clip
            {slowed ? ` (${secondsText(lp.loop_seconds)} in the video, slowed down)` : ""}
            {perHour ? `, about ${perHour} times an hour` : ""}. {VERDICT[lp.verdict]}
            {inUse && t?.loop_point && t.blend_seconds > 0 ? `, smoothed over ${secondsText(t.blend_seconds)}` : ""}.
            {inUse && lp.intro ? " The video opens on the start of the clip." : ""}
          </p>
          {!lp.mismatch_ok && (
            <p className="text-xs text-amber-300">The end and the start look different, so smoothing them may show a faint double picture.</p>
          )}
          {lp.snap && (
            <p className="text-xs text-ink-300">The clip jumps to its last frame at the very end; that part is left out.</p>
          )}
          <label className="inline-flex items-center gap-2 text-xs text-ink-300">
            <input
              type="checkbox"
              checked={lp.off}
              disabled={busy || running || disabled}
              onChange={(e) => void wholeClip(e.target.checked)}
            />
            Use the whole clip
          </label>
        </div>
      )}

      {/* A search that found a stretch is described above (in use or not):
          its "Loops a–b s" message would contradict "Use the whole clip". */}
      {state && state.status !== "running" && state.message && !state.found && (
        <p className={state.status === "failed" ? "text-xs text-red-300" : "text-xs text-ink-400"}>{state.message}</p>
      )}
    </div>
  );
}
