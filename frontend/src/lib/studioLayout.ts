// How Studio lays its results out: versions of the same request as one
// stack, and results under headings by day, by who they are for or by folder.

export type GroupBy = "day" | "who" | "folder";
export type TileSize = "large" | "small";

export const GROUPS: { id: GroupBy; label: string }[] = [
  { id: "day", label: "By day" },
  { id: "who", label: "By who it's for" },
  { id: "folder", label: "By folder" },
];

type Stackable = {
  status: string;
  output_kind: string;
  prompt: string;
  aspect_ratio?: string | null;
  operation?: string | null;
  folder_id?: number | null;
  provider_model?: string | null;
  favorite?: boolean;
};

const DONE = ["completed", "saved"];

/** What makes two finished results versions of one request: the same words,
 *  kind, shape, model and folder, for the same owner. null: never stacked
 *  (still being made, failed, or the result of an operation on a picture). */
export function stackKey(job: Stackable | undefined, who: string): string | null {
  if (!job || job.operation || !DONE.includes(job.status) || !job.prompt.trim()) return null;
  return JSON.stringify([job.output_kind, job.prompt, job.aspect_ratio || "", job.provider_model || "", who, job.folder_id ?? null]);
}

/** Neighbours with the same key, together, in the order given. An item
 *  without a key stays on its own. */
export function stacks<T>(items: T[], key: (item: T) => string | null): T[][] {
  const out: T[][] = [];
  let last: string | null = null;
  for (const item of items) {
    const k = key(item);
    if (k !== null && k === last) out[out.length - 1].push(item);
    else out.push([item]);
    last = k;
  }
  return out;
}

/** The one shown for a closed stack: its first favourite, else its first. */
export function cover<T>(stack: T[], favorite: (item: T) => boolean): T {
  return stack.find(favorite) || stack[0];
}

/** Items under a heading each, in the order given inside a group. Groups go
 *  by name, with the one for nothing (`rest`, e.g. "Not assigned") last. */
export function byName<T>(items: T[], name: (item: T) => string, rest: string): { name: string; items: T[] }[] {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const n = name(item) || rest;
    groups.set(n, [...(groups.get(n) || []), item]);
  }
  return [...groups.entries()]
    .sort(([a], [b]) => (a === rest ? 1 : 0) - (b === rest ? 1 : 0) || a.localeCompare(b, undefined, { sensitivity: "base" }))
    .map(([n, list]) => ({ name: n, items: list }));
}

/** A choice kept on this device (the tile size, the grouping). */
export function remembered<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const v = window.localStorage.getItem(key) as T | null;
    return v && allowed.includes(v) ? v : fallback;
  } catch {
    return fallback;
  }
}

export function remember(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Private browsing: the choice lasts for this visit.
  }
}
