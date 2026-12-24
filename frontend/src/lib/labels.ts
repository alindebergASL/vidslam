// Human-readable names for the internal ids the API returns, so the UI never
// shows `reel_montage`, `b_roll` or `3600s`.
import { serverDate } from "./days";

const MODES: Record<string, string> = {
  reel_montage: "Reel montage",
  talking_head: "Talking head",
  talking_head_beta: "Talking head",
  static_motion: "Static motion",
  ambient_loop: "Ambient scene",
  story_video: "Story video",
};

const SHOT_TYPES: Record<string, string> = {
  hero: "Hero",
  b_roll: "B-roll",
  talking_head: "Talking head",
  product: "Product",
  end_card: "End card",
  ambient_segment: "Loop segment",
};

const STATUSES: Record<string, string> = {
  completed: "Finished",
  pending: "Not started",
  generating_audio: "Making the voice",
  generating_shots: "Generating clips",
  regenerating: "Remaking shots",
  submitting: "Starting",
  submitted: "Generating",
  polling: "Generating",
  rendering: "Making the video",
};

function humanize(id: string): string {
  const s = (id || "").replace(/_/g, " ").trim();
  return s ? s[0].toUpperCase() + s.slice(1) : "";
}

export const modeLabel = (mode: string) => MODES[mode] ?? humanize(mode);
/** Kinds of video, as Results and Publishing name them. */
export const kindLabel = (kind: string) =>
  ({ ambient: "Ambient", story: "Story" } as Record<string, string>)[kind] ?? "Storyboard";
/** A project's page: Ambient scenes have their own, a story's video has no
 *  shots to edit (its page is the video), everything else the storyboard editor. */
export const projectHref = (id: number, mode?: string | null) =>
  mode === "ambient_loop" ? `/ambient/${id}` : mode === "story_video" ? `/projects/${id}/render` : `/projects/${id}`;
export const shotTypeLabel = (t: string) => SHOT_TYPES[t] ?? humanize(t);
/** A status on its own (a badge), in sentence case: lower-case it inside a sentence. */
export const statusLabel = (s: string) => STATUSES[s] ?? humanize(s);

/** When a version was made: "14:05", with the date when it wasn't today ("24 Dec, 14:05")
 *  and with seconds when another version was made in the same minute. */
export function versionTime(
  r: { id: number; created_at: string },
  all: { id: number; created_at: string }[],
  { withDate = false }: { withDate?: boolean } = {}
): string {
  const d = serverDate(r.created_at);
  if (!d) return "";
  const minute = (x: Date | null) => x && Math.floor(x.getTime() / 60_000);
  const shared = all.some((o) => o.id !== r.id && minute(serverDate(o.created_at)) === minute(d));
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", ...(shared ? { second: "2-digit" } : {}) });
  const now = new Date();
  if (!withDate && d.toDateString() === now.toDateString()) return time;
  const date = d.toLocaleDateString([], {
    day: "numeric",
    month: "short",
    ...(d.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
  return `${date}, ${time}`;
}

/** 25 → "25s", 600 → "10 min", 3600 → "1 h", 5400 → "1 h 30 min". */
export function formatDuration(seconds: number | null | undefined): string {
  const total = Math.round(Number(seconds) || 0);
  if (total < 60) return `${total}s`;
  const h = Math.floor(total / 3600);
  const m = Math.round((total % 3600) / 60);
  if (h === 0) return `${m} min`;
  return m ? `${h} h ${m} min` : `${h} h`;
}
