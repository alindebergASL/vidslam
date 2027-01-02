"use client";
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { AuthGate } from "@/components/AuthGate";
import { useToast } from "@/components/Toaster";
import { PublishPanel } from "@/components/PublishPanel";
import { StoryCover } from "@/components/StoryCover";
import { GenerationProgress } from "@/components/GenerationProgress";
import { PageHeader } from "@/components/PageHeader";
import { useEvents } from "@/components/NotificationsProvider";
import { api, ApiError, errorText, Project, Render, renderLabel } from "@/lib/api";
import { versionTime } from "@/lib/labels";
import { usePoll } from "@/lib/usePoll";

const RENDER_DONE = ["completed", "failed", "cancelled", "expired"];

export default function RenderPage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

function Inner() {
  const params = useParams();
  const search = useSearchParams();
  const projectId = Number(params?.id);
  const explicitRenderId = search?.get("id") ? Number(search.get("id")) : null;
  const compareRenderId = search?.get("compare") ? Number(search.get("compare")) : null;
  const [project, setProject] = useState<Project | null>(null);
  const [render, setRender] = useState<Render | null>(null);
  const [compareRender, setCompareRender] = useState<Render | null>(null);
  const [allRenders, setAllRenders] = useState<Render[]>([]);
  const toast = useToast();

  const [missing, setMissing] = useState(false);
  const load = async () => {
    try {
      const [p, rs] = await Promise.all([api.getProject(projectId), api.listRenders(projectId)]);
      setProject(p);
      setAllRenders(rs);
      // Without an id: the newest version of the video itself, not one of
      // its other openings (hook lab).
      const newestBase = rs.find((r) => !r.hook_variant_id) || rs[0] || null;
      const primary = explicitRenderId
        ? rs.find((r) => r.id === explicitRenderId) || newestBase
        : newestBase;
      setRender(primary);
      const secondary = compareRenderId
        ? rs.find((r) => r.id === compareRenderId) || null
        : null;
      setCompareRender(secondary);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return setMissing(true);
      // One toast for a run of failed ticks (a restart or a blip), not one per tick.
      toast.error(errorText(e, "Couldn't load the video"), { key: "render-load-error" });
    }
  };
  useEffect(() => {
    load();
  }, [projectId, explicitRenderId, compareRenderId]);

  // Live while the shown render runs: refetch on this project's events, with
  // a fallback poll (3 s, 12 s while the live stream is connected).
  const running = !!render && !RENDER_DONE.includes(render.status);
  // A story's video that waits for its turn has no version of its own yet.
  const waiting = project?.mode === "story_video" && project.status === "generating" &&
    allRenders.every((r) => RENDER_DONE.includes(r.status));
  const [kicked, setKicked] = useState(false);
  useEffect(() => {
    if (running) setKicked(false);
  }, [running]);
  useEffect(() => {
    if (!kicked) return;
    const t = setTimeout(() => setKicked(false), 60_000);
    return () => clearTimeout(t);
  }, [kicked]);
  const poke = usePoll(load, { enabled: running || waiting || kicked, interval: 3000 });
  useEvents({ project_id: projectId }, () => poke());

  if (missing) {
    return (
      <div className="p-4 sm:p-8 text-ink-300">
        <p>This project isn&apos;t here any more.</p>
        <Link href="/projects" className="tap mt-2 underline hover:text-ink-100">Back to projects</Link>
      </div>
    );
  }
  if (!project) return <div className="p-4 sm:p-8 text-ink-300">Loading…</div>;

  const versionOf = (r: Render) => renderLabel(r);
  const madeAt = (r: Render) => `${versionOf(r)} · ${versionTime(r, allRenders, { withDate: true })}`;
  const canTryOpenings =
    !!render && render.status === "completed" && !render.hook_variant_id && !["ambient_loop", "story_video"].includes(project.mode);
  const otherCompleted = allRenders.filter(
    (r) => r.id !== render?.id && r.status === "completed"
  );
  const comparing = render && compareRender && render.status === "completed";
  // An Ambient scene keeps this page for its share links and versions, but
  // its editor is the Ambient page: no storyboard "Edit shots" or duplicate.
  const ambient = project.mode === "ambient_loop";
  // A story's video is changed from its story (gone once that is deleted).
  const story = project.mode === "story_video";
  const editHref = ambient
    ? `/ambient/${projectId}`
    : story
    ? project.story_id
      ? `/sound/stories/${project.story_id}`
      : "/projects"
    : `/projects/${projectId}`;
  const backTo = ambient
    ? "Back to the scene"
    : !story
    ? "Back to the project"
    : project.story_id
    ? "Back to the story"
    : "Back to projects";

  return (
    <div className={`p-4 sm:p-8 ${comparing ? "max-w-6xl" : "max-w-3xl"}`}>
      <div className="mb-1">
        <Link href={editHref} className="tap text-sm text-ink-300 hover:text-ink-100">
          ← {backTo}
        </Link>
      </div>
      <PageHeader title={project.title || "Untitled"}>
        {render && (comparing ? `${versionOf(render)} next to ${versionOf(compareRender!)}` : madeAt(render))}
      </PageHeader>

      {allRenders.length > 1 && (
        <div className="mb-6 space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            {allRenders.map((r) => {
              const isCurrent = render?.id === r.id;
              const isCompare = compareRender?.id === r.id;
              return (
                <Link
                  key={r.id}
                  href={`/projects/${projectId}/render?id=${r.id}`}
                  className={`chip whitespace-nowrap ${
                    isCurrent ? "chip-active" : isCompare ? "border-accent" : ""
                  }`}
                  aria-current={isCurrent ? "page" : undefined}
                >
                  {versionOf(r)}
                  {/* On the light active chip, ink-400 grey fails contrast;
                      use the chip's dark ink there. */}
                  <span className={`text-xs ${isCurrent ? "text-ink-700" : "text-ink-400"}`}>
                    {versionTime(r, allRenders)}
                  </span>
                  {isCompare && (
                    <span className="text-xs text-accent ml-1">compare</span>
                  )}
                </Link>
              );
            })}
          </div>

          {/* Compare picker — only shows when there's >=1 other completed
              render that isn't already on screen. */}
          {render?.status === "completed" && otherCompleted.length > 0 && (
            <div className="flex items-center gap-2 text-sm">
              {comparing ? (
                <Link
                  href={`/projects/${projectId}/render?id=${render!.id}`}
                  className="btn-ghost text-xs"
                  title="Show only this version"
                >
                  Stop comparing
                </Link>
              ) : (
                <>
                  <span className="shrink-0 text-ink-300">Compare with</span>
                  <select
                    className="input min-w-0 max-w-72 py-1"
                    aria-label="Compare with another version"
                    defaultValue=""
                    onChange={(e) => {
                      const id = e.target.value;
                      if (id) {
                        window.location.href = `/projects/${projectId}/render?id=${render!.id}&compare=${id}`;
                      }
                    }}
                  >
                    <option value="" disabled>
                      pick a version…
                    </option>
                    {otherCompleted.map((r) => (
                      <option key={r.id} value={r.id}>
                        {versionOf(r)} · {versionTime(r, allRenders)}
                      </option>
                    ))}
                  </select>
                </>
              )}
            </div>
          )}
        </div>
      )}

      {waiting && (
        <div className="card p-4 mb-4 text-sm text-ink-200 flex flex-wrap items-center justify-between gap-3">
          <span>A new video is waiting for its turn. You can leave this page.</span>
          {project.story_id && (
            <Link href={editHref} className="btn-ghost text-sm">
              Open the story
            </Link>
          )}
        </div>
      )}

      {!render ? (
        waiting ? null : <div className="card p-6 text-ink-300">No video yet.</div>
      ) : render.status === "expired" ? (
        <div className="card p-6 text-ink-300">
          This version expired: its files were deleted to save space.
        </div>
      ) : render.status !== "completed" && render.hook_variant_id ? (
        // Another opening (hook lab) has its own progress there.
        <div className="card p-6 text-sm text-ink-200 space-y-3">
          <p>
            {render.status === "failed"
              ? `This opening wasn't made${render.error ? `: ${render.error}` : "."}`
              : render.status === "cancelled"
              ? "This opening was stopped before it was made."
              : "This opening is still being made."}
          </p>
          <Link
            href={`/projects/${projectId}/hooks?base=${render.hook_base_render_id ?? render.composition_json?.base_render_id ?? ""}`}
            className="btn-ghost text-sm"
          >
            See all openings
          </Link>
        </div>
      ) : render.status !== "completed" && story ? (
        <div className="card p-6 text-sm text-ink-200 space-y-3">
          <p>
            {render.status === "failed"
              ? render.error || "This video stopped before it was finished."
              : render.status === "cancelled"
              ? "This video was cancelled before it was finished."
              : "This video is being made. It takes a few minutes, and you can leave this page."}
          </p>
          {project.story_id && (
            <Link href={editHref} className="btn-ghost text-sm">
              Open the story
            </Link>
          )}
        </div>
      ) : render.status !== "completed" ? (
        <GenerationProgress
          render={render}
          shots={project.shots}
          projectId={projectId}
          onRetry={() => {
            // Keep checking until the retried render shows up as running.
            setKicked(true);
            poke();
          }}
        />
      ) : comparing ? (
        <ComparePane
          left={render}
          right={compareRender!}
          leftLabel={versionOf(render)}
          rightLabel={versionOf(compareRender!)}
        />
      ) : (
        <>
          {/* Size the player to the video's shape: a 9:16 video in a full-width
              box is mostly black bars. */}
          <div
            className={`card overflow-hidden mb-4 bg-black ${
              project.aspect_ratio === "9:16"
                ? "max-w-[420px]"
                : project.aspect_ratio === "1:1"
                ? "max-w-xl"
                : ""
            }`}
          >
            <video
              src={api.renderDownload(render.id)}
              controls
              playsInline
              className="w-full max-h-[80vh] mx-auto"
              poster={api.renderThumb(render.id, render.composition_json?.cover?.version)}
            />
          </div>
          {Number(render.composition_json?.voice_cut_seconds) > 0 && (
            // The last shot is held only a few seconds for a long voiceover;
            // the rest of the voice is cut where the video ends.
            <div className="text-xs text-amber-300 mb-3">
              The last {Number(render.composition_json?.voice_cut_seconds).toFixed(1)} s of the voiceover were
              cut because the video is shorter than the voice. Make the shots longer or the voiceover shorter
              to keep all of it.
            </div>
          )}
          {(render.estimated_cost > 0 || render.actual_cost > 0) && (
            <div className="text-xs text-ink-400 mb-3">
              Cost: ${render.actual_cost.toFixed(2)} (estimated ${render.estimated_cost.toFixed(2)})
              {render.actual_cost === 0 && ". Nothing was billed."}
            </div>
          )}
          <div className="flex flex-wrap gap-3 items-center">
            <a
              href={api.renderDownload(render.id)}
              className="btn-primary"
              download={`avatar-video-${render.id}.mp4`}
            >
              Download video
            </a>
            <button
              className="btn-ghost"
              onClick={async () => {
                const url = `${window.location.origin}/share/${render.share_token}`;
                try {
                  await navigator.clipboard.writeText(url);
                  toast.success("Share link copied to clipboard");
                } catch {
                  window.prompt("Copy this shareable link:", url);
                }
              }}
              title="Anyone with this link can watch the video without logging in"
            >
              Copy share link
            </button>
            {canTryOpenings && (
              <Link
                href={`/projects/${projectId}/hooks?base=${render.id}`}
                className="btn-ghost"
                title="Try other first lines (and optionally a new first shot) without paying for the whole video again"
              >
                Try other openings
              </Link>
            )}
            {render.hook_variant_id && (
              <Link href={`/projects/${projectId}/hooks?base=${render.hook_base_render_id ?? render.composition_json?.base_render_id ?? ""}`} className="btn-ghost">
                All openings
              </Link>
            )}
            {story && project.story_id && (
              <Link href={`/sound/stories/${project.story_id}?step=video`} className="btn-ghost">
                Change its pictures
              </Link>
            )}
            {!ambient && !story && (
              <>
                <Link href={`/projects/${projectId}`} className="btn-ghost">
                  Edit shots
                </Link>
                <button
                  className="btn-ghost"
                  onClick={async () => {
                    try {
                      const dup = await api.duplicateProject(project);
                      window.location.href = `/projects/${dup.id}`;
                    } catch (e: any) {
                      toast.error(e.message || "Duplicate failed");
                    }
                  }}
                >
                  Duplicate project
                </button>
              </>
            )}
          </div>
          {story && render.status === "completed" && render.thumbnail_path && (
            <div className="mt-6">
              <StoryCover key={render.id} render={render} onChanged={(r) => setRender((cur) => (cur?.id === r.id ? { ...cur, ...r } : cur))} />
            </div>
          )}
          <div className="mt-6">
            <PublishPanel key={render.id} projectId={projectId} renderId={render.id} />
          </div>
        </>
      )}
    </div>
  );
}

