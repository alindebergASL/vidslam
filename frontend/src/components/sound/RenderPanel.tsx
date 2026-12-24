"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { Dialog } from "@/components/Dialog";
import type { Made } from "@/lib/storySteps";
import { useToast } from "@/components/Toaster";
import { cueKindLabel, fmtMinutes, isBusy } from "@/components/sound/shared";
import {
  api,
  errorText,
  type SoundStory,
  type StoryRenderEstimate,
  type StoryRenderFile,
  type StoryRenders,
} from "@/lib/api";

export function fmtBytes(n: number | null | undefined): string {
  if (!n) return "";
  if (n < 1024 * 1024) return `${Math.max(1, Math.round(n / 1024))} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(n < 100 * 1024 * 1024 ? 1 : 0)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

export function fmtClock(seconds: number | null | undefined): string {
  const s = Math.max(0, Math.round(seconds ?? 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

const STEP_LABEL: Record<string, string> = {
  queued: "Waiting to start…",
  planning: "Getting ready…",
  measuring: "Measuring the loudness…",
  mastering: "Evening out the volume…",
  checking: "Checking the result…",
  "encoding M4A": "Making the M4A…",
  "encoding MP3": "Making the MP3…",
  "encoding WAV": "Making the WAV…",
};

function stepLabel(step: string, chapter: number): string {
  if (step === "mixing") return chapter ? `Putting chapter ${chapter} together…` : "Putting it together…";
  if (step.startsWith("encoding chapter")) return "Making the chapter files…";
  return STEP_LABEL[step] ?? "Making the audio…";
}

/** The file's name when saved, with its extension: "<story>.<ext>" or
 *  "<story> - chapter N.<ext>" (the server's attachment name is an ASCII
 *  version of the same). */
function saveName(title: string, f: StoryRenderFile): string {
  const base = (title || "story").replace(/[\\/:*?"<>|\n\r\t]+/g, " ").trim().slice(0, 80) || "story";
  return `${f.chapter ? `${base} - chapter ${f.chapter}` : base}.${f.format}`;
}

/** A plain link to the file in the server's attachment mode: the browser
 *  saves it as it downloads, never holding the whole file in memory. */
function downloadHref(f: StoryRenderFile): string {
  return `${api.renderFileUrl(f.url)}${f.url.includes("?") ? "&" : "?"}download=1`;
}

/**
 * The finished story: it mixes the clips already made, evens the volume
 * out for the style and exports M4A and MP3 with chapter markers (WAV and a
 * file per chapter on request). Free: no voice or sound is made again. Shows
 * what blocks a render (each linked to its clip), warnings and the disk it
 * needs, then the progress with Cancel, then a player with the chapters to
 * seek to and the downloads. A render made from other takes than the story
 * has now is marked out of date.
 */
export function RenderPanel({
  story,
  dirty,
  onChanged,
  onMade,
  onShowClip,
}: {
  story: SoundStory;
  /** Unsaved edits in the editor: nothing is rendered from them. */
  dirty: boolean;
  onChanged: () => void;
  /** Whether the audio is finished, for the steps. */
  onMade: (m: Made) => void;
  /** Go to a clip that isn't ready (it is on another step). */
  onShowClip: (key: string) => void;
}) {
  const toast = useToast();
  const [wav, setWav] = useState(false);
  const [perChapter, setPerChapter] = useState(false);
  const [est, setEst] = useState<StoryRenderEstimate | null>(null);
  const [data, setData] = useState<StoryRenders | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirm, setConfirm] = useState(false);
  const audio = useRef<HTMLAudioElement | null>(null);

  const rendering = story.status === "rendering" && story.task === "render";
  const storyBusy = isBusy(story.status);
  const locked = storyBusy || !!busy;
  const live = story.render;

  const loadSeq = useRef(0);
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      // While a job holds the story nothing can render: the estimate waits.
      const [e, r] = await Promise.all([
        storyBusy ? Promise.resolve(null) : api.storyRenderEstimate(story.id, { wav, per_chapter: perChapter }),
        api.storyRenders(story.id),
      ]);
      if (seq !== loadSeq.current) return;
      if (e) setEst(e);
      setData(r);
    } catch {
      /* the editor shows its own errors */
    }
  }, [story.id, wav, perChapter, storyBusy]);

  useEffect(() => {
    load();
  }, [load, story.script_version, story.status, story.updated_at, live?.step]);

  // Right after a Cancel the job is still stopping (its estimate says only
  // that): ask again every 2 s until it is free.
  const waiting = !!est && !est.can_render && est.waiting_only && !storyBusy;
  useEffect(() => {
    if (!waiting) return;
    const t = window.setTimeout(() => load(), 2000);
    return () => window.clearTimeout(t);
  }, [waiting, est, load]);

  const run = async (key: string, fn: () => Promise<unknown>, ok?: string) => {
    setBusy(key);
    try {
      await fn();
      if (ok) toast.success(ok);
    } catch (e) {
      toast.error(errorText(e, "Something went wrong"));
    } finally {
      setBusy(null);
      onChanged();
      load();
    }
  };

  const askRender = () => {
    if (dirty) {
      toast.error("Save or discard your changes first.");
      return;
    }
    setConfirm(true);
  };

  const go = () => {
    setConfirm(false);
    run("render", () => api.renderStory(story.id, { wav, per_chapter: perChapter }));
  };

  const cancel = () => run("cancel", () => api.cancelStory(story.id), "Cancelled");

  const seek = (t: number) => {
    const el = audio.current;
    if (!el) return;
    el.currentTime = t;
    void el.play().catch(() => {});
  };

  const done = data?.render ?? null;
  const made: Made | undefined = !data ? undefined : rendering ? "busy" : !done ? "" : done.outdated ? "old" : "ready";
  useEffect(() => {
    if (made !== undefined) onMade(made);
  }, [made, onMade]);
  const last = data?.last ?? null;
  const stopped = last && last.id !== done?.id && (last.status === "failed" || last.status === "cancelled") ? last : null;
  const m4a = done?.files.find((f) => f.format === "m4a") ?? null;
  const pct = live && live.blocks_total ? Math.round((live.blocks_done / live.blocks_total) * 100) : 0;
  const pctShown = live?.step === "mixing" ? Math.max(pct, 3) : live?.step && live.step !== "planning" ? 100 : 3;

  return (
    <section className="card p-3" aria-labelledby="render-h">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 id="render-h" className="text-sm font-semibold">
            Finished audio
          </h2>
          <p className="text-xs text-ink-400">
            Puts the voices, sounds and music together, with an even volume, into files you can listen to and download.
            Free.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <label className="tap text-xs inline-flex items-center gap-2">
            <input type="checkbox" checked={wav} disabled={locked} onChange={(e) => setWav(e.target.checked)} />
            Also a WAV (very large)
          </label>
          <label className="tap text-xs inline-flex items-center gap-2">
            <input
              type="checkbox"
              checked={perChapter}
              disabled={locked}
              onChange={(e) => setPerChapter(e.target.checked)}
            />
            Also a file per chapter
          </label>
          {rendering ? (
            <button type="button" className="btn-ghost" disabled={busy === "cancel"} onClick={cancel}>
              Cancel
            </button>
          ) : (
            <button
              type="button"
              className={done && !done.outdated ? "btn-ghost" : "btn-primary"}
              disabled={locked || !est || !est.can_render}
              onClick={askRender}
              title={est?.blocked || undefined}
            >
              {busy === "render" ? "Starting…" : done ? "Make it again ($0)" : "Make the audio ($0)"}
            </button>
          )}
        </div>
      </div>

      {est && !rendering && (
        <div className="mt-2 flex flex-col gap-1 text-xs">
          {est.blockers.length > 0 && (
            <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-amber-200">
              <p>
                {est.blockers.length} clip{est.blockers.length === 1 ? " isn't" : "s aren't"} ready yet:
              </p>
              <ul className="mt-1 flex flex-col gap-0.5">
                {est.blockers.slice(0, 8).map((b) => (
                  <li key={b.key}>
                    <button type="button" className="tap underline text-left" onClick={() => onShowClip(b.key)}>
                      {b.lines.length ? `line ${b.lines[0]}` : `the story's ${cueKindLabel(b.kind).toLowerCase()}`}
                      {b.speaker ? ` (${b.speaker})` : b.lines.length ? ` (${cueKindLabel(b.kind).toLowerCase()})` : ""}
                    </button>
                    : {b.reason}
                  </li>
                ))}
                {est.blockers.length > 8 && <li>…and {est.blockers.length - 8} more</li>}
              </ul>
              <p className="mt-1">Make them on the Voices step.</p>
            </div>
          )}
          {est.blockers.length === 0 && est.blocked && (
            <p className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-amber-200">
              {est.blocked}
            </p>
          )}
          {est.warnings.map((w) => (
            <p key={w} className="text-sky-300">
              {w}
            </p>
          ))}
          {est.flagged_used > 0 && (
            <p className="text-amber-300">
              {est.flagged_used} clip{est.flagged_used === 1 ? "" : "s"} marked to check will be used as{" "}
              {est.flagged_used === 1 ? "it is" : "they are"}.
            </p>
          )}
          {est.duration > 0 && (!done || done.outdated || !est.disk.ok || wav || perChapter) && (
            <p className="text-ink-400">
              About {fmtMinutes(est.duration)}, {est.chapters} chapter{est.chapters === 1 ? "" : "s"} · M4A about{" "}
              {fmtBytes(est.sizes.m4a)}, MP3 about {fmtBytes(est.sizes.mp3)}
              {wav ? `, WAV about ${fmtBytes(est.sizes.wav)}` : ""}
              {perChapter ? `, chapter files about ${fmtBytes(est.sizes.per_chapter)}` : ""}
              {!est.disk.ok
                ? ` · not enough disk space (about ${fmtBytes(est.disk.needed)} needed, ${fmtBytes(est.disk.free)} free)`
                : ""}
            </p>
          )}
        </div>
      )}

      {rendering && (
        <div className="mt-3" aria-live="polite">
          <div className="flex justify-between text-xs text-ink-300">
            <span>{stepLabel(live?.step ?? "", live?.chapter ?? 0)}</span>
            <span className="text-ink-400">You can leave this page. Making it again is free.</span>
          </div>
          <div className="mt-1 h-2 rounded bg-ink-800 overflow-hidden">
            <div className="h-full bg-violet-500 transition-all" style={{ width: `${pctShown}%` }} />
          </div>
        </div>
      )}

      {stopped && !rendering && (
        <p className="mt-2 text-xs text-ink-300">
          The last try {stopped.status === "cancelled" ? "was cancelled" : "stopped"}
          {stopped.error ? `: ${stopped.error}` : "."}
        </p>
      )}

      {done && m4a && (
        <div className="mt-3 border-t border-ink-800 pt-3">
          {done.outdated && (
            <p className="mb-2 rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-2 text-xs text-sky-200">
              The story changed since this audio was made. Make it again to hear the changes.
            </p>
          )}
          <div className="flex flex-wrap items-center gap-3 text-xs text-ink-300">
            <span>{fmtClock(done.duration)}</span>
            {done.created_at && (
              <span>
                Made {new Date(done.created_at + "Z").toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}
              </span>
            )}
            {done.loudness?.out?.I != null && (
              <span title={`Aims at ${done.loudness.target_I} LUFS, with peaks under ${done.loudness.target_TP} dBTP`}>
                Loudness {done.loudness.out.I.toFixed(0)} LUFS
              </span>
            )}
          </div>
          <audio ref={audio} key={done.id} controls preload="metadata" className="mt-2 w-full" src={api.renderFileUrl(m4a.url)} />
          {done.chapters.length > 0 && (
            <ol className="mt-2 flex flex-col gap-1 pointer-coarse:gap-0 text-sm">
              {done.chapters.map((c) => (
                <li key={`${c.index}-${c.start}`} className="flex flex-wrap items-center gap-2">
                  <button type="button" className="tap underline text-ink-200 tabular-nums" aria-label={`Play from ${fmtClock(c.start)}, ${c.title}`} onClick={() => seek(c.start)}>
                    {fmtClock(c.start)}
                  </button>
                  <span className="text-ink-300">{c.title}</span>
                  <span className="text-ink-400">{fmtClock(c.end - c.start)}</span>
                </li>
              ))}
            </ol>
          )}
          <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
            {done.files.map((f) => (
              <a key={f.format} className="btn-ghost text-xs" href={downloadHref(f)} download={saveName(story.title, f)}>
                Download {f.format.toUpperCase()} · {fmtBytes(f.bytes)}
              </a>
            ))}
            {done.chapters_txt && (
              <a className="tap underline text-ink-300" href={api.renderFileUrl(done.chapters_txt.url)} target="_blank" rel="noreferrer">
                Chapter times (text)
              </a>
            )}
          </div>
          {done.chapter_files.length > 0 && (
            <details className="mt-2 text-xs">
              <summary className="cursor-pointer py-2 text-ink-300">Chapter files</summary>
              <ul className="mt-1 flex flex-col gap-1">
                {done.chapter_files.map((f) => (
                  <li key={`${f.format}-${f.chapter}`} className="flex flex-wrap items-center gap-2">
                    <a className="tap underline text-ink-200" href={downloadHref(f)} download={saveName(story.title, f)}>
                      {f.chapter}. {f.title} ({f.format.toUpperCase()})
                    </a>
                    <span className="text-ink-400">
                      {fmtBytes(f.bytes)} · {fmtClock(f.duration)}
                    </span>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}

      {confirm && est && (
        <Dialog onClose={() => setConfirm(false)} title="Make the finished audio?">
          <p className="text-sm text-ink-300">
            The clips already made are put together with an even volume and saved as M4A and MP3
            {wav ? ", WAV" : ""}
            {perChapter ? ", with a file per chapter" : ""}. Nothing is paid for: no voice or sound is made again.
            {done ? " This replaces the audio you have now." : ""}
          </p>
          {est.flagged_used > 0 && (
            <p className="text-sm mt-2 text-amber-300">
              {est.flagged_used} clip{est.flagged_used === 1 ? "" : "s"} marked to check will be used as{" "}
              {est.flagged_used === 1 ? "it is" : "they are"}.
            </p>
          )}
          <p className="text-sm mt-3">
            Price: <strong className="text-ink-100">$0.00</strong> · about {fmtMinutes(est.duration)}, {est.chapters}{" "}
            chapter{est.chapters === 1 ? "" : "s"}.
          </p>
          <div className="mt-4 flex justify-end gap-2">
            <button type="button" className="btn-ghost" onClick={() => setConfirm(false)}>
              Not now
            </button>
            <button type="button" className="btn-primary" onClick={go}>
              Make the audio ($0)
            </button>
          </div>
        </Dialog>
      )}
    </section>
  );
}
