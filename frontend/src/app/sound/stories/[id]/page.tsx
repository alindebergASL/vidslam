"use client";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import { Dialog } from "@/components/Dialog";
import { useEvents } from "@/components/NotificationsProvider";
import { useToast } from "@/components/Toaster";
import { BackgroundPanel } from "@/components/sound/BackgroundPanel";
import { Fold, NextStep, StepBar } from "@/components/sound/Steps";
import { ClipsPanel } from "@/components/sound/ClipsPanel";
import { RenderPanel } from "@/components/sound/RenderPanel";
import { VideoPanel } from "@/components/sound/VideoPanel";
import { VoicesPanel } from "@/components/sound/VoicesPanel";
import {
  DiffView,
  ADULT_ENHANCE_ACTION,
  ENHANCE_ACTIONS,
  PriceNote,
  ScriptView,
  StoryStatus,
  fmtMinutes,
  isBusy,
  usd,
} from "@/components/sound/shared";
import { spliceCodePoints, toCodePoints } from "@/lib/textOffsets";
import { lengthenDefault } from "@/lib/lengthenDefault";
import { madeLabel, startStep, stepDone, stepOf, type Made, type StepsMade, type StoryStep } from "@/lib/storySteps";
import { usePoll } from "@/lib/usePoll";
import {
  api,
  errorText,
  type CallPrice,
  type SoundConfig,
  type SoundStory,
  type StoryEnhanceAction,
  type StoryEnhanceScope,
  type StoryEstimate,
} from "@/lib/api";

export default function StoryEditorPage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

/** A rewrite on screen: where it goes, what was there, and what it says. */
type Proposal = { start: number; end: number; before: string; after: string; version: number; fromJob: boolean };

