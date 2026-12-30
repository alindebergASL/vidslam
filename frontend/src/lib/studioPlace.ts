// Where someone was in Studio (what is listed, the filters, the open folder),
// kept on this device so that they come back to it.

export type StudioView = "all" | "images" | "clips" | "failed" | "cast";
export type CastKind = "all" | "characters" | "scenes" | "uploads";
/** What the page shows: everything, results nobody has sorted yet, the bin, or one folder. */
export type StudioPlace = "all" | "unsorted" | "bin" | number;

export type StudioSpot = {
  view: StudioView;
  castKind: CastKind;
  favorites: boolean;
  /** "avatar:3", "ingredient:4", "none:0" (with nobody) or "" (anyone). */
  owner: string;
  place: StudioPlace;
};

export const START: StudioSpot = { view: "all", castKind: "all", favorites: false, owner: "", place: "all" };

const VIEWS: readonly unknown[] = ["all", "images", "clips", "failed", "cast"] satisfies StudioView[];
const CAST_KINDS: readonly unknown[] = ["all", "characters", "scenes", "uploads"] satisfies CastKind[];

/** What was kept, with the start's value for anything that isn't right (an
 *  older version of the page, say). Not the bin: nobody works there, and new
 *  results don't show in it. */
export function readSpot(raw: string | null): StudioSpot {
  let kept: Record<string, unknown> = {};
  try {
    const v = JSON.parse(raw || "{}");
    if (v && typeof v === "object") kept = v;
  } catch {
    // Not ours: from the start.
  }
  const { view, castKind, favorites, owner, place } = kept;
  return {
    view: VIEWS.includes(view) ? (view as StudioView) : START.view,
    castKind: CAST_KINDS.includes(castKind) ? (castKind as CastKind) : START.castKind,
    favorites: favorites === true,
    owner: typeof owner === "string" && /^(none:0|(avatar|ingredient):[1-9]\d*)$/.test(owner) ? owner : START.owner,
    place: place === "unsorted" || (Number.isSafeInteger(place) && (place as number) > 0) ? (place as StudioPlace) : START.place,
  };
}
