"use client";
import Link from "next/link";
import { usePoll } from "@/lib/usePoll";
import { useEvents } from "@/components/NotificationsProvider";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import { RenderHistory } from "@/components/RenderHistory";
import { PublishPanel } from "@/components/PublishPanel";
import { useToast } from "@/components/Toaster";
import { EnhanceButton } from "@/components/EnhanceButton";
import { ScenePicture } from "@/components/ambient/ScenePicture";
import { LoopHealthCard } from "@/components/ambient/LoopHealthCard";
import { LoopPointCard } from "@/components/ambient/LoopPointCard";
import {
  aboutUsd,
  askBeforeDiscard,
  ChipRow,
  loopAtStakeText,
  LookControls,
  ModelControls,
  PhotoRewriteControl,
  activeRewrite,
  rewriteApplies,
  type ModelOption,
  OverlayControls,
  ownPictureVideo,
  MUSIC_LENGTHS,
  PlanSummary,
  previewSrc,
  SeamBadge,
  seamBlendHint,
  SceneArt,
  fmtDuration,
  presetFor,
  sceneStatusLabel,
  SoundControls,
  VariantStrip,
  VarietyControls,
  statusTone,
} from "@/components/ambient/shared";
import {
  api,
  AmbientConfig,
  AmbientPresets,
  AmbientScene,
  LoopPlan,
  PhotoRewrite,
  Render,
  SeamAsk,
  errorText,
  renderStopped,
  seamAskOf,
} from "@/lib/api";
import { Dialog } from "@/components/Dialog";
import { AutoTextarea } from "@/components/AutoTextarea";

export default function AmbientScenePage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

