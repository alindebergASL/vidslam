"use client";

import { useEffect, useState } from "react";
import { api, errorText, type Avatar, type Ingredient, type StudioAssigned, type StudioJob } from "@/lib/api";
import { ASSET_SLOTS, saveAsPicture } from "./AssignDialog";
import { Dialog } from "./Dialog";
import { bulkSaveSummary } from "./StudioLibrary";
import { jobFor, NOBODY, ownerName, parseOwner } from "./StudioOwner";
import { useToast } from "./Toaster";

const NEW_CHARACTER = "new:avatar";
const NEW_SCENE = "new:ingredient";
const SCENE_KINDS: { id: Ingredient["kind"]; label: string }[] = [
  { id: "scene", label: "Scene" },
  { id: "object", label: "Object" },
  { id: "prop", label: "Prop" },
  { id: "style", label: "Style" },
];

const results = (n: number) => (n === 1 ? "1 result" : `${n} results`);
const pictures = (n: number) => (n === 1 ? "1 picture" : `${n} pictures`);

/**
 * Give Studio results to a character, scene or object, made here when it
 * doesn't exist yet. "Keep" is only a label; "Use" also copies the pictures
 * to that card, where new videos look at them. Clips can only be kept.
 */
export function AssignResultsDialog({
  jobs,
  avatars,
  ingredients,
  preset,
  onClose,
  onKept,
  onSaved,
}: {
  jobs: StudioJob[];
  avatars: Avatar[];
  ingredients: Ingredient[];
  /** A character sheet: who it shows and the slot its pictures usually go in. */
  preset?: { owner: string; slot: string } | null;
  onClose: () => void;
  /** Keep them with `owner` (NOBODY = take them off) and close; false = it failed (and said so). */
  onKept: (ids: number[], owner: string, name: string | null) => Promise<boolean>;
  /** After pictures were copied to Cast. */
  onSaved: () => Promise<void> | void;
}) {
  const toast = useToast();
  // Someone made here who isn't in the lists yet.
  const [made, setMade] = useState<{ owner: string; name: string } | null>(null);
  const [target, setTarget] = useState(preset?.owner ?? "");
  const [name, setName] = useState("");
  const [sceneKind, setSceneKind] = useState<Ingredient["kind"]>("scene");
  const [pick, setPick] = useState<"keep" | "use" | null>(preset ? "use" : null);
  const [slotPick, setSlotPick] = useState<string | null>(preset?.slot ?? null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const images = jobs.filter((j) => j.output_kind === "image" && ["completed", "saved"].includes(j.status));
  const others = jobs.filter((j) => !images.includes(j));
  const one = images.length === 1;
  const isNew = target === NEW_CHARACTER || target === NEW_SCENE;
  const kind = target.endsWith("ingredient") || target.startsWith("ingredient:") ? "ingredient" : "avatar";
  const { id } = parseOwner(target);
  const card = (kind === "avatar" ? avatars : ingredients).find((o) => o.id === id);
  const hasMain = !!card?.assets.some((a) => a.asset_type === "hero");
  const who = isNew
    ? name.trim() || (kind === "avatar" ? "the new character" : "the new one")
    : ownerName(target, avatars, ingredients) ?? made?.name ?? "";
  const someone = target !== "" && target !== NOBODY;
  const canUse = someone && images.length > 0;
  // A card without a main picture most likely wants this one.
  const mode = !canUse ? "keep" : pick ?? (one && !hasMain ? "use" : "keep");
  // Several main pictures at once would fight over which one is used.
  const slots = ASSET_SLOTS[kind].filter((s) => one || s.value !== "hero");
  const slot = slots.find((s) => s.value === slotPick)?.value ?? (one && hasMain ? slots[1].value : slots[0].value);

  const assign = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy || !target || (isNew && !name.trim())) return;
    setBusy(true);
    setError(null);
    try {
      let owner = target;
      if (isNew) {
        const body = { name: name.trim() };
        owner =
          kind === "avatar"
            ? `avatar:${(await api.createAvatar(body)).id}`
            : `ingredient:${(await api.createIngredient({ ...body, kind: sceneKind })).id}`;
        // Trying again after an error below must not make a second one.
        setMade({ owner, name: body.name });
        setTarget(owner);
      }
      if (mode === "keep") {
        if (!(await onKept(jobs.map((j) => j.id), owner, owner === NOBODY ? null : who))) setBusy(false);
        return;
      }
      const to = { kind, id: parseOwner(owner).id, name: who } as const;
      if (one) {
        await saveAsPicture(toast, images[0].id, to, slot);
      } else {
        const res = await api.bulkSaveStudioJobs({
          ids: images.map((j) => j.id),
          owner_kind: kind,
          owner_id: to.id,
          asset_type: slot,
        });
        const said = `${who}: ${bulkSaveSummary(res.saved.length, res.skipped)}`;
        if (res.saved.length > 0) toast.success(said);
        else toast.error(said);
      }
      if (others.length > 0) await onKept(others.map((j) => j.id), owner, who);
      await onSaved();
    } catch (err) {
      setError(errorText(err, "Couldn't assign them"));
      setBusy(false);
    }
  };

  const keptWithSomeone = jobs.some((j) => jobFor(j) !== NOBODY);
  const title =
    jobs.length > 1 ? `Assign ${jobs.length} results` : `Assign this ${jobs[0]?.output_kind === "image" ? "picture" : "clip"}`;
  return (
    <Dialog title={title} onClose={onClose}>
      <form onSubmit={assign} className="space-y-4">
        <div>
          <label className="label" htmlFor="assign-to">Who is it for?</label>
          <select id="assign-to" className="input" value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="" disabled>
              — pick one —
            </option>
            {keptWithSomeone && <option value={NOBODY}>Nobody (take it off)</option>}
            <option value={NEW_CHARACTER}>+ New character</option>
            <option value={NEW_SCENE}>+ New scene or object</option>
            {made && !ownerName(made.owner, avatars, ingredients) && <option value={made.owner}>{made.name}</option>}
            {avatars.length > 0 && (
              <optgroup label="Characters">
                {avatars.map((a) => (
                  <option key={a.id} value={`avatar:${a.id}`}>{a.name}</option>
                ))}
              </optgroup>
            )}
            {ingredients.length > 0 && (
              <optgroup label="Scenes and objects">
                {ingredients.map((i) => (
                  <option key={i.id} value={`ingredient:${i.id}`}>{i.name}</option>
                ))}
              </optgroup>
            )}
          </select>
        </div>
        {isNew && (
          <div className="flex gap-2">
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Name"
              aria-label="Name"
              maxLength={120}
              className="input min-w-0 flex-1"
            />
            {kind === "ingredient" && (
              <select
                className="input w-auto"
                aria-label="What it is"
                value={sceneKind}
                onChange={(e) => setSceneKind(e.target.value as Ingredient["kind"])}
              >
                {SCENE_KINDS.map((k) => (
                  <option key={k.id} value={k.id}>{k.label}</option>
                ))}
              </select>
            )}
          </div>
        )}
        {canUse && (
          <fieldset className="space-y-3 text-sm">
            <legend className="sr-only">How</legend>
            <label className="flex gap-2">
              <input type="radio" name="assign-how" checked={mode === "keep"} onChange={() => setPick("keep")} />
              <span>
                Keep {one ? "it" : "them"} with {who}
                <span className="block text-xs text-ink-400">
                  Only sorts Studio. It doesn&apos;t change how {who} looks in new videos.
                </span>
              </span>
            </label>
            <label className="flex gap-2">
              <input type="radio" name="assign-how" checked={mode === "use"} onChange={() => setPick("use")} />
              <span>
                Use {one ? "it as a picture" : `the ${pictures(images.length)} as pictures`} of {who}
                <span className="block text-xs text-ink-400">
                  Adds {one ? "a copy" : "copies"} to Cast, which can change how {who} looks in new videos.
                </span>
              </span>
            </label>
            {mode === "use" && (
              <div className="pl-6">
                <select className="input" aria-label="Use it as" value={slot} onChange={(e) => setSlotPick(e.target.value)}>
                  {slots.map((s) => (
                    <option key={s.value} value={s.value}>{s.label}</option>
                  ))}
                </select>
                {slot === "hero" && hasMain && (
                  <p className="mt-1 text-xs text-ink-400">
                    This replaces the main picture of {who}. The old one is kept as a reference.
                  </p>
                )}
              </div>
            )}
          </fieldset>
        )}
        {someone && others.length > 0 && (
          <p className="text-xs text-ink-400">
            {images.length === 0
              ? `Only sorts Studio. To show how ${who} looks, save a frame of a clip as a picture and assign that.`
              : mode === "use" && `The other ${others.length === 1 ? "result" : results(others.length)} will only be kept with ${who}: Cast has pictures, not clips.`}
          </p>
        )}
        {error && <p className="text-xs text-accent" role="alert">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button
            type="submit"
            className="btn-primary disabled:opacity-50"
            disabled={busy || !target || (isNew && !name.trim())}
          >
            {busy ? "Saving…" : isNew ? "Create and assign" : target === NOBODY ? "Take off" : "Assign"}
          </button>
        </div>
      </form>
    </Dialog>
  );
}

