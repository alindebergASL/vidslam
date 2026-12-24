"use client";
import clsx from "clsx";
import Link from "next/link";
import { useState, type ReactNode } from "react";
import { STORY_STEPS, stepDone, type StepsMade, type StoryStep } from "@/lib/storySteps";

const LABEL: Record<StoryStep, string> = { write: "Write", voices: "Voices", audio: "Audio", video: "Video" };

function Dot({ n, done, active }: { n: number; done: boolean; active: boolean }) {
  return (
    <span
      aria-hidden
      className={clsx(
        "flex h-6 w-6 shrink-0 items-center justify-center rounded-full border text-xs font-semibold",
        done ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-300" : active ? "border-iris text-ink-100" : "border-ink-500 text-ink-300"
      )}
    >
      {done ? "✓" : n}
    </span>
  );
}

const cell = (active: boolean) =>
  clsx(
    "flex min-h-12 w-full flex-col items-center justify-center gap-1 rounded-lg px-1 py-1.5 text-xs transition sm:flex-row sm:gap-2 sm:text-sm",
    active ? "bg-ink-700 text-white" : "text-ink-200 hover:bg-ink-800"
  );

/** Write → Voices → Audio → Video → Publish: where the story is, and the way
 *  to each part of its page. Publishing happens on the video's own page. */
export function StepBar({
  step,
  made,
  publishHref,
  onStep,
  onNoVideo,
}: {
  step: StoryStep | null;
  made: StepsMade;
  publishHref: string | null;
  onStep: (s: StoryStep) => void;
  onNoVideo: () => void;
}) {
  return (
    <nav
      aria-label="Steps of this story"
      className="sticky top-12 md:top-0 z-10 -mx-4 sm:mx-0 mb-4 border-y sm:border border-ink-700 bg-ink-900/95 backdrop-blur-sm p-1 sm:rounded-xl"
    >
      <ol className="grid grid-cols-5 gap-1">
        {STORY_STEPS.map((s, i) => {
          const done = stepDone(s, made);
          return (
            <li key={s}>
              <button type="button" className={cell(step === s)} aria-current={step === s ? "step" : undefined} onClick={() => onStep(s)}>
                <Dot n={i + 1} done={done} active={step === s} />
                {LABEL[s]}
                {done && <span className="sr-only">, done</span>}
              </button>
            </li>
          );
        })}
        <li>
          {publishHref ? (
            <Link href={publishHref} className={cell(false)}>
              <Dot n={5} done={false} active={false} />
              Publish
            </Link>
          ) : (
            <button type="button" className={cell(false)} onClick={onNoVideo}>
              <Dot n={5} done={false} active={false} />
              Publish
            </button>
          )}
        </li>
      </ol>
    </nav>
  );
}

/** The way on, at the end of a step. */
export function NextStep({ to, label, ready, onStep }: { to: StoryStep; label: string; ready: boolean; onStep: (s: StoryStep) => void }) {
  return (
    <div className="mt-4 flex justify-end">
      <button type="button" className={ready ? "btn-primary" : "btn-ghost"} onClick={() => onStep(to)}>
        {label} →
      </button>
    </div>
  );
}

/** A card that folds: open beside the work on a wide screen, closed above it
 *  on a tablet or phone, where it would push the work down the page. */
export function Fold({
  title,
  note,
  tone,
  startOpen,
  children,
}: {
  title: string;
  /** What is in it, readable while it is closed. */
  note?: ReactNode;
  tone?: string;
  startOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(
    () => startOpen ?? (typeof window !== "undefined" && window.matchMedia("(min-width: 1024px)").matches)
  );
  return (
    <details className="card group" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 [&::-webkit-details-marker]:hidden">
        <h2 className={clsx("text-sm font-semibold", tone)}>{title}</h2>
        {note && <span className="min-w-0 flex-1 truncate text-right text-xs text-ink-300">{note}</span>}
        <span aria-hidden className={clsx("text-ink-300 transition group-open:rotate-180", !note && "ml-auto")}>
          ⌄
        </span>
      </summary>
      <div className="flex flex-col gap-2 px-3 pb-3">{children}</div>
    </details>
  );
}