// Side-by-side player that mirrors play/pause/seek between two <video>
// elements so a creator can A/B vertical clips frame-by-frame. A small
// "guard" ref blocks the mirroring from triggering itself recursively
// when we set state on the other video.
function ComparePane({
  left,
  right,
  leftLabel,
  rightLabel,
}: {
  left: Render;
  right: Render;
  leftLabel: string;
  rightLabel: string;
}) {
  const leftRef = useRef<HTMLVideoElement | null>(null);
  const rightRef = useRef<HTMLVideoElement | null>(null);
  const syncing = useRef(false);
  const [linked, setLinked] = useState(true);

  useEffect(() => {
    if (!linked) return;
    const a = leftRef.current;
    const b = rightRef.current;
    if (!a || !b) return;

    const mirror = (src: HTMLVideoElement, dst: HTMLVideoElement) => {
      const onPlay = () => {
        if (syncing.current) return;
        syncing.current = true;
        dst.currentTime = src.currentTime;
        dst.play().catch(() => {});
        syncing.current = false;
      };
      const onPause = () => {
        if (syncing.current) return;
        syncing.current = true;
        dst.pause();
        syncing.current = false;
      };
      const onSeeked = () => {
        if (syncing.current) return;
        // Tolerate small drift from manual scrub — only resync when meaningful.
        if (Math.abs(src.currentTime - dst.currentTime) > 0.15) {
          syncing.current = true;
          dst.currentTime = src.currentTime;
          syncing.current = false;
        }
      };
      src.addEventListener("play", onPlay);
      src.addEventListener("pause", onPause);
      src.addEventListener("seeked", onSeeked);
      return () => {
        src.removeEventListener("play", onPlay);
        src.removeEventListener("pause", onPause);
        src.removeEventListener("seeked", onSeeked);
      };
    };
    const off1 = mirror(a, b);
    const off2 = mirror(b, a);
    return () => {
      off1();
      off2();
    };
  }, [linked, left.id, right.id]);

  return (
    <div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mb-3">
        {[
          { r: left, ref: leftRef, label: leftLabel },
          { r: right, ref: rightRef, label: rightLabel },
        ].map(({ r, ref, label }) => (
          <div key={r.id} className="card overflow-hidden bg-black">
            <div className="px-3 py-1.5 text-xs text-ink-200 bg-ink-900/80 flex flex-wrap items-center justify-between gap-x-3">
              <span className="font-medium">{label}</span>
              <span className="text-ink-400">
                {versionTime(r, [left, right], { withDate: true })}
              </span>
            </div>
            <video
              ref={ref}
              src={api.renderDownload(r.id)}
              controls
              playsInline
              poster={api.renderThumb(r.id)}
              className="w-full max-h-[70vh] mx-auto bg-black"
            />
          </div>
        ))}
      </div>
      <label className="flex items-center gap-2 text-xs text-ink-300 mb-3 pointer-coarse:min-h-11">
        <input
          type="checkbox"
          checked={linked}
          onChange={(e) => setLinked(e.target.checked)}
          className="accent-accent"
        />
        Linked playback: play, pause or skip in one video and the other follows.
      </label>
    </div>
  );
}