function Inner() {
  const params = useParams<{ id: string }>();
  const id = Number(params?.id);
  const toast = useToast();

  const [story, setStory] = useState<SoundStory | null>(null);
  const [notFound, setNotFound] = useState(false);
  // A first load that failed for another reason than 404: shown with a
  // Retry, never an endless "Loading…".
  const [loadError, setLoadError] = useState("");
  const [dismissError, setDismissError] = useState("");
  const [cfg, setCfg] = useState<SoundConfig | null>(null);
  const [text, setText] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [est, setEst] = useState<StoryEstimate | null>(null);
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [undo, setUndo] = useState<{ text: string; after: string } | null>(null);
  // What each step's panel found, and the step on screen: the one the address
  // asks for (?step=), else where the work was when the page opened.
  const [clips, setClips] = useState<StepsMade["clips"]>();
  const [audio, setAudio] = useState<Made>();
  const [video, setVideo] = useState<{ made: Made; href: string | null }>();
  const asked = stepOf(useSearchParams()?.get("step"));
  const [opened, setOpened] = useState<StoryStep | null>(null);
  const top = useRef<HTMLDivElement | null>(null);
  const [confirm, setConfirm] = useState<null | { title: string; body: string; price?: CallPrice; go: () => void }>(
    null
  );
  const area = useRef<HTMLTextAreaElement | null>(null);
  const sel = useRef<{ start: number; end: number }>({ start: 0, end: 0 });
  // A selection is only good for the text it was made in: a new text (a
  // save, the writer's chapter, a reload) or a newly mounted editor (Edit,
  // or the writer finishing) forgets it, so a paid Enhance never goes to
  // old offsets.
  const scriptVersion = story?.script_version;
  const editorShown = editing && story?.status !== "scripting";
  useEffect(() => {
    sel.current = { start: 0, end: 0 };
  }, [text, scriptVersion, editorShown]);

  const dirty = !!story && text !== story.script_text;
  const dirtyRef = useRef(false);
  dirtyRef.current = dirty;
  // The script_version the text in the editor was loaded from: a save of
  // edits made before a newer version (the writer's) is a 409, never a
  // silent overwrite.
  const baseVersion = useRef<number | null>(null);

  const reload = useCallback(async () => {
    try {
      const s = await api.getStory(id);
      setStory(s);
      setLoadError("");
      // Never overwrite edits in progress.
      if (!dirtyRef.current) {
        setText(s.script_text);
        baseVersion.current = s.script_version;
      }
    } catch (e) {
      if (String(errorText(e, "")).startsWith("404") || (e as { status?: number })?.status === 404) setNotFound(true);
      else setLoadError(errorText(e, "The story couldn't be loaded."));
    }
  }, [id]);

  useEffect(() => {
    if (!Number.isFinite(id)) return;
    reload();
    api.soundConfig().then(setCfg).catch(() => {});
  }, [id, reload]);

  const scripting = story?.status === "scripting";
  const locked = isBusy(story?.status);
  const poke = usePoll(reload, { enabled: locked, interval: 2500 });
  useEvents({ kind: "sound_story", entity_id: id }, () => poke());

  const made: StepsMade = { script: (story?.parsed.voiced_chars ?? 0) > 0, clips, audio, video: video?.made };
  const start = story ? startStep(story.status, made) : null;
  const loaded = !!story;
  useEffect(() => {
    if (start) setOpened((now) => now ?? start);
  }, [start]);
  useEffect(() => {
    // A panel that can't load never holds the page back.
    if (!loaded) return;
    const t = window.setTimeout(() => setOpened((now) => now ?? "write"), 4000);
    return () => window.clearTimeout(t);
  }, [loaded]);
  const step = asked ?? opened;
  const go = (s: StoryStep) => {
    // Each step is its own stop for the back button; nothing on it is lost.
    if (s !== step) window.history.pushState(null, "", `?step=${s}`);
    const el = top.current;
    if (el && el.getBoundingClientRect().top < parseFloat(getComputedStyle(el).scrollMarginTop)) el.scrollIntoView({ block: "start" });
  };

  // Leaving the page with unsaved text asks first: closing or reloading it,
  // and links to other pages (the browser's own back button can't be held).
  useEffect(() => {
    if (!dirty) return;
    const unload = (e: BeforeUnloadEvent) => e.preventDefault();
    const click = (e: MouseEvent) => {
      const a = e.target instanceof Element ? e.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!a || a.target || a.hasAttribute("download") || a.pathname === window.location.pathname) return;
      if (window.confirm("Your changes to the script aren't saved. Leave without saving them?")) return;
      e.preventDefault();
      e.stopPropagation();
    };
    window.addEventListener("beforeunload", unload);
    document.addEventListener("click", click, true);
    return () => {
      window.removeEventListener("beforeunload", unload);
      document.removeEventListener("click", click, true);
    };
  }, [dirty]);

  // The price bar: what writing (or resuming) and generating would cost.
  const version = story?.script_version;
  const status = story?.status;
  useEffect(() => {
    if (!story) return;
    api
      .storyEstimate({ story_id: story.id })
      .then(setEst)
      .catch(() => setEst(null));
  }, [story?.id, version, status]);

  // A finished Enhance job: show its before/after once.
  const job = story?.enhance;
  useEffect(() => {
    if (!job || job.status !== "ready" || proposal) return;
    setProposal({
      start: job.start,
      end: job.end,
      before: job.before,
      after: job.after,
      version: job.script_version,
      fromJob: true,
    });
  }, [job?.status, job?.after]);

  // Resolves true when `fn` worked (an error is shown and gives false).
  const run = async (key: string, fn: () => Promise<unknown>, ok?: string): Promise<boolean> => {
    setBusy(key);
    try {
      await fn();
      if (ok) toast.success(ok);
      return true;
    } catch (e) {
      toast.error(errorText(e, "Something went wrong"));
      return false;
    } finally {
      setBusy(null);
      reload();
    }
  };

  if (notFound)
    return (
      <div className="p-8">
        Story not found.{" "}
        <Link href="/sound" className="underline">
          Back to Sound Studio
        </Link>
      </div>
    );
  if (!story && loadError)
    return (
      <div className="p-8" role="alert">
        {loadError}{" "}
        <button type="button" className="underline" onClick={() => reload()}>
          Retry
        </button>
      </div>
    );
  if (!story) return <div className="p-8 text-ink-400">Loading…</div>;

  const parsed = story.parsed;
  const hasLines = parsed.voiced_chars > 0;
  const w = story.writer;
  const writing = scripting && story.task === "writer";
  const enhancing = scripting && story.task === "enhance";
  // Work, or its Resume button, that sits on another step.
  const elsewhere: { step: StoryStep; text: string } | null =
    story.status === "rendering"
      ? { step: "audio", text: "The audio is being made." }
      : story.status === "generating"
        ? { step: "voices", text: "The voices are being made." }
        : story.clips.can_resume
          ? { step: "voices", text: "The voices aren't all made yet. You can carry on where they stopped." }
          : null;

  const save = (next = text, msg = "Saved") =>
    run(
      "save",
      async () => {
        const s = await api.updateStory(story.id, {
          script_text: next,
          script_version: baseVersion.current ?? story.script_version,
        });
        setStory(s);
        setText(s.script_text);
        baseVersion.current = s.script_version;
      },
      msg
    );

  const askWrite = () => {
    if (dirty) {
      toast.error("Save or discard your changes first, then write.");
      return;
    }
    const price = est?.write;
    setConfirm({
      title: hasLines ? "Write the story again?" : "Write this story?",
      body: hasLines
        ? "The writer replaces the current script with a new one, chapter by chapter."
        : "The writer plans the story, then writes it chapter by chapter. You can cancel at any time and keep the chapters already written.",
      price,
      go: () =>
        run("write", async () => {
          await api.writeStory(story.id, hasLines);
        }),
    });
  };

  const askResume = () => {
    if (dirty) {
      toast.error("Save or discard your changes first, then resume.");
      return;
    }
    setConfirm({
      title: "Resume writing?",
      body: `The ${w.chapters_done} finished chapter${w.chapters_done === 1 ? "" : "s"} stay; the writer continues with the next one.`,
      price: est?.write,
      go: () =>
        run("resume", async () => {
          await api.resumeStory(story.id, "writer");
        }),
    });
  };

  const cancel = () =>
    run(
      "cancel",
      async () => {
        await api.cancelStory(story.id);
      },
      "Cancelled"
    );

  // ---------- Enhance ----------

  const enhance = async (action: StoryEnhanceAction, scope: StoryEnhanceScope, opts: { chapterLine?: number; minutes?: number }) => {
    if (dirty) {
      toast.error("Save your changes first, then rewrite.");
      return;
    }
    const body: Parameters<typeof api.enhanceStory>[1] = {
      action,
      scope,
      script_version: story.script_version,
      minutes: opts.minutes,
    };
    if (scope === "selection") {
      const { start, end } = sel.current;
      if (end <= start) {
        toast.error("Select some of the script first (in Edit), or pick a chapter or the whole story.");
        return;
      }
      // The textarea counts UTF-16 units; the API counts code points.
      body.start = toCodePoints(story.script_text, start);
      body.end = toCodePoints(story.script_text, end);
      body.text = story.script_text.slice(start, end);
    } else if (scope === "chapter") {
      body.chapter_line = opts.chapterLine;
    }
    const go = () =>
      run("enhance", async () => {
        const r = await api.enhanceStory(story.id, body);
        if (r.mode === "sync")
          setProposal({ start: r.start, end: r.end, before: r.before, after: r.after, version: r.script_version, fromJob: false });
        else toast.info("Rewriting in the background; the before and after show here when it's ready.");
      });
    if (scope === "story") {
      // The price before Enhance-all.
      try {
        const e = await api.storyEstimate({ story_id: story.id, enhance_scope: "story" });
        setConfirm({
          title: "Rewrite the whole story?",
          body: "Each chapter is rewritten in turn and checked. You see the before/after and choose whether to use it.",
          price: e.enhance,
          go,
        });
      } catch (e) {
        toast.error(errorText(e, "Couldn't price this"));
      }
      return;
    }
    go();
  };

  const useIt = async () => {
    if (!proposal) return;
    if (dirty) {
      toast.error("Save or discard your edits first: the rewrite is applied to the saved script.");
      return;
    }
    if (proposal.version !== story.script_version) {
      toast.error("The script changed since this rewrite was made; ask for it again.");
      return;
    }
    const before = story.script_text;
    // proposal.start/end are code points (the API's offsets).
    const next = spliceCodePoints(before, proposal.start, proposal.end, proposal.after);
    // A save that failed keeps the proposal (it was paid for).
    if (!(await save(next, "Rewrite used"))) return;
    setUndo({ text: before, after: next });
    if (proposal.fromJob) await api.dismissStoryEnhance(story.id).catch(() => {});
    setProposal(null);
  };

  const keepMine = async () => {
    if (proposal?.fromJob) await api.dismissStoryEnhance(story.id).catch(() => {});
    setProposal(null);
    reload();
  };

  // The failed-Enhance banner shows only with no proposal, so keepMine
  // (which forgets a job's proposal) would leave it on the server.
  const dismissFailed = async () => {
    setDismissError("");
    try {
      await api.dismissStoryEnhance(story.id);
    } catch (e) {
      // A 409 (the story is busy) says why the notice stays; show it.
      setDismissError(e instanceof Error ? e.message : "Couldn't dismiss it.");
    }
    reload();
  };

  const doUndo = async () => {
    if (!undo) return;
    if (!(await save(undo.text, "Undone"))) return;
    setUndo(null);
  };

  /** From what blocks the audio to its clip, on the Voices step. */
  const showClip = (key: string) => {
    go("voices");
    window.setTimeout(() => {
      const el = document.getElementById(`clip-${key}`);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
      else toast.info("Choose “Every chapter” in the clip list to see this clip.");
    }, 100);
  };

  const discard = () => {
    setText(story.script_text);
    baseVersion.current = story.script_version;
  };

  const jumpTo = (line: number) => {
    const el = document.getElementById(`story-line-${line}`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    if (editing && area.current) {
      const lines = text.split("\n");
      const pos = lines.slice(0, line - 1).reduce((n, l) => n + l.length + 1, 0);
      area.current.focus();
      area.current.setSelectionRange(pos, pos);
    }
  };

  return (
    <div className="p-4 sm:p-8 max-w-7xl">
      <nav className="text-sm text-ink-400 mb-3">
        <Link href="/sound" className="tap hover:underline">
          Sound Studio
        </Link>{" "}
        / Story
      </nav>
      <header className="flex flex-wrap items-start justify-between gap-3 mb-4">
        <div className="min-w-0">
          <h1 className="sr-only">{story.title || "Untitled story"}</h1>
          <TitleEdit story={story} onSaved={setStory} busy={locked} />
          <div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-ink-400">
            <StoryStatus status={story.status} task={story.task} made={video?.href ? "video" : audio ? "audio" : ""} />
            <span>
              About {fmtMinutes(parsed.est_seconds)} (goal: {story.target_minutes} min) · {parsed.words.toLocaleString()} words ·{" "}
              {parsed.sfx} sound cue{parsed.sfx === 1 ? "" : "s"}
            </span>
          </div>
        </div>
      </header>

      {story.error && !scripting && (
        <p role="alert" className="mb-4 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-200">
          {story.error}
        </p>
      )}

      {writing && (
        <div className="mb-4 card p-3" aria-live="polite">
          <div className="flex items-center justify-between gap-3 text-sm">
            <span>{w.chapters ? `Writing chapter ${Math.min(w.chapters_done + 1, w.chapters)} of ${w.chapters}` : "Planning the story…"}</span>
            <button type="button" className="btn-ghost" disabled={busy === "cancel"} onClick={cancel}>
              Cancel
            </button>
          </div>
          <p className="text-xs text-ink-300">Finished chapters are kept if you cancel.</p>
          <div className="mt-2 h-2 rounded bg-ink-800 overflow-hidden">
            <div
              className="h-full bg-violet-500 transition-all"
              style={{ width: `${w.chapters ? Math.round((w.chapters_done / w.chapters) * 100) : 4}%` }}
            />
          </div>
        </div>
      )}
      {enhancing && (
        <div className="mb-4 card p-3 text-sm flex items-center justify-between gap-3" aria-live="polite">
          <span>
            Rewriting{story.enhance?.total ? ` (part ${Math.min((story.enhance.done ?? 0) + 1, story.enhance.total)} of ${story.enhance.total})` : ""}…
          </span>
          <button type="button" className="btn-ghost" disabled={busy === "cancel"} onClick={cancel}>
            Cancel
          </button>
        </div>
      )}
      {story.enhance && story.enhance.status === "failed" && !proposal && (
        <div className="mb-4 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-200 flex justify-between gap-3">
          <span>
            {story.enhance.error || "The rewrite stopped."}
            {dismissError && <span className="block text-xs mt-1">{dismissError}</span>}
          </span>
          <button type="button" className="tap underline" onClick={dismissFailed}>
            Dismiss
          </button>
        </div>
      )}

      <CostBar est={est} story={story} />

      <div ref={top} className="scroll-mt-12 md:scroll-mt-0" />
      <StepBar
        step={step}
        made={made}
        publishHref={video?.href ?? null}
        onStep={go}
        onNoVideo={() => toast.info("Make the video first, then you can publish it.")}
      />

      {step !== null && step !== "write" && (dirty || proposal) && (
        <div className="mb-4 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-100 flex flex-wrap items-center justify-between gap-2">
          <span>{dirty ? "The script has unsaved changes." : "A suggested rewrite is ready to look at."}</span>
          <button type="button" className="btn-ghost" onClick={() => go("write")}>
            Open the script
          </button>
        </div>
      )}
      {step !== null && elsewhere && step !== elsewhere.step && (
        <div className="mb-4 rounded-lg border border-ink-700 bg-ink-900/70 px-3 py-2 text-sm text-ink-200 flex flex-wrap items-center justify-between gap-2">
          <span>{elsewhere.text}</span>
          <button type="button" className="btn-ghost" onClick={() => go(elsewhere.step)}>
            {elsewhere.step === "voices" ? "Go to Voices" : "Go to Audio"}
          </button>
        </div>
      )}
      {step === null && <p className="text-sm text-ink-300">Loading…</p>}

      {/* Every step stays on the page, so what is typed or chosen in one is
          still there after looking at another. */}
      <div hidden={step !== "voices"}>
        <div className="grid gap-4 lg:grid-cols-[18rem_1fr] items-start">
          <aside className="flex flex-col gap-3">
            <VoicesPanel story={story} config={cfg} disabled={locked} onSaved={setStory} />
            <BackgroundPanel story={story} disabled={locked} onSaved={setStory} />
          </aside>
          <ClipsPanel story={story} dirty={dirty} onChanged={reload} onMade={setClips} />
        </div>
        <NextStep to="audio" label="Next: the finished audio" ready={stepDone("voices", made)} onStep={go} />
      </div>

      <div hidden={step !== "audio"}>
        <RenderPanel story={story} dirty={dirty} onChanged={reload} onMade={setAudio} onShowClip={showClip} />
        <NextStep to="video" label="Next: the video" ready={audio === "ready"} onStep={go} />
      </div>

      <div hidden={step !== "video"}>
        <VideoPanel story={story} dirty={dirty} onMade={setVideo} />
      </div>

      <div hidden={step !== "write"}>
        <div className="mb-3 flex flex-wrap items-center gap-2 empty:hidden">
          {!scripting && story.can_resume && (
            <button type="button" className="btn-primary" disabled={!!busy || locked} onClick={askResume}>
              Resume writing
            </button>
          )}
          {!scripting && !story.can_resume && story.premise.trim() && (
            <button type="button" className={hasLines ? "btn-ghost" : "btn-primary"} disabled={!!busy || locked} onClick={askWrite}>
              {hasLines ? "Write again" : "Write it for me"}
              {est ? ` (${usd(est.write.cost)})` : ""}
            </button>
          )}
          {!!story.writer.model && hasLines && (
            <span className="text-xs text-ink-400">
              Written by {story.writer.model.split("/").pop()}
              {cfg?.adult_mode && story.writer.child
                ? ", not the adult writer: the story mentions a child or what may be a young age."
                : "."}
            </span>
          )}
        </div>
      <div className="grid gap-4 lg:grid-cols-[16rem_1fr]">
        <aside className="flex flex-col gap-3">
          <Fold title="Chapters" note={parsed.chapters.length ? String(parsed.chapters.length) : "none yet"}>
            {parsed.chapters.length === 0 ? (
              <p className="text-xs text-ink-400">No chapters yet.</p>
            ) : (
              <ol className="flex flex-col gap-1 text-sm">
                {parsed.chapters.map((c) => (
                  <li key={c.index}>
                    <button
                      type="button"
                      className="flex min-h-11 w-full items-center justify-between gap-2 text-left hover:text-violet-300"
                      onClick={() => jumpTo(c.line)}
                    >
                      <span className="min-w-0">{c.title || "Opening"}</span>
                      <span className="shrink-0 text-xs text-ink-400">about {fmtMinutes(c.est_seconds)}</span>
                    </button>
                  </li>
                ))}
              </ol>
            )}
          </Fold>
          <Fold title="Characters" note={parsed.cast.map((c) => c.name).join(", ") || "only the narrator"}>
            {parsed.cast.length === 0 ? (
              <p className="text-xs text-ink-400">Only the narrator.</p>
            ) : (
              <ul className="flex flex-col gap-2 text-xs">
                {parsed.cast.map((c) => (
                  <li key={c.name}>
                    <span className="font-semibold text-amber-200">{c.name}</span>
                    {c.pan ? <span className="text-ink-400"> [{c.pan}]</span> : null}
                    {c.description ? <span className="block text-ink-400">{c.description}</span> : null}
                  </li>
                ))}
              </ul>
            )}
          </Fold>
          {parsed.warnings.length > 0 && (
            <Fold
              title={`${parsed.warnings.length} thing${parsed.warnings.length === 1 ? "" : "s"} to check in the script`}
              tone="text-amber-300"
              startOpen
            >
              <ul className="flex flex-col gap-1 text-xs text-amber-200">
                {parsed.warnings.slice(0, 30).map((wn, i) => (
                  <li key={i}>
                    <button type="button" className="tap text-left hover:underline" onClick={() => jumpTo(wn.line)}>
                      Line {wn.line}: {wn.message}
                    </button>
                  </li>
                ))}
              </ul>
            </Fold>
          )}
          <EnhanceMenu
            disabled={locked || !!busy || !hasLines}
            chapters={parsed.chapters}
            storySeconds={parsed.est_seconds}
            maxMinutes={cfg?.max_minutes ?? 90}
            adult={!!cfg?.adult_mode}
            onRun={enhance}
          />
          {undo && text === undo.after && (
            <button type="button" className="btn-ghost" onClick={doUndo}>
              Undo the rewrite
            </button>
          )}
        </aside>

        <section className="card p-3 min-w-0" aria-label="Script">
          {proposal && (
            <section className="mb-4 rounded-lg border border-violet-500/40 p-3" aria-label="Suggested rewrite">
              <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                <h2 className="text-sm font-semibold">Suggested rewrite</h2>
                <div className="flex gap-2">
                  <button type="button" className="btn-primary" disabled={busy === "save"} onClick={useIt}>
                    Use it
                  </button>
                  <button type="button" className="btn-ghost" onClick={keepMine}>
                    Keep mine
                  </button>
                </div>
              </div>
              <DiffView before={proposal.before} after={proposal.after} />
            </section>
          )}
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div role="tablist" className="flex gap-1">
              <button
                role="tab"
                type="button"
                aria-selected={!editing}
                className={clsx("chip", !editing && "chip-active")}
                onClick={() => setEditing(false)}
              >
                Read
              </button>
              <button
                role="tab"
                type="button"
                aria-selected={editing}
                className={clsx("chip", editing && "chip-active")}
                disabled={locked}
                onClick={() => setEditing(true)}
              >
                Edit
              </button>
            </div>
            {dirty && (
              <div className="flex items-center gap-2">
                <span className="text-xs text-amber-300">Unsaved changes</span>
                <button type="button" className="btn-ghost" onClick={discard}>
                  Discard
                </button>
                <button type="button" className="btn-primary" disabled={busy === "save"} onClick={() => save()}>
                  Save
                </button>
              </div>
            )}
          </div>
          {editing && !locked ? (
            <textarea
              ref={area}
              className="input w-full font-mono text-[13px] leading-6 min-h-[60vh]"
              value={text}
              spellCheck={false}
              aria-label="Script"
              onChange={(e) => setText(e.target.value)}
              onSelect={(e) => {
                const t = e.currentTarget;
                sel.current = { start: t.selectionStart, end: t.selectionEnd };
              }}
            />
          ) : text.trim() ? (
            <ScriptViewAnchored text={text} parsed={parsed} />
          ) : (
            <p className="text-sm text-ink-400 p-4">
              {writing ? "The first chapter appears here as soon as it's written." : "No script yet. Write it for me, or switch to Edit and paste one."}
            </p>
          )}
        </section>
      </div>
      <NextStep to="voices" label="Next: the voices" ready={hasLines && !dirty} onStep={go} />
      </div>

      {confirm && (
        <Dialog onClose={() => setConfirm(null)} title={confirm.title}>
          <p className="text-sm text-ink-300">{confirm.body}</p>
          <p className="text-sm mt-3">
            <PriceNote price={confirm.price} />.
          </p>
          <div className="mt-4 flex justify-end gap-2">
            <button type="button" className="btn-ghost" onClick={() => setConfirm(null)}>
              Not now
            </button>
            <button
              type="button"
              className="btn-primary"
              onClick={() => {
                const go = confirm.go;
                setConfirm(null);
                go();
              }}
            >
              Go{confirm.price ? ` (${usd(confirm.price.cost)})` : ""}
            </button>
          </div>
        </Dialog>
      )}
    </div>
  );
}

