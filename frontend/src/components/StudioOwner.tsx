"use client";

import type { Asset, Avatar, Ingredient, StudioJob, StudioOwnerKind } from "@/lib/api";

/** Who a Studio result is for, as a select value: "avatar:3", "ingredient:5" or this. */
export const NOBODY = "none:0";

/** Who a result is kept with now (not who it was made under: owner_kind, owner_id). */
export function jobFor(job: Pick<StudioJob, "for_avatar_id" | "for_ingredient_id">): string {
  if (job.for_avatar_id) return `avatar:${job.for_avatar_id}`;
  return job.for_ingredient_id ? `ingredient:${job.for_ingredient_id}` : NOBODY;
}

/** The character or scene a Cast picture belongs to. */
export function assetOwner(a: Pick<Asset, "owner_kind" | "avatar_id" | "ingredient_id">): string {
  if (a.owner_kind === "avatar" && a.avatar_id) return `avatar:${a.avatar_id}`;
  if (a.owner_kind === "ingredient" && a.ingredient_id) return `ingredient:${a.ingredient_id}`;
  return NOBODY;
}

/** The first character among reference pictures, else the first scene or object, else nobody. */
export function assetsOwner(assets: Asset[]): string {
  const owners = assets.map(assetOwner);
  return owners.find((o) => o.startsWith("avatar:")) || owners.find((o) => o.startsWith("ingredient:")) || NOBODY;
}

export function parseOwner(owner: string): { kind: StudioOwnerKind; id: number } {
  const [kind, id] = owner.split(":");
  return kind === "avatar" || kind === "ingredient" ? { kind, id: Number(id) } : { kind: "none", id: 0 };
}

/** The name behind an owner; null for nobody, or one that isn't in Cast. */
export function ownerName(owner: string, avatars: Avatar[], ingredients: Ingredient[]): string | null {
  const { kind, id } = parseOwner(owner);
  if (kind === "none") return null;
  return (kind === "avatar" ? avatars : ingredients).find((o) => o.id === id)?.name ?? null;
}

/** The options of a "who is it for" select. */
export function OwnerOptions({ avatars, ingredients }: { avatars: Avatar[]; ingredients: Ingredient[] }) {
  return (
    <>
      <option value={NOBODY}>Nobody yet</option>
      {avatars.length > 0 && (
        <optgroup label="Characters">
          {avatars.map((a) => (
            <option key={`a${a.id}`} value={`avatar:${a.id}`}>
              {a.name}
            </option>
          ))}
        </optgroup>
      )}
      {ingredients.length > 0 && (
        <optgroup label="Scenes and objects">
          {ingredients.map((i) => (
            <option key={`i${i.id}`} value={`ingredient:${i.id}`}>
              {i.name}
            </option>
          ))}
        </optgroup>
      )}
    </>
  );
}
