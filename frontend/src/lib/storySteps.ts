/** The steps of an audio story's page, in the order the work goes, and what
 *  each one has so far. */
export const STORY_STEPS = ["write", "voices", "audio", "video"] as const;
export type StoryStep = (typeof STORY_STEPS)[number];

export type StepsMade = {
  /** The script has something to voice. */
  script: boolean;
  /** Clips made and in all; undefined until known. */
  clips?: { made: number; total: number };
  /** The finished audio and the video: "old" when the story changed since. */
  audio?: Made;
  video?: Made;
};
export type Made = "" | "busy" | "old" | "ready";

export const stepOf = (s: string | null | undefined): StoryStep | null =>
  (STORY_STEPS as readonly string[]).includes(s ?? "") ? (s as StoryStep) : null;

export function stepDone(step: StoryStep, m: StepsMade): boolean {
  if (step === "write") return m.script;
  if (step === "voices") return !!m.clips && m.clips.total > 0 && m.clips.made === m.clips.total;
  return m[step] === "ready";
}

/** Where to open the page: where the work is. Null while that isn't known. */
export function startStep(status: string, m: StepsMade): StoryStep | null {
  if (status === "scripting" || !m.script) return "write";
  if (status === "generating") return "voices";
  if (status === "rendering") return "audio";
  if (!m.clips || m.audio === undefined || m.video === undefined) return null;
  if (m.clips.made === 0) return "write";
  if (!stepDone("voices", m)) return "voices";
  if (m.audio !== "ready") return "audio";
  return "video";
}

/** The story's badge once it is past its script ("Script ready" says no more
 *  than that): what is finished, by the last step with something in it. */
export function madeLabel(status: string, made: "" | "audio" | "video"): string | null {
  if (status !== "ready" && status !== "completed") return null;
  return made === "video" ? "Video made" : made === "audio" ? "Audio made" : null;
}
