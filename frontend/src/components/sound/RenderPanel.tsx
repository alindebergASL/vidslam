"use client";
import clsx from "clsx";
import { useCallback, useEffect, useRef, useState } from "react";
import { Dialog } from "@/components/Dialog";
import { useToast } from "@/components/Toaster";
import { fmtMinutes } from "@/components/sound/shared";
import {
  api,
  errorText,
  type SoundStory,
  type StoryRender,
  type StoryRenderEstimate,
  type StoryRenderFormat,
  type StoryRenders,
} from "@/lib/api";

const FORMATS: { id: StoryRenderFormat; label: string; hint: string }[] = [
  { id: "m4a", label: "M4A", hint: "AAC 192k, with chapter markers (podcast and audiobook apps)" },
  { id: "mp3", label: "MP3", hint: "192k, with chapter markers" },
  { id: "wav", label: "WAV", hint: "24-bit, large; chapter times in chapters.txt" },
];

export function fmtBytes(n: number | null | undefined): string {
  if (!n) return "";
  if (n < 1024 * 1024) return `${Math.max(1, Math.round(n / 1024))} KB`;
  return `${(n / (1024 * 1024)).toFixed(n < 100 * 1024 * 1024 ? 1 : 0)} MB`;
}

export function fmtClock(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

/**
 * The finished story: Render mixes the clips already made (free), masters
 * them to the style's loudness and exports M4A, MP3 or WAV with chapter
 * markers. Shows what blocks a render (clips not made yet), the progress
 * chapter by chapter with Cancel / Resume, then a player with the chapters
 * to seek to and the downloads.
 */
export function RenderPanel({
  story,
  dirty,
  onChanged,
}: {
  story: SoundStory;
  /** Unsaved edits in the editor: nothing is rendered from them. */
  dirty: boolean;
  onChanged: () => void;
}) {
  const toast = useToast();
  const [format, setFormat] = useState<StoryRenderFormat>("m4a");
  const [perChapter, setPerChapter] = useState(false);
  const [est, setEst] = useState<StoryRenderEstimate | null>(null);
  const [data, setData] = useState<StoryRenders | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [shown, setShown] = useState<number | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);

  const rendering = story.status === "rendering" && story.task === "render";
  const otherJob = (story.status === "scripting" || story.status === "generating") && !rendering;
  const live = story.render;

  const loadSeq = useRef(0);
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const [e, r] = await Promise.all([api.storyRenderEstimate(story.id, format), api.storyRenders(story.id)]);
      if (seq !== loadSeq.current) return;
      setEst(e);
      setData(r);
    } catch {
      /* the editor shows its own errors */
    }
  }, [story.id, format]);

  useEffect(() => {
    load();
  }, [load, story.script_version, story.status, story.updated_at, live?.done, story.clips.done]);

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
    run("render", () => api.renderStory(story.id, { format, per_chapter: perChapter }));
  };

  const cancel = () => run("cancel", () => api.cancelStory(story.id), "Cancelled");
  const resume = () => run("resume", () => api.resumeStory(story.id, "render"));

  const done = (data?.renders ?? []).filter((r) => r.status === "completed");
  const current: StoryRender | null = done.find((r) => r.id === shown) ?? done[0] ?? null;
  const last = data?.renders[0] ?? null;
  const stopped = last && (last.status === "failed" || last.status === "cancelled") ? last : null;
  const pct = live && live.total ? Math.round((live.done / live.total) * 100) : 0;
  const locked = rendering || otherJob || !!busy;

  const seek = (t: number) => {
    const el = audio.current;
    if (!el) return;
    el.currentTime = t;
    void el.play().catch(() => {});
  };

  return (
    <section className="card p-3 mb-4" aria-labelledby="render-h">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 id="render-h" className="text-sm font-semibold">
            Render
          </h2>
          <p className="text-xs text-ink-400">
            Mixes the clips already made, evens out the volume for the style and exports the story. Free.
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <label className="text-xs flex flex-col gap-1">
            <span className="text-ink-400">Format</span>
            <select
              className="input text-xs"
              value={format}
              disabled={locked}
              onChange={(e) => setFormat(e.target.value as StoryRenderFormat)}
            >
              {FORMATS.map((f) => (
                <option key={f.id} value={f.id} title={f.hint}>
                  {f.label}
                </option>
              ))}
            </select>
          </label>
          <label className="text-xs inline-flex items-center gap-1 pb-2">
            <input type="checkbox" checked={perChapter} disabled={locked} onChange={(e) => setPerChapter(e.target.checked)} />
            A file per chapter too
          </label>
          {rendering ? (
            <button type="button" className="btn-ghost" disabled={busy === "cancel"} onClick={cancel}>
              Cancel
            </button>
          ) : (
            <>
              {data?.can_resume && stopped && (
                <button type="button" className="btn-ghost" disabled={locked} onClick={resume}>
                  Resume render
                </button>
              )}
              <button
                type="button"
                className="btn-primary"
                disabled={locked || !est || !est.can_render}
                onClick={askRender}
                title={est?.blocked || undefined}
              >
                {busy === "render" ? "Starting…" : "Render ($0)"}
              </button>
            </>
          )}
        </div>
      </div>

      {est && !est.can_render && !rendering && (
        <p className="mt-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          {est.blocked}
        </p>
      )}
      {est && est.can_render && (
        <p className="mt-2 text-xs text-ink-400">
          {est.chapters} chapter{est.chapters === 1 ? "" : "s"} · about {fmtMinutes(est.duration)}
          {est.reuses_master
            ? " · already mixed: only the export is made"
            : est.chapters_mixed
              ? ` · ${est.chapters_mixed} chapter${est.chapters_mixed === 1 ? "" : "s"} already mixed`
              : ""}
          {est.flagged ? ` · ${est.flagged} flagged clip${est.flagged === 1 ? "" : "s"} used as they are` : ""}
        </p>
      )}

      {rendering && (
        <div className="mt-3" aria-live="polite">
          <div className="flex justify-between text-xs text-ink-300">
            <span>
              {live?.stage === "mastering"
                ? "Mastering…"
                : live?.stage === "exporting"
                  ? "Exporting…"
                  : live?.total
                    ? `Mixing chapter ${Math.min(live.done + 1, live.total)} of ${live.total}`
                    : "Starting…"}
            </span>
            <span className="text-ink-400">Chapters already mixed are kept if you cancel.</span>
          </div>
          <div className="mt-1 h-2 rounded bg-ink-800 overflow-hidden">
            <div className="h-full bg-violet-500 transition-all" style={{ width: `${Math.max(pct, 3)}%` }} />
          </div>
        </div>
      )}

      {stopped && !rendering && (
        <p className="mt-2 text-xs text-ink-300">
          The last render {stopped.status === "cancelled" ? "was cancelled" : "stopped"}
          {stopped.error ? `: ${stopped.error}` : "."}
        </p>
      )}

      {current && current.url && (
        <div className="mt-3 border-t border-ink-800 pt-3">
          <div className="flex flex-wrap items-center gap-2 text-xs text-ink-300">
            {done.length > 1 && (
              <select
                className="input text-xs"
                aria-label="Render"
                value={current.id}
                onChange={(e) => setShown(Number(e.target.value))}
              >
                {done.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.format.toUpperCase()} · {r.created_at ? new Date(r.created_at + "Z").toLocaleString() : `#${r.id}`}
                  </option>
                ))}
              </select>
            )}
            <span className="font-semibold text-ink-100">{current.format.toUpperCase()}</span>
            {current.duration ? <span>{fmtClock(current.duration)}</span> : null}
            {current.size ? <span>{fmtBytes(current.size)}</span> : null}
            {current.loudness?.I != null && (
              <span title={`Target ${current.loudness.target_I} LUFS, peaks under ${current.loudness.target_TP} dBTP`}>
                {current.loudness.I.toFixed(1)} LUFS
              </span>
            )}
            {current.current === false && <span className="text-sky-300">from an older version of the script</span>}
            <a className="btn-ghost text-xs" href={api.renderFileUrl(current.url, true)}>
              Download
            </a>
          </div>
          {current.format !== "wav" || (current.size ?? 0) < 400 * 1024 * 1024 ? (
            <audio
              ref={audio}
              key={current.id}
              controls
              preload="metadata"
              className="mt-2 w-full"
              src={api.renderFileUrl(current.url)}
            />
          ) : (
            <p className="mt-2 text-xs text-ink-400">This WAV is too large to play here; download it instead.</p>
          )}
          {current.chapters.length > 0 && (
            <ol className="mt-2 flex flex-col gap-1 text-xs">
              {current.chapters.map((c) => {
                const file = current.files.find((f) => f.kind === "chapter" && f.chapter === c.index);
                return (
                  <li key={c.index} className="flex flex-wrap items-center gap-2">
                    <button type="button" className="underline text-ink-200" onClick={() => seek(c.start)}>
                      {fmtClock(c.start)}
                    </button>
                    <span className={clsx("text-ink-300")}>{c.title}</span>
                    <span className="text-ink-500">{fmtClock(c.end - c.start)}</span>
                    {file && (
                      <a className="underline text-ink-400" href={api.renderFileUrl(file.url, true)}>
                        {file.name} ({fmtBytes(file.size)})
                      </a>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
          {current.files
            .filter((f) => f.kind === "chapters")
            .map((f) => (
              <a key={f.name} className="mt-1 inline-block text-xs underline text-ink-400" href={api.renderFileUrl(f.url, true)}>
                {f.name}
              </a>
            ))}
        </div>
      )}

      {confirm && est && (
        <Dialog onClose={() => setConfirm(false)} title="Render the story?">
          <p className="text-sm text-ink-300">
            The clips already made are mixed chapter by chapter, evened out to the style&apos;s loudness and exported as{" "}
            {format.toUpperCase()}
            {perChapter ? ", with a file per chapter" : ""}. Nothing is paid for: no voice or sound is made again.
          </p>
          <p className="text-sm mt-3">
            Price: <strong className="text-ink-100">$0.00</strong> · {est.chapters} chapter{est.chapters === 1 ? "" : "s"},
            about {fmtMinutes(est.duration)}.
          </p>
          <div className="mt-4 flex justify-end gap-2">
            <button type="button" className="btn-ghost" onClick={() => setConfirm(false)}>
              Not now
            </button>
            <button type="button" className="btn-primary" onClick={go}>
              Render ($0)
            </button>
          </div>
        </Dialog>
      )}
    </section>
  );
}