/** The highlighted script, with an anchor per line for the outline's jumps. */
function ScriptViewAnchored({ text, parsed }: { text: string; parsed: SoundStory["parsed"] }) {
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const rows = ref.current?.querySelectorAll(":scope > div > div");
    rows?.forEach((row, i) => row.setAttribute("id", `story-line-${i + 1}`));
  }, [text]);
  return (
    <div ref={ref}>
      <ScriptView text={text} parsed={parsed} />
    </div>
  );
}

function TitleEdit({ story, onSaved, busy }: { story: SoundStory; onSaved: (s: SoundStory) => void; busy: boolean }) {
  const toast = useToast();
  const [title, setTitle] = useState(story.title);
  useEffect(() => setTitle(story.title), [story.title]);
  const commit = async () => {
    if (title.trim() === story.title) return;
    try {
      onSaved(await api.updateStory(story.id, { title: title.trim() }));
    } catch (e) {
      toast.error(errorText(e, "Couldn't rename"));
      setTitle(story.title);
    }
  };
  return (
    <input
      className="min-h-10 bg-transparent max-sm:text-2xl! sm:text-3xl font-semibold tracking-tight w-full focus:outline-none focus:ring-1 focus:ring-violet-500 rounded"
      value={title}
      placeholder="Untitled story"
      aria-label="Story title"
      disabled={busy}
      maxLength={200}
      onChange={(e) => setTitle(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") (e.target as HTMLInputElement).blur();
      }}
    />
  );
}

