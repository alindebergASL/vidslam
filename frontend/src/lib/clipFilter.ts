// Which clip blocks the Clips panel shows. The story's music and a preset
// bed play through the whole story (no script lines: the story's music has
// chapter 0, a preset bed the first chapter), so they show under every
// chapter, not only under "Every chapter".

export type FilterableBlock = { chapter: number; lines: number[]; state: string };

export function playsThroughout(b: { lines: number[] }): boolean {
  return b.lines.length === 0;
}

export function shownInPanel(b: FilterableBlock, chapter: number | "all", onlyFlagged: boolean): boolean {
  const here = chapter === "all" || b.chapter === chapter || playsThroughout(b);
  return here && (!onlyFlagged || b.state === "flagged");
}