const LEFT = "studio-guesses-left";

/** Offers to take off the results Studio once filed under someone on its own, until it is answered. */
export function OldGuesses({
  onTakeOff,
}: {
  /** Take these off whoever they are with; the answer says who each was with, null = it failed (and said so). */
  onTakeOff: (ids: number[]) => Promise<StudioAssigned[] | null>;
}) {
  const toast = useToast();
  const [ids, setIds] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (window.localStorage.getItem(LEFT)) return;
    api
      .studioGuessed()
      .then((r) => setIds(r.ids))
      .catch(() => undefined);
  }, []);
  if (ids.length === 0) return null;
  return (
    <div className="card mb-3 flex flex-wrap items-center gap-2 p-2 sm:p-3 text-xs sm:text-sm" role="region" aria-label="Old results">
      <p className="min-w-0 flex-1 basis-64">
        {results(ids.length)} {ids.length === 1 ? "is" : "are"} probably only under a character or scene because Studio had to pick someone.
      </p>
      <button
        type="button"
        className="btn-primary text-xs disabled:opacity-50"
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          try {
            // Asked again: one given to someone while this was on screen stays with them.
            const still = new Set((await api.studioGuessed()).ids);
            const now = ids.filter((i) => still.has(i));
            const done = new Set(now.length > 0 ? (await onTakeOff(now))?.map((a) => a.id) : []);
            setIds(now.filter((i) => !done.has(i)));
          } catch (e) {
            toast.error(errorText(e, "Couldn't take them off"));
          }
          setBusy(false);
        }}
      >
        Take {ids.length === 1 ? "it" : "them"} off
      </button>
      <button
        type="button"
        className="btn-ghost text-xs"
        disabled={busy}
        onClick={() => {
          window.localStorage.setItem(LEFT, "1");
          setIds([]);
        }}
      >
        Leave {ids.length === 1 ? "it" : "them"}
      </button>
    </div>
  );
}