function CostBar({ est, story }: { est: StoryEstimate | null; story: SoundStory }) {
  if (!est) return null;
  const voices = est.generate.total;
  return (
    <div className="mb-4 flex flex-wrap gap-x-6 gap-y-1 rounded-lg border border-ink-700 bg-ink-900/60 px-3 py-2 text-xs text-ink-300">
      {(story.can_resume || !story.parsed.voiced_chars) && (
        <span>
          {story.can_resume ? "Rest of the writing" : "Writing"}: <strong className="text-ink-100">{usd(est.write.cost)}</strong>
        </span>
      )}
      <span>
        Voices and sounds still to make: <strong className="text-ink-100">{usd(voices)}</strong>
      </span>
      <span>Audio and video: free</span>
      {story.actual_cost > 0 && <span>Spent so far: {usd(story.actual_cost)}</span>}
    </div>
  );
}

function EnhanceMenu({
  disabled,
  chapters,
  storySeconds,
  maxMinutes,
  adult,
  onRun,
}: {
  disabled: boolean;
  chapters: SoundStory["parsed"]["chapters"];
  storySeconds: number;
  maxMinutes: number;
  /** Adult mode is on: "More adult" is offered. */
  adult: boolean;
  onRun: (action: StoryEnhanceAction, scope: StoryEnhanceScope, opts: { chapterLine?: number; minutes?: number }) => void;
}) {
  const [action, setAction] = useState<StoryEnhanceAction>("tighten");
  const [scope, setScope] = useState<StoryEnhanceScope>("selection");
  const [chapterLine, setChapterLine] = useState<number | undefined>(chapters[0]?.line);
  // Lengthen starts from the chosen part's own length (re-seeded when the
  // part changes); for a selection the server measures it (null).
  const seed = lengthenDefault(scope, chapters, chapterLine, storySeconds, maxMinutes);
  const [minutes, setMinutes] = useState<number | null>(seed);
  useEffect(() => setMinutes(seed), [seed]);
  useEffect(() => {
    // A chapter choice that matches no chapter any more (the script
    // changed) goes back to the first, the one the dropdown shows.
    if (!chapters.some((c) => c.line === chapterLine)) setChapterLine(chapters[0]?.line);
  }, [chapters, chapterLine]);
  return (
    <Fold title="Rewrite with AI" note="shorten, lengthen, soften…">
      <label className="text-xs flex flex-col gap-1">
        <span className="text-ink-400">What</span>
        <select className="input" value={action} onChange={(e) => setAction(e.target.value as StoryEnhanceAction)}>
          {(adult ? [...ENHANCE_ACTIONS, ADULT_ENHANCE_ACTION] : ENHANCE_ACTIONS).map((a) => (
            <option key={a.id} value={a.id}>
              {a.label}: {a.hint}
            </option>
          ))}
        </select>
      </label>
      {action === "lengthen" && (
        <label className="text-xs flex flex-col gap-1">
          <span className="text-ink-400">To about (minutes)</span>
          <input
            className="input"
            type="number"
            min={1}
            max={maxMinutes}
            value={minutes ?? ""}
            placeholder="As long as it is now"
            onChange={(e) =>
              setMinutes(e.target.value === "" ? null : Math.max(1, Math.min(maxMinutes, Number(e.target.value) || 1)))
            }
          />
        </label>
      )}
      <label className="text-xs flex flex-col gap-1">
        <span className="text-ink-400">Where</span>
        <select className="input" value={scope} onChange={(e) => setScope(e.target.value as StoryEnhanceScope)}>
          <option value="selection">The selection (in Edit)</option>
          <option value="chapter">One chapter</option>
          <option value="story">The whole story</option>
        </select>
      </label>
      {scope === "chapter" && (
        <select className="input text-xs" value={chapterLine} onChange={(e) => setChapterLine(Number(e.target.value))}>
          {chapters.map((c) => (
            <option key={c.index} value={c.line}>
              {c.title || "Opening"}
            </option>
          ))}
        </select>
      )}
      <p className="text-xs text-ink-400">
        {scope === "selection"
          ? "Select the words in Edit first. Usually costs a cent or less. You see the before and after, and choose."
          : `Runs in the background. ${scope === "story" ? "You see the price first" : "Usually costs a cent or less"}. You see the before and after, and choose.`}
      </p>
      <button
        type="button"
        className="btn-primary"
        disabled={disabled || (scope === "chapter" && !chapterLine)}
        onClick={() => onRun(action, scope, { chapterLine, minutes: action === "lengthen" ? (minutes ?? undefined) : undefined })}
      >
        Rewrite
      </button>
    </Fold>
  );
}
