// How Studio lays its results out: versions of the same request as one
// stack, and results under headings by day, by who they are for or by folder.

export type GroupBy = "day" | "who" | "folder";
export type TileSize = "large" | "small";
export type SortBy = "newest" | "oldest" | "name";

export const SORTS: { id: SortBy; label: string }[] = [
  { id: "newest", label: "Newest first" },
  { id: "oldest", label: "Oldest first" },
  { id: "name", label: "Name A–Z" },
];

export const GROUPS: { id: GroupBy; label: string }[] = [
  { id: "day", label: "By day" },
  { id: "who", label: "By who it's for" },
  { id: "folder", label: "By folder" },
];

type Stackable = {
  status: string;
  output_kind: string;
  prompt: string;
  /** The owner's own name for it. */
  name?: string | null;
  aspect_ratio?: string | null;
  operation?: string | null;
  folder_id?: number | null;
  provider_model?: string | null;
  negative_prompt?: string | null;
  duration_seconds?: number | null;
  audio?: boolean | null;
  binned_at?: string | null;
  reference_asset_ids?: number[] | null;
  first_frame_job_id?: number | null;
  first_frame_asset_id?: number | null;
};

const DONE = ["completed", "saved"];

/** What makes two finished results versions of one request: everything that
 *  was asked for is the same (the words and what to avoid, kind, shape, model,
 *  the reference pictures, and a clip's length, sound and starting picture), in the
 *  same folder (or the bin), for the same owner. null: never stacked (still being made,
 *  failed, named by its owner, or the result of an operation on a picture). */
export function stackKey(job: Stackable | undefined, who: string): string | null {
  if (!job || job.operation || job.name || !DONE.includes(job.status) || !job.prompt.trim()) return null;
  const clip = job.output_kind === "video_clip";
  return JSON.stringify([
    job.output_kind,
    job.prompt,
    job.negative_prompt || "",
    job.aspect_ratio || "",
    job.provider_model || "",
    [...(job.reference_asset_ids || [])].sort((a, b) => a - b),
    clip
      ? [job.duration_seconds ?? null, job.audio ?? null, job.first_frame_job_id ?? null, job.first_frame_asset_id ?? null]
      : null,
    who,
    job.folder_id ?? null,
    Boolean(job.binned_at),
  ]);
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

/** `items` with the named ones of each stack in front of it, so that one the
 *  owner named stands on its own and the others still stack. `key` is what
 *  each would stack by without its name. */
export function namedFirst<T>(items: T[], key: (item: T) => string | null, named: (item: T) => boolean): T[] {
  return stacks(items, key).flatMap((s) => (s.some(named) ? [...s.filter(named), ...s.filter((x) => !named(x))] : s));
}

/** Items under a heading each, in the order given inside a group. `group`
 *  says which one an item belongs to (`key`: two with the same name stay
 *  apart) or null for none. Groups go by name, with the one for nothing
 *  (`rest`, e.g. "Not assigned") last. */
export function byName<T>(
  items: T[],
  group: (item: T) => { key: string; name: string } | null,
  rest: string
): { key: string; name: string; items: T[] }[] {
  const groups = new Map<string, { key: string; name: string; items: T[] }>();
  for (const item of items) {
    const g = group(item) || { key: "", name: rest };
    const have = groups.get(g.key);
    if (have) have.items.push(item);
    else groups.set(g.key, { ...g, items: [item] });
  }
  return [...groups.values()].sort(
    (a, b) => (a.key === "" ? 1 : 0) - (b.key === "" ? 1 : 0) || a.name.localeCompare(b.name, undefined, { sensitivity: "base" }) || a.key.localeCompare(b.key)
  );
}

/** `sections` with keys that differ: the same heading can come twice (what was
 *  just made stands before the oldest results). */
export function ownKeys<T extends { key: string }>(sections: T[]): T[] {
  const times = new Map<string, number>();
  return sections.map((s) => {
    const n = times.get(s.key) || 0;
    times.set(s.key, n + 1);
    return n ? { ...s, key: `${s.key}-${n}` } : s;
  });
}

/** A choice kept on this device (the tile size, the grouping, the order). */
export function remembered<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  const v = recall(key) as T | null;
  return v && allowed.includes(v) ? v : fallback;
}

/** What `remember` kept, as it is. `tab`: only for this tab, until it is closed. */
export function recall(key: string, tab = false): string | null {
  try {
    return (tab ? window.sessionStorage : window.localStorage).getItem(key);
  } catch {
    return null;
  }
}

export function remember(key: string, value: string, tab = false): void {
  try {
    (tab ? window.sessionStorage : window.localStorage).setItem(key, value);
  } catch {
    // Private browsing: the choice lasts for this visit.
  }
}