function Inner() {
  const params = useParams<{ id: string }>();
  const id = Number(params?.id);
  const router = useRouter();
  const toast = useToast();

  const [scene, setScene] = useState<AmbientScene | null>(null);
  const [presets, setPresets] = useState<AmbientPresets | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [cacheBust, setCacheBust] = useState(0);
  // ?render=<id> (from Publishing) opens the publish form for that finished
  // render; otherwise it's for the newest finished one, even when a later
  // render failed, was cancelled or is still running.
  const search = useSearchParams();
  const askedRender = search?.get("render") ? Number(search.get("render")) : null;
  const [finished, setFinished] = useState<Render[]>([]);
  const latestId = scene?.latest_render?.id;
  const latestStatus = scene?.latest_render?.status;
  useEffect(() => {
    if (!id) return;
    api
      .listRenders(id)
      .then((rs) => setFinished(rs.filter((r) => r.status === "completed")))
      .catch(() => {});
  }, [id, latestId, latestStatus]);

  const reload = useCallback(async () => {
    try {
      const s = await api.getAmbient(id);
      setScene((prev) => {
        // Bust media caches when the loop/music/render identity changes.
        if (
          prev &&
          (prev.loop_shot?.clip_path !== s.loop_shot?.clip_path ||
            prev.clip_version !== s.clip_version ||
            prev.music_ready !== s.music_ready ||
            prev.latest_render?.id !== s.latest_render?.id ||
            prev.status !== s.status)
        ) {
          setCacheBust(Date.now());
        }
        return s;
      });
    } catch (e: any) {
      if (String(errorText(e, "")).startsWith("404")) setNotFound(true);
    }
  }, [id]);

  useEffect(() => {
    if (!Number.isFinite(id)) return;
    reload();
    api.ambientPresets().then(setPresets).catch(() => {});
  }, [id, reload]);

  // No picture, no description and no preset: a loop would be made of nothing.
  // (/new stores "the scene in the given image" for a picture with no description.)
  const description = (scene?.config.scene_prompt ?? "").trim().toLowerCase();
  const nothingToMake =
    !!scene &&
    !scene.picture_ready &&
    scene.config.scene_preset === "custom" &&
    (!description || description === "the scene in the given image");
  // A clip is only made while the scene is generating: a clip left marked
  // in flight after a cancel or failure (a killed worker) locks nothing.
  const inFlight = scene?.status === "generating";
  // Every 2.5 s while the scene is being made (12 s while the live stream is
  // connected), paused while the tab is hidden; an event for this scene
  // reloads at once.
  const poke = usePoll(reload, { enabled: inFlight, interval: 2500 });
  useEvents({ project_id: id }, () => poke());

  const run = async (key: string, fn: () => Promise<unknown>, okMsg?: string) => {
    setBusy(key);
    try {
      // null: the user said no to a confirmation, so nothing happened.
      const done = await fn();
      // Nothing changed, so nothing to reload: a reload would hand the
      // settings form a new scene object and wipe its unsaved edits.
      if (done === null) return;
      if (okMsg) toast.success(okMsg);
      // A regenerated bed keeps the same URL and "ready" flag, so reload()
      // sees no change: bump the version or the player keeps the old audio.
      if (key === "music" || key === "sound") setCacheBust(Date.now());
      await reload();
    } catch (e: any) {
      toast.error(errorText(e, "Request failed"));
    } finally {
      setBusy(null);
    }
  };

  // Render: a loop whose join jumps visibly comes back 409 seam_jump, one
  // whose join couldn't be measured 409 seam_unmeasured, and the dialog asks
  // what to do (null: nothing happened yet).
  const [seamAsk, setSeamAsk] = useState<SeamAsk | null>(null);
  const startRender = async () => {
    try {
      return await api.renderAmbient(id);
    } catch (e) {
      const ask = seamAskOf(e);
      if (!ask) throw e;
      setSeamAsk(ask);
      // The render measured the join just now: show the verdict. (The saved
      // config is unchanged, so the settings form keeps unsaved edits.)
      reload();
      return null;
    }
  };
  // A chosen blend is saved and rendered, and keeps "auto": a clip made
  // later is still measured and asked about. Only blends longer than the
  // one the render would use are offered (auto already blends at least 2 s
  // over a visible jump), and the saved blend is never lowered from here.
  const renderWithBlend = (seconds: number) => {
    setSeamAsk(null);
    const cfg = scene?.config;
    if (!cfg) return;
    const blend = Math.max(cfg.crossfade_seconds || 0, seconds);
    run(
      "render",
      async () => {
        if (blend !== cfg.crossfade_seconds) {
          await api.updateAmbient(id, { config: { ...cfg, crossfade_seconds: blend } });
        }
        return api.renderAmbient(id, true);
      },
      `Render started with a ${blend} s blend`
    );
  };
  const renderAnyway = () => {
    setSeamAsk(null);
    run("render", () => api.renderAmbient(id, true), "Render started");
  };

  if (notFound) {
    return (
      <div className="p-4 sm:p-8">
        <div className="card p-8 text-center text-sm">
          Scene not found.{" "}
          <Link href="/ambient" className="text-iris-soft underline-offset-2 hover:underline">
            Back to Ambient
          </Link>
        </div>
      </div>
    );
  }
  if (!scene) {
    return (
      <div className="p-4 sm:p-8 max-w-6xl space-y-4" aria-busy="true">
        <div className="h-8 skeleton w-72" />
        <div className="aspect-video skeleton max-w-3xl" />
      </div>
    );
  }

  const preset = presetFor(presets?.scenes ?? null, scene.config.scene_preset);
  const loopReady = scene.loop_status === "completed" && !!scene.loop_shot?.clip_path;
  const loopGenerating = scene.status === "generating" && !loopReady;
  const rendering = scene.status === "generating" && loopReady;
  const render = scene.latest_render;
  const rendered = render?.status === "completed";
  const publishRender =
    (askedRender != null ? finished.find((r) => r.id === askedRender) : undefined) ?? finished[0] ?? null;
  const plan = scene.plan;
  const resume = !inFlight ? scene.resume ?? null : null;
  const loopCost = aboutUsd(scene.generate_cost);
  // The scene's own picture stands in for the preset art wherever no video is shown yet.
  const pictureSrc = scene.picture_ready ? api.ambientPictureUrl(id, scene.picture_version || scene.updated_at) : null;
  const placeholderSrc = pictureSrc ?? previewSrc(preset);
  const priceTag = (n: number | undefined) => (n && n >= 0.005 ? ` · ~$${n.toFixed(2)}` : n === 0 ? " · free" : "");
  // How long the full render takes: a timer re-encodes the whole video; 4K
  // upscales the loop first; otherwise the loops are stream-copied.
  const renderPace =
    scene.config.timer !== "none"
      ? "The timer is drawn on every frame, so the whole video is re-encoded once: expect several minutes per hour of video."
      : scene.config.output_resolution === "4k"
      ? "The loop is upscaled to 4K once, then copied end to end: a minute or two, even for three hours."
      : "Stream-copy assembly — this is seconds, not minutes, even for three hours.";
  // The picture is there and no video has been made from it: the step where
  // the creator checks it before paying for the loop.
  const checkPicture =
    !loopReady && !inFlight && !resume && !!scene.picture_ready && scene.config.source === "video" &&
    plan.picture_usable !== false;
  // Generate loop starts from nothing: say what that replaces and what it buys.
  const startLoop = () => {
    if (
      scene.loop_at_stake &&
      !window.confirm(
        `${loopReady ? "Regenerating" : "Starting over"} discards ${loopAtStakeText(scene)} and buys a new loop for ${loopCost}. Continue?`
      )
    ) {
      return Promise.resolve(null);
    }
    // Regenerating the clip keeps an existing music bed; a first
    // generation (or a missing bed) produces one too.
    return api.generateAmbientLoop(id, !scene.music_ready);
  };
  const startMsg = loopReady ? "Regenerating the loop clip" : "Generating loop and music";
  const moodLabel =
    scene.config.music_mood === "none"
      ? "No music"
      : presets?.music_moods.find((m) => m.id === scene.config.music_mood)?.label ??
        scene.config.music_mood;

  return (
    <div className="p-4 sm:p-8 max-w-6xl">
      <nav className="text-xs text-ink-400 mb-3" aria-label="Breadcrumb">
        <Link href="/ambient" className="tap hover:text-ink-100">
          Ambient
        </Link>{" "}
        / {scene.title || "Untitled"}
      </nav>

      <header className="mb-6 flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <TitleEditor
            title={scene.title}
            onSave={(t) => run("title", () => api.updateAmbient(id, { title: t }), "Renamed")}
          />
          <div className="flex flex-wrap items-center gap-2 mt-2 text-xs text-ink-300">
            <span
              className={clsx(
                "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5",
                statusTone(scene)
              )}
            >
              {scene.status === "generating" && (
                <span className="w-1.5 h-1.5 rounded-full bg-current animate-pulse" />
              )}
              {sceneStatusLabel(scene)}
            </span>
            {pictureSrc ? (
              <span className="chip text-xs py-0.5 inline-flex items-center gap-1.5">
                <img src={pictureSrc} alt="" className="w-5 h-3.5 rounded-xs object-cover" />
                {OWN_PICTURE.includes(scene.config.picture_origin)
                  ? "Your picture"
                  : preset?.label ?? scene.config.scene_preset}
              </span>
            ) : (
              <span className="chip text-xs py-0.5">
                {preset?.emoji} {preset?.label ?? scene.config.scene_preset}
              </span>
            )}
            <span className="chip text-xs py-0.5">{fmtDuration(scene.total_seconds)}</span>
            <span className="chip text-xs py-0.5">{scene.aspect_ratio}</span>
            <span className="chip text-xs py-0.5">
              {scene.config.source === "image_drift" ? "Still + drift" : "Video clip"}
            </span>
            <span className="chip text-xs py-0.5">{moodLabel}</span>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {rendered && render && (
            <Link href={`/projects/${id}/render?id=${render.id}`} className="btn-ghost text-sm">
              Share &amp; versions
            </Link>
          )}
          <button
            type="button"
            className="btn-ghost text-sm text-ink-300 hover:text-accent"
            onClick={async () => {
              if (!window.confirm(`Delete “${scene.title}”? Its finished videos are removed too.`)) return;
              try {
                await api.deleteProject(id);
                toast.success("Scene deleted");
                router.push("/ambient");
              } catch (e: any) {
                toast.error(errorText(e, "Delete failed"));
              }
            }}
          >
            Delete
          </button>
        </div>
      </header>

      {scene.stuck && (
        <div
          role="alert"
          className="mb-6 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-200 flex flex-wrap items-center justify-between gap-3"
        >
          <span>
            This scene looks stuck: it says it is generating, but nothing is making it. Reset it to edit and generate
            again; nothing that is already made is lost.
          </span>
          <button
            type="button"
            className="btn-ghost text-sm"
            disabled={busy !== null}
            onClick={() => run("reset", () => api.cancelRender(id), "Scene reset")}
          >
            {busy === "reset" ? "Resetting…" : "Reset"}
          </button>
        </div>
      )}

      {/* Step strip */}
      <ol className="grid grid-cols-3 gap-2 mb-6" aria-label="Progress">
        <Step
          n={1}
          label="Loop clip"
          state={loopReady ? "done" : loopGenerating ? "active" : scene.loop_status === "failed" ? "failed" : "todo"}
          badge={loopReady ? <SeamBadge treatment={scene.seam_treatment} /> : null}
        />
        <Step
          n={2}
          label="Music bed"
          state={scene.config.music_mood === "none" ? "skipped" : scene.music_ready ? "done" : loopGenerating ? "active" : "todo"}
        />
        <Step
          n={3}
          label={`Render ${fmtDuration(scene.total_seconds)}`}
          state={rendered ? "done" : rendering ? "active" : render?.status === "failed" ? "failed" : "todo"}
        />
      </ol>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2 space-y-6">
          {/* ---- Result (when rendered) sits on top: it's what the user came for ---- */}
          {render && (rendered || rendering || render.status === "failed" || render.status === "cancelled") && (
            <section className="card overflow-hidden">
              <div className="p-4 flex items-center justify-between gap-3 border-b border-ink-800">
                <div>
                  <h2 className="text-base font-medium">Full-length render</h2>
                  <div className="text-xs text-ink-400 mt-0.5">
                    {renderSummary(render.render_log, `${fmtDuration(scene.total_seconds)} · ${scene.aspect_ratio}`)}
                  </div>
                </div>
                {rendered && (
                  <a href={api.renderDownload(render.id)} className="btn-primary text-sm" download>
                    Download video
                  </a>
                )}
                {rendering && (
                  <button
                    type="button"
                    className="btn-ghost text-sm"
                    disabled={busy !== null}
                    onClick={() => run("cancel", () => api.cancelRender(id), "Cancel signalled")}
                  >
                    Cancel
                  </button>
                )}
              </div>
              {rendered ? (
                <div className="bg-black">
                  <video
                    key={`r-${render.id}-${cacheBust}`}
                    src={api.renderDownload(render.id)}
                    poster={api.renderThumb(render.id)}
                    controls
                    playsInline
                    preload="metadata"
                    className={clsx("mx-auto max-h-[70vh]", scene.aspect_ratio === "9:16" ? "h-[70vh]" : "w-full")}
                  />
                </div>
              ) : rendering ? (
                <div className="p-6">
                  <div className="flex items-center gap-3 text-sm">
                    <span className="w-2 h-2 rounded-full grad animate-pulse" />
                    Tiling {plan.repeats} loops into {fmtDuration(scene.total_seconds)} and mixing the music bed…
                  </div>
                  <div className="h-1.5 rounded-full bg-ink-800 overflow-hidden mt-4">
                    <div className="h-full w-1/2 grad animate-shimmer" style={{ backgroundSize: "200% 100%" }} />
                  </div>
                  <p className="text-xs text-ink-400 mt-3">{renderPace}</p>
                </div>
              ) : (
                <div className="p-6 text-sm">
                  {renderStopped(render) ? (
                    // Stopped to ask (a batch's loop jumps or couldn't be
                    // measured), not cancelled by the person: say why.
                    <div className="text-amber-300">
                      <div className="font-medium">Loop needs a look.</div>
                      <div className="mt-1">{render.error}</div>
                    </div>
                  ) : (
                    <div className="text-red-300">
                      {render.status === "cancelled" ? "Render cancelled." : `Render failed: ${render.error || "unknown error"}`}
                    </div>
                  )}
                  <button
                    type="button"
                    className="btn-ghost text-sm mt-3"
                    disabled={!loopReady || busy !== null}
                    onClick={() => run("render", startRender, "Render started")}
                  >
                    Try again
                  </button>
                </div>
              )}
            </section>
          )}

          {/* ---- 0. Picture: the image the loop is built from ---- */}
          <ScenePicture
            scene={scene}
            disabled={inFlight}
            onChange={(s) => {
              setScene(s);
              setCacheBust(Date.now());
            }}
          />

          {/* ---- 1. Loop ---- */}
          <section className="card overflow-hidden">
            <div className="p-4 flex items-center justify-between gap-3 border-b border-ink-800">
              <div>
                <h2 className="text-base font-medium flex flex-wrap items-center gap-2">
                  Loop clip
                  {loopReady && <SeamBadge treatment={scene.seam_treatment} />}
                </h2>
                <div className="mt-1.5">
                  <PlanSummary plan={plan} total={scene.total_seconds} compact />
                </div>
                <div className="mt-1.5">
                  <VariantStrip scene={scene} />
                </div>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  className="btn-ghost text-sm"
                  disabled={inFlight || busy !== null || nothingToMake}
                  title={
                    nothingToMake
                      ? "Describe the scene in Settings, pick a preset or add a picture first"
                      : `Buys the whole loop: ${loopCost}`
                  }
                  onClick={() => run("loop", startLoop, startMsg)}
                >
                  {loopReady ? "Regenerate loop" : resume ? "Start over" : "Generate loop"}
                  <span className="text-ink-400"> · {scene.generate_cost ? loopCost : "free"}</span>
                </button>
              </div>
            </div>
            {loopReady && scene.loop_shot ? (
              <div className="bg-black">
                <video
                  key={`c-${scene.loop_shot.id}-${scene.clip_version ?? ""}-${cacheBust}`}
                  src={api.shotClip(id, scene.loop_shot.id, scene.clip_version || String(cacheBust))}
                  autoPlay
                  loop
                  muted
                  playsInline
                  controls
                  preload="metadata"
                  className={clsx("mx-auto max-h-[60vh]", scene.aspect_ratio === "9:16" ? "h-[60vh]" : "w-full")}
                  aria-label="Loop clip preview (muted, looping)"
                />
              </div>
            ) : loopGenerating ? (
              <div className="relative">
                <SceneArt palette={preset?.palette} emoji={preset?.emoji} image={placeholderSrc} still={!!pictureSrc} className="aspect-video" />
                <div className="absolute inset-x-0 bottom-0 p-4 bg-linear-to-t from-ink-950/90 to-transparent text-sm">
                  <span className="inline-flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full grad animate-pulse" />
                    {scene.loop_status === "polling"
                      ? "Waiting on the video model…"
                      : scene.config.source === "image_drift"
                      ? "Generating the still and drifting it…"
                      : "Generating the loop clip…"}
                  </span>
                </div>
              </div>
            ) : (
              <div className="relative">
                <SceneArt palette={preset?.palette} emoji={preset?.emoji} image={placeholderSrc} still={!!pictureSrc} className="aspect-video" />
                <div className="absolute inset-x-0 bottom-0 p-4 bg-linear-to-t from-ink-950/90 to-transparent text-sm">
                  {resume ? (
                    <div className="space-y-2">
                      <div className="text-red-300">
                        {resume.clip > resume.clips
                          ? "Every clip was made, but finishing the loop failed"
                          : `Clip ${resume.clip} of ${resume.clips}${
                              resume.takes > 1 ? ` in take ${resume.take} of ${resume.takes}` : ""
                            } failed`}
                        : {resume.error || scene.loop_error || "unknown error"}
                      </div>
                      <div className="text-ink-200">
                        {keptText(resume)} Resuming makes only what is missing, for {aboutUsd(resume.cost)}. Starting
                        over buys the whole loop again, for {loopCost}.
                        {resume.model
                          ? ` Resuming keeps the video model the finished clips were made with (${resume.model})${
                              resume.model_changed
                                ? "; the model set now is different and is only used if you start over."
                                : "."
                            }`
                          : ""}
                      </div>
                      <div className="flex flex-wrap gap-2">
                        <button
                          type="button"
                          className="btn-primary text-sm disabled:opacity-50"
                          disabled={busy !== null}
                          onClick={() => run("resume", () => api.resumeAmbientLoop(id), "Resuming the loop")}
                        >
                          {resume.clip > resume.clips ? "Finish the loop" : `Resume from clip ${resume.clip}`}
                        </button>
                        <button
                          type="button"
                          className="btn-ghost text-sm"
                          disabled={busy !== null}
                          onClick={() => run("loop", startLoop, startMsg)}
                        >
                          Start over
                        </button>
                      </div>
                    </div>
                  ) : scene.loop_status === "failed" ? (
                    <span className="text-red-300">Loop failed: {scene.loop_error || "unknown error"}</span>
                  ) : checkPicture ? (
                    <div className="space-y-2">
                      <div className="text-ink-200">
                        Check the picture above: the video is built from it. Making the loop costs {loopCost}. Not
                        right? Regenerate or replace the picture first.
                      </div>
                      <button
                        type="button"
                        className="btn-primary text-sm disabled:opacity-50"
                        disabled={busy !== null}
                        onClick={() => run("loop", startLoop, startMsg)}
                      >
                        Looks right, make the loop
                      </button>
                    </div>
                  ) : (
                    <span className="text-ink-200">No loop yet — generate one to preview it here.</span>
                  )}
                </div>
              </div>
            )}
            <div className="px-4 py-3 border-t border-ink-800">
              <PlanSummary plan={plan} total={scene.total_seconds} treatment={loopReady ? scene.seam_treatment : null} />
            </div>
            {loopReady && (
              <LoopHealthCard
                scene={scene}
                disabled={inFlight}
                onMeasured={(r) => {
                  setScene((prev) =>
                    prev ? { ...prev, loop_health: r.loop_health, variant_loop_health: r.variant_loop_health } : prev
                  );
                  // The blend, the verdict and the plan follow the new reading.
                  reload();
                }}
              />
            )}
            {loopReady && <LoopPointCard scene={scene} disabled={inFlight} onChanged={reload} />}
            {scene.loop_shot?.prompt && (
              <details className="px-4 py-3 text-xs text-ink-300 border-t border-ink-800">
                <summary className="cursor-pointer text-ink-200">Prompt sent to the model</summary>
                <p className="mt-2 leading-relaxed">{scene.loop_shot.prompt}</p>
                {scene.loop_shot.provider_model && (
                  <p className="mt-1 text-ink-400">model: {scene.loop_shot.provider_model}</p>
                )}
              </details>
            )}
          </section>

          {/* ---- 2. Music ---- */}
          <section className="card p-4">
            <div className="flex items-center justify-between gap-3">
              <div>
                <h2 className="text-base font-medium">Music bed</h2>
                <div className="text-xs text-ink-400 mt-0.5">
                  {scene.config.music_mood === "none"
                    ? "This scene renders silent."
                    : `${moodLabel} · ${Math.round(scene.config.music_volume * 100)}% · crossfaded into a seamless loop at render`}
                </div>
              </div>
              {scene.config.music_mood !== "none" && (
                <button
                  type="button"
                  className="btn-ghost text-sm"
                  disabled={inFlight || busy !== null}
                  onClick={() =>
                    run(
                      "music",
                      () => api.regenerateAmbientMusic(id),
                      "Music regenerated"
                    )
                  }
                >
                  {busy === "music" ? "Generating…" : scene.music_ready ? "Regenerate music" : "Generate music"}
                  {busy !== "music" && <span className="text-ink-400">{priceTag(scene.music_cost)}</span>}
                </button>
              )}
            </div>
            {scene.music_ready && scene.config.music_mood !== "none" && (
              <audio
                key={`m-${cacheBust}`}
                controls
                loop
                preload="none"
                src={`${api.musicUrl(id)}?v=${cacheBust}`}
                className="w-full mt-3"
                aria-label="Music bed preview"
              />
            )}
          </section>

          {/* ---- 2b. Nature sound ---- */}
          {scene.config.sound !== "none" && (
            <section className="card p-4">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <h2 className="text-base font-medium">Nature sound</h2>
                  <div className="text-xs text-ink-400 mt-0.5">
                    {(scene.config.sound === "auto"
                      ? "Matches the scene"
                      : presets?.sounds?.find((x) => x.id === scene.config.sound)?.label ?? "Custom")}
                    {` · ${Math.round(scene.config.sound_volume * 100)}% · 30 s seamless loop`}
                    {scene.config.music_mood === "none" ? " · no music" : " · under the music"}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn-ghost text-sm"
                  disabled={inFlight || busy !== null || scene.sound_resolved === false}
                  title={
                    scene.sound_resolved === false
                      ? "\"Match the scene\" has nothing to match here: pick a sound in Settings"
                      : undefined
                  }
                  onClick={() => run("sound", () => api.regenerateAmbientSound(id), "Nature sound regenerated")}
                >
                  {busy === "sound" ? "Generating…" : scene.sound_ready ? "Regenerate sound" : "Generate sound"}
                  {busy !== "sound" && scene.sound_resolved !== false && (
                    <span className="text-ink-400">{priceTag(scene.sound_cost)}</span>
                  )}
                </button>
              </div>
              {scene.sound_resolved === false && (
                <p className="text-xs text-ink-400 mt-2">
                  &ldquo;Match the scene&rdquo; has nothing to match for this scene: pick a sound in Settings.
                </p>
              )}
              {scene.sound_ready && (
                <audio
                  key={`s-${cacheBust}`}
                  controls
                  loop
                  preload="none"
                  src={api.ambientSoundUrl(id, String(cacheBust))}
                  className="w-full mt-3"
                  aria-label="Nature sound preview"
                />
              )}
            </section>
          )}

          {/* ---- 3. Render CTA (when nothing rendered yet) ---- */}
          {!render && (
            <section className="card p-5 flex flex-wrap items-center justify-between gap-4">
              <div>
                <h2 className="text-base font-medium">Render the full video</h2>
                <p className="text-xs text-ink-400 mt-0.5">
                  {loopReady
                    ? `Tiles the loop ${plan.repeats}× into ${fmtDuration(scene.total_seconds)} with fades and music. Nothing is billed.`
                    : "Generate the loop clip first."}
                </p>
              </div>
              <button
                type="button"
                className="btn-primary disabled:opacity-50"
                disabled={!loopReady || inFlight || busy !== null}
                onClick={() => run("render", startRender, "Render started")}
              >
                Render {fmtDuration(scene.total_seconds)}
              </button>
            </section>
          )}
          {render && rendered && (
            <div className="flex justify-end">
              <button
                type="button"
                className="btn-ghost text-sm"
                disabled={!loopReady || inFlight || busy !== null}
                onClick={() => run("render", startRender, "Render started")}
              >
                Re-render {fmtDuration(scene.total_seconds)}
              </button>
            </div>
          )}

          {publishRender && (
            <div className="space-y-2">
              {publishRender.id !== render?.id && (
                <p className="text-xs text-ink-400">
                  Publishing the render finished {new Date(publishRender.created_at).toLocaleString()}
                  {render?.status === "completed" ? ", not the newest one." : "."}
                  {askedRender != null && (
                    <>
                      {" "}
                      <Link href={`/ambient/${id}`} className="text-iris-soft hover:underline">
                        Use the newest finished render
                      </Link>
                    </>
                  )}
                </p>
              )}
              <PublishPanel key={publishRender.id} projectId={id} renderId={publishRender.id} />
            </div>
          )}

          <RenderHistory projectId={id} aspect={scene.aspect_ratio} />
        </div>

        {seamAsk && seamAsk.code === "seam_unmeasured" && (
          <Dialog title="The join couldn't be measured" onClose={() => setSeamAsk(null)}>
            <p className="text-sm text-ink-200">
              The loop clip&apos;s join couldn&apos;t be measured just now, so the render can&apos;t tell whether the
              loop jumps. It would blend {fmtSeconds(seamAsk.blend_seconds)} at the join. Watch the seam under Loop
              health to judge, or measure it again there.
            </p>
            <div className="flex flex-wrap gap-2">
              <button type="button" className="btn-ghost text-sm" onClick={() => setSeamAsk(null)}>
                Not now
              </button>
              <button type="button" className="btn-primary text-sm ml-auto" disabled={busy !== null} onClick={renderAnyway}>
                Render anyway
              </button>
            </div>
          </Dialog>
        )}
        {seamAsk && seamAsk.code === "seam_jump" && (
          <Dialog title="The loop jumps at the join" onClose={() => setSeamAsk(null)}>
            <p className="text-sm text-ink-200">
              {seamAsk.message.replace(/, and the blend won't hide it\.$/, "")}, every{" "}
              {fmtSeconds(seamAsk.repeat_every_seconds)}: a {fmtSeconds(seamAsk.blend_seconds)} blend won&apos;t
              hide it.
              {longerBlends(seamAsk.blend_seconds).length > 0
                ? " A longer blend turns the jump into a slow dissolve."
                : " That is already the longest blend."}{" "}
              Watch the seam under Loop health to judge.
            </p>
            <div className="flex flex-wrap gap-2">
              {longerBlends(seamAsk.blend_seconds).map((s) => (
                <button
                  key={s}
                  type="button"
                  className="btn-primary text-sm"
                  disabled={busy !== null}
                  onClick={() => renderWithBlend(s)}
                >
                  Blend {s} s
                </button>
              ))}
              {longerBlends(seamAsk.blend_seconds).length > 0 && (
                <span className="self-center text-xs text-ink-400">free</span>
              )}
              <button type="button" className="btn-ghost text-sm ml-auto" disabled={busy !== null} onClick={renderAnyway}>
                Render anyway
              </button>
            </div>
          </Dialog>
        )}

        {/* ---- Settings ---- */}
        <aside className="space-y-4 lg:sticky lg:top-6 self-start">
          <SettingsPanel
            scene={scene}
            presets={presets}
            disabled={inFlight}
            onSave={(cfg, aspect, needsNewLoop) =>
              run(
                "settings",
                () =>
                  askBeforeDiscard(scene, needsNewLoop, "Saving these settings", (discard) =>
                    api.updateAmbient(id, { config: cfg, aspect_ratio: aspect }, discard)
                  ),
                "Settings saved"
              )
            }
          />
        </aside>
      </div>
    </div>
  );
}

/** "12.5 s", "2 s". */
// The seam blends the jump dialog can offer (the setting's maximum is 6 s):
// only those longer than the blend the render would already use.
const SEAM_DIALOG_BLENDS = [4, 6];
function longerBlends(current: number): number[] {
  return SEAM_DIALOG_BLENDS.filter((s) => s > current);
}

function fmtSeconds(n: number): string {
  return `${Number.isInteger(n) ? n : n.toFixed(1)} s`;
}

/** "1 h · 1080p · seamless loop · 3 clips" from the render log's summary line
 *  (`ambient: clips=3 unit=28.50s repeats=127 total=3600s res=1080p seam=slight_jump blend=1.5s`;
 *  older renders logged seam=closed / seam=crossfade). */
function renderSummary(log: string | undefined, fallback: string): string {
  const line = (log || "").split("\n")[0] || "";
  if (!line.startsWith("ambient:")) return fallback;
  const kv = Object.fromEntries(
    line.replace("ambient:", "").trim().split(/\s+/).map((p) => p.split("=") as [string, string])
  );
  const parts = [fallback];
  if (kv.res) parts.push(kv.res);
  const blend = kv.blend ? ` over ${kv.blend.replace(/s$/, " s")}` : "";
  if (kv.seam === "seamless" || kv.seam === "closed" || kv.seam === "drift") parts.push("seamless loop");
  else if (kv.seam === "slight_jump") parts.push(`slight jump, blended${blend}`);
  else if (kv.seam === "visible_jump") parts.push(`visible jump, blended${blend}`);
  else if (kv.seam === "snap") parts.push(`jumps at the end, blended${blend}`);
  else if (kv.seam) parts.push(`crossfaded loop${blend}`);
  if (kv.clips && Number(kv.clips) > 1) parts.push(`${kv.clips} clips`);
  // D2: the sound was left under the loudness target (a quiet bed is
  // raised by at most +12 dB, to keep its character), or outside it.
  const lufs = kv.audio ? ` (${kv.audio.replace(/LUFS$/, " LUFS")})` : "";
  if (kv.audio_note === "quiet") parts.push(`sound quieter than the usual level${lufs}`);
  else if (kv.audio_note) parts.push(`sound level outside the usual range${lufs}`);
  return parts.join(" · ");
}

/** "Clips 1 to 2 and take 1 are kept." */
function keptText(r: NonNullable<AmbientScene["resume"]>): string {
  const parts: string[] = [];
  if (r.take > 1) parts.push(r.take === 2 ? "take 1" : `takes 1 to ${r.take - 1}`);
  if (r.kept_clips > 0) {
    const clips = r.kept_clips === 1 ? "clip 1" : `clips 1 to ${r.kept_clips}`;
    parts.push(r.takes > 1 ? `${clips} of take ${r.take}` : clips);
  }
  if (!parts.length) return "No clip was finished yet.";
  const joined = parts.join(" and ");
  return `${joined[0].toUpperCase()}${joined.slice(1)} ${parts.length > 1 || r.kept_clips > 1 || r.take > 2 ? "are" : "is"} kept.`;
}

function Step({
  n,
  label,
  state,
  badge,
}: {
  n: number;
  label: string;
  state: "todo" | "active" | "done" | "failed" | "skipped";
  badge?: ReactNode;
}) {
  return (
    <li
      className={clsx(
        "rounded-lg border px-3 py-2 flex items-center gap-2 text-sm",
        state === "done" && "border-emerald-500/40 bg-emerald-500/10 text-emerald-200",
        state === "active" && "border-iris/50 bg-iris/10 text-ink-100 shadow-glow",
        state === "failed" && "border-red-500/40 bg-red-500/10 text-red-200",
        state === "skipped" && "border-ink-800 text-ink-400",
        state === "todo" && "border-ink-800 text-ink-300"
      )}
      aria-current={state === "active" ? "step" : undefined}
    >
      <span
        className={clsx(
          "w-5 h-5 rounded-full inline-flex items-center justify-center text-xs font-bold shrink-0",
          state === "done" ? "bg-emerald-400 text-ink-950" : state === "active" ? "grad text-ink-950" : "bg-ink-800 text-ink-300"
        )}
      >
        {state === "done" ? "✓" : state === "skipped" ? "–" : n}
      </span>
      <span className="truncate">{label}</span>
      {badge && <span className="ml-auto shrink-0 hidden sm:inline-flex">{badge}</span>}
    </li>
  );
}

function TitleEditor({ title, onSave }: { title: string; onSave: (t: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [val, setVal] = useState(title);
  useEffect(() => setVal(title), [title]);
  if (!editing) {
    return (
      <h1 className="text-2xl sm:text-3xl font-semibold tracking-tight flex items-center gap-2 min-w-0">
        <span className="truncate">{title || "Untitled scene"}</span>
        <button
          type="button"
          className="tap px-2 -mx-1 text-ink-300 hover:text-ink-100 text-base"
          aria-label="Rename scene"
          onClick={() => setEditing(true)}
        >
          ✎
        </button>
      </h1>
    );
  }
  return (
    <form
      className="flex items-center gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        setEditing(false);
        if (val.trim() !== title) onSave(val.trim());
      }}
    >
      <input
        className="input text-xl font-semibold w-80"
        value={val}
        autoFocus
        aria-label="Scene title"
        onChange={(e) => setVal(e.target.value)}
        onBlur={() => {
          setEditing(false);
          if (val.trim() !== title) onSave(val.trim());
        }}
      />
    </form>
  );
}

/** Pictures the user brought (services.ambient.OWN_PICTURE). */
const OWN_PICTURE = ["upload", "studio", "asset"];

/** services.ambient.INDOOR_PRESETS: their light is from the fire or candles. */
const INDOOR_PRESETS = ["fireplace", "candles"];

const rewriteKey = (rw: PhotoRewrite | null) => (rw ? JSON.stringify([rw.scene, rw.light, rw.camera]) : null);

/** The rewrite the saved scene will use after this save, as a comparable key
 *  (services.ambient.update_scene): a new one is made only when the text, the
 *  toggle or the look changed and no stored rewrite matches the text. */
function nextRewriteKey(cfg: AmbientConfig, saved: AmbientConfig): string | null {
  // The backend keeps a stored rewrite the page didn't send back.
  const next = { ...cfg, photo: cfg.photo ?? saved.photo };
  const remade =
    cfg.scene_prompt.trim() !== saved.scene_prompt.trim() ||
    cfg.rewrite_prompt !== saved.rewrite_prompt ||
    cfg.look !== saved.look;
  if (!remade || !rewriteApplies(next)) return rewriteKey(activeRewrite(next));
  return rewriteKey(activeRewrite(next)) ?? "new rewrite";
}

/** Whether the scene's loop makes a still with the Picture model
 *  (services.ambient.makes_stills, narrowed by the plan): a video model that
 *  takes no first frame makes the clip from text alone. */
function usesStillModel(cfg: AmbientConfig, plan: LoopPlan & { first_frame_still?: boolean }): boolean {
  const makesStills = !cfg.picture_origin || (cfg.variety === "day_night" && cfg.variations > 1);
  return makesStills && (plan.strategy === "drift" || plan.anchored || !!plan.first_frame_still);
}

function SettingsPanel({
  scene,
  presets,
  disabled,
  onSave,
}: {
  scene: AmbientScene;
  presets: AmbientPresets | null;
  disabled: boolean;
  onSave: (cfg: AmbientConfig, aspect: string, needsNewLoop: boolean) => void;
}) {
  const [cfg, setCfg] = useState<AmbientConfig>(scene.config);
  const [aspect, setAspect] = useState(scene.aspect_ratio);
  const [imageModels, setImageModels] = useState<ModelOption[]>([]);
  const [videoModels, setVideoModels] = useState<ModelOption[]>([]);
  // Reset the form only when the saved settings really changed: every
  // reload (polling, a cancelled confirmation) brings a new, equal object.
  const savedConfig = JSON.stringify(scene.config);
  useEffect(() => {
    setCfg(JSON.parse(savedConfig));
    setAspect(scene.aspect_ratio);
  }, [savedConfig, scene.aspect_ratio]);
  useEffect(() => {
    const pick = (m: { id: string; name: string }[]) => m.map((x) => ({ id: x.id, name: x.name }));
    api.imageModels().then((m) => setImageModels(pick(m))).catch(() => setImageModels([]));
    api.videoModels().then((m) => setVideoModels(pick(m))).catch(() => setVideoModels([]));
  }, []);

  const set = <K extends keyof AmbientConfig>(k: K, v: AmbientConfig[K]) =>
    setCfg((c) => ({ ...c, [k]: v }));
  const dirty = JSON.stringify(cfg) !== JSON.stringify(scene.config) || aspect !== scene.aspect_ratio;
  // A video scene made from the scene's own picture, before and after this save.
  const ownPicture = ownPictureVideo(cfg);
  const ownBoth = ownPicture && ownPictureVideo(scene.config);
  // Indoor presets put the time of day and weather "outside" in the prompt.
  const indoor = (pid: string) => INDOOR_PRESETS.includes(pid);
  const indoorChanged =
    indoor(cfg.scene_preset) !== indoor(scene.config.scene_preset) &&
    (cfg.time_of_day !== "any" || cfg.weather !== "any");
  // Changes that force a new loop clip (mirrors services.ambient.update_scene).
  const invalidates =
    // The clip was made for the old shape.
    aspect !== scene.aspect_ratio ||
    cfg.scene_prompt !== scene.config.scene_prompt ||
    // The rewrite changes the prompt only when one applies before or after.
    rewriteKey(activeRewrite(scene.config)) !== nextRewriteKey(cfg, scene.config) ||
    cfg.source !== scene.config.source ||
    cfg.loop_seconds !== scene.config.loop_seconds ||
    cfg.model_override !== scene.config.model_override ||
    ((cfg.still_model ?? "") !== (scene.config.still_model ?? "") && usesStillModel(cfg, scene.plan)) ||
    cfg.chain_segments !== scene.config.chain_segments ||
    cfg.variety !== scene.config.variety ||
    (cfg.variety !== "none" && cfg.variations !== scene.config.variations) ||
    // Preset and look don't reach a clip made from the scene's own picture
    // (services.ambient._clip_changed); an indoor preset's "outside" light can.
    (!ownBoth && cfg.scene_preset !== scene.config.scene_preset) ||
    (ownBoth && cfg.scene_preset !== scene.config.scene_preset && indoorChanged) ||
    (!ownBoth && cfg.look !== scene.config.look) ||
    (!ownBoth && cfg.look_strength !== scene.config.look_strength) ||
    cfg.time_of_day !== scene.config.time_of_day ||
    cfg.weather !== scene.config.weather;
  const preset = presetFor(presets?.scenes ?? null, cfg.scene_preset);

  return (
    <section className="card p-4 space-y-4">
      <div className="flex items-baseline justify-between">
        <h2 className="text-base font-medium">Settings</h2>
        {dirty && (
          <span className={clsx("text-xs text-right", invalidates && scene.loop_at_stake ? "text-amber-300" : "text-ink-400")}>
            {!invalidates
              ? "re-render to apply"
              : scene.loop_at_stake
              ? `saving discards ${loopAtStakeText(scene)}`
              : "needs a new loop"}
          </span>
        )}
      </div>

      <LookControls cfg={cfg} set={set} presets={presets} idPrefix="set-look" hideLook={ownPicture} />

      <VarietyControls cfg={cfg} set={set} labels={scene.plan.variant_labels} />

      <div>
        <div className="label">Total length</div>
        <ChipRow
          label="Total length"
          options={presets?.total_options ?? [600, 1800, 3600, 7200, 10800]}
          value={cfg.total_seconds}
          onChange={(v) => set("total_seconds", v)}
          render={(v) => fmtDuration(v)}
          className="text-xs"
        />
      </div>

      <div>
        <div className="label">Music</div>
        <ChipRow
          label="Music mood"
          options={(presets?.music_moods ?? []).map((m) => m.id)}
          value={cfg.music_mood}
          onChange={(v) => set("music_mood", v)}
          render={(mid) => presets?.music_moods.find((m) => m.id === mid)?.label ?? mid}
          className="text-xs"
        />
        {cfg.music_mood !== "none" && (
          <>
            <label className="label mt-3" htmlFor="set-music-prompt">
              Music prompt <span className="text-ink-400 normal-case tracking-normal">(optional)</span>
            </label>
            <AutoTextarea
              id="set-music-prompt"
              className="input text-xs"
              maxLength={1000}
              value={cfg.music_prompt}
              placeholder={presets?.music_moods.find((m) => m.id === cfg.music_mood)?.prompt || ""}
              onChange={(e) => set("music_prompt", e.target.value)}
            />
            {cfg.music_prompt !== scene.config.music_prompt && (
              <p className="text-xs text-ink-400 mt-1">Save, then Regenerate music to apply.</p>
            )}
            <label className="label mt-3" htmlFor="set-volume">
              Volume · {Math.round(cfg.music_volume * 100)}%
            </label>
            <input
              id="set-volume"
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={cfg.music_volume}
              onChange={(e) => set("music_volume", Number(e.target.value))}
              className="w-full accent-iris"
            />
          </>
        )}
      </div>

      <SoundControls cfg={cfg} set={set} presets={presets} idPrefix="set-sound">
        {(cfg.sound !== scene.config.sound || cfg.sound_prompt !== scene.config.sound_prompt) && cfg.sound !== "none" && (
          <p className="text-xs text-ink-400 mt-1">Save, then Generate sound to apply.</p>
        )}
      </SoundControls>

      <OverlayControls cfg={cfg} set={set} idPrefix="set-overlay" />

      <div className="grid grid-cols-2 gap-3">
        <div>
          <label className="label" htmlFor="set-crossfade">
            Crossfade · {cfg.crossfade_seconds.toFixed(1)}s
          </label>
          <input
            id="set-crossfade"
            type="range"
            min={0}
            max={6}
            step={0.5}
            value={cfg.crossfade_seconds}
            disabled={cfg.source === "image_drift"}
            onChange={(e) => set("crossfade_seconds", Number(e.target.value))}
            className="w-full accent-iris disabled:opacity-40"
          />
          <p className="text-xs text-ink-400 mt-1">{seamBlendHint(cfg, scene.seam_treatment)}</p>
          {cfg.source === "video" && (
            <label className="mt-1.5 flex items-start gap-1.5 text-xs text-ink-300">
              <input
                type="checkbox"
                className="mt-0.5 accent-iris"
                checked={(cfg.seam_mode ?? "auto") === "auto"}
                onChange={(e) => set("seam_mode", e.target.checked ? "auto" : "blend")}
              />
              <span>Size the blend from the measured join, and ask before rendering a loop that jumps</span>
            </label>
          )}
        </div>
        <div>
          <label className="label" htmlFor="set-fade">
            Fade · {cfg.fade_seconds.toFixed(0)}s
          </label>
          <input
            id="set-fade"
            type="range"
            min={0}
            max={15}
            step={1}
            value={cfg.fade_seconds}
            onChange={(e) => set("fade_seconds", Number(e.target.value))}
            className="w-full accent-iris"
          />
        </div>
        {cfg.source === "video" && (
          <div className="col-span-2">
            <div className="label">Stillness</div>
            <ChipRow
              label="Stillness"
              options={[1, 1.5, 2]}
              value={cfg.slow_factor}
              onChange={(v) => set("slow_factor", v)}
              render={(v) => (v === 1 ? "Natural" : v === 1.5 ? "Slower" : "Barely moves")}
              className="text-xs"
            />
            <p className="text-xs text-ink-400 mt-1">Applied when rendering: free, and the loop is kept.</p>
          </div>
        )}
      </div>

      {cfg.music_mood !== "none" && (
        <div>
          <div className="label">Music length</div>
          <ChipRow
            label="Music bed length"
            options={MUSIC_LENGTHS.map((m) => m.secs)}
            value={cfg.music_bed_seconds}
            onChange={(v) => set("music_bed_seconds", v)}
            render={(v) => MUSIC_LENGTHS.find((m) => m.secs === v)?.label ?? `${v}s`}
            className="text-xs"
          />
          {cfg.music_bed_seconds !== scene.config.music_bed_seconds && (
            <p className="text-xs text-ink-400 mt-1">Save, then Regenerate music to apply.</p>
          )}
        </div>
      )}

      <div>
        <div className="label">Output</div>
        <ChipRow
          label="Output resolution"
          options={["1080p", "4k"] as const}
          value={cfg.output_resolution}
          onChange={(v) => set("output_resolution", v)}
          render={(v) => (v === "4k" ? "4K" : "1080p")}
          className="text-xs"
        />
      </div>

      <details className="text-xs">
        <summary className="cursor-pointer text-ink-200">Scene &amp; loop (needs a new clip)</summary>
        <div className="mt-3 space-y-3">
          <div>
            <div className="label">Aspect</div>
            <ChipRow
              label="Aspect ratio"
              options={presets?.aspect_options ?? ["16:9", "9:16", "1:1"]}
              value={aspect}
              onChange={setAspect}
              className="text-xs"
            />
          </div>
          {!ownPicture && (
          <div>
            <div className="label">Preset</div>
            <select
              className="input"
              aria-label="Scene preset"
              value={cfg.scene_preset}
              onChange={(e) => set("scene_preset", e.target.value)}
            >
              {(presets?.scenes ?? []).map((p) => (
                <option key={p.id} value={p.id}>
                  {p.emoji} {p.label}
                </option>
              ))}
            </select>
          </div>
          )}
          <div>
            <label className="label" htmlFor="set-prompt">
              Scene description
            </label>
            <AutoTextarea
              id="set-prompt"
              className="input min-h-[80px]"
              value={cfg.scene_prompt}
              placeholder={preset?.prompt || ""}
              onChange={(e) => set("scene_prompt", e.target.value)}
            />
            <EnhanceButton
              className="mt-2"
              text={cfg.scene_prompt}
              kind="scene"
              model={cfg.still_model || null}
              onUse={(t) => set("scene_prompt", t)}
            />
            <PhotoRewriteControl cfg={cfg} set={set} idPrefix="set-rewrite" saved={scene.config} />
          </div>
          <ModelControls
            cfg={cfg}
            set={set}
            presets={presets}
            imageModels={imageModels}
            videoModels={videoModels}
            idPrefix="set-models"
            hideStill={ownPicture}
          />
          <div>
            <div className="label">Loop clip</div>
            <ChipRow
              label="Loop clip length"
              options={presets?.loop_options ?? [25, 30, 60]}
              value={cfg.loop_seconds}
              onChange={(v) => set("loop_seconds", v)}
              render={(v) => `${v}s`}
              className="text-xs"
            />
          </div>
          <div>
            <div className="label">Source</div>
            <ChipRow
              label="Scene source"
              options={["video", "image_drift"] as const}
              value={cfg.source}
              onChange={(v) => {
                // A video model isn't a still model (and back): clear it only on a real
                // switch, so re-clicking the current source keeps the chosen model.
                if (v === cfg.source) return;
                set("source", v);
                set("model_override", v === scene.config.source ? scene.config.model_override : "");
              }}
              render={(v) => (v === "video" ? "Video clip" : "Still + drift")}
              className="text-xs"
            />
          </div>
          {cfg.source === "video" && (
            <div>
              <div className="label">Longer than one clip</div>
              <ChipRow
                label="When the loop is longer than one clip"
                options={["chain", "single"] as const}
                value={cfg.chain_segments ? "chain" : "single"}
                onChange={(v) => set("chain_segments", v === "chain")}
                render={(v) => (v === "chain" ? "Chain clips" : "One clip")}
                className="text-xs"
              />
            </div>
          )}
        </div>
      </details>

      <button
        type="button"
        className="btn-primary w-full disabled:opacity-50"
        disabled={!dirty || disabled}
        onClick={() => onSave(cfg, aspect, invalidates)}
      >
        Save settings
      </button>
    </section>
  );
}
