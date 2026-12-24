/** Which chapter is which when a story was rendered again: pictures chosen but
 *  not used yet stay with their chapter when others are added or removed.
 *  The same rule as same_chapters in backend/app/services/story_video.py. */

export type ChapterName = { index: number; title: string };

const NUMBERED = /^\s*(chapter|part)\s+[\p{L}\p{N}_]+\s*[:.\-–—]\s*(?=\S)/iu;

function keyed(chapters: ChapterName[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const c of chapters) {
    const name = c.title.replace(NUMBERED, "").toLowerCase().split(/\s+/).filter(Boolean).join(" ");
    let nth = 0;
    while (out.has(`${nth}|${name}`)) nth += 1;
    out.set(`${nth}|${name}`, c.index);
  }
  return out;
}

/** {chapter index now: its index before}. */
export function sameChapters(before: ChapterName[], now: ChapterName[]): Map<number, number> {
  const old = keyed(before);
  const found = new Map<number, number>();
  for (const [key, index] of keyed(now)) {
    const was = old.get(key);
    if (was !== undefined) found.set(index, was);
  }
  if (before.length === now.length) {
    const used = new Set(found.values());
    now.forEach((n, i) => {
      if (!found.has(n.index) && !used.has(before[i].index)) found.set(n.index, before[i].index);
    });
  }
  return found;
}

/** The choices made for `before`, for the chapters there are `now`. */
export function carryPicks<T>(
  picks: Record<number, T>,
  before: ChapterName[],
  now: ChapterName[]
): Record<number, T> {
  const out: Record<number, T> = {};
  for (const [index, was] of sameChapters(before, now)) if (picks[was] !== undefined) out[index] = picks[was];
  return out;
}
