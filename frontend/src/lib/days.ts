/** A server time as a Date. It is UTC, but may come without saying so (null = not a time). */
export function serverDate(iso?: string | null): Date | null {
  if (!iso) return null;
  const d = new Date(iso.endsWith("Z") || /[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** The day a result was made, in this device's time zone: "Today", "Yesterday", "Mon 21 Dec" or, for another year, with the year. */
export function dayText(d: Date, now: Date): string {
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  // Rounded: a day with a clock change isn't 24 hours.
  const ago = Math.round((start(now) - start(d)) / 86_400_000);
  if (ago === 0) return "Today";
  if (ago === 1) return "Yesterday";
  return d.toLocaleDateString(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    ...(d.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
}

/** Neighbours made on the same day, together, in the order given. */
export function byDay<T>(items: T[], at: (item: T) => string | null | undefined, now: Date): { day: string; items: T[] }[] {
  const out: { day: string; items: T[] }[] = [];
  for (const item of items) {
    const d = serverDate(at(item));
    const day = d ? dayText(d, now) : "";
    const last = out[out.length - 1];
    if (last && last.day === day) last.items.push(item);
    else out.push({ day, items: [item] });
  }
  return out;
}
