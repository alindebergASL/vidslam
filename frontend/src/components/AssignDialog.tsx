"use client";
import { useEffect, useState } from "react";
import clsx from "clsx";
import { useToast } from "@/components/Toaster";
import { api, Asset, StudioJob, errorText } from "@/lib/api";

export type OwnerKind = "avatar" | "ingredient";

// Slots per owner kind, in the order the backend validates them. The main
// picture comes first because that's what people usually mean by "assign".
export const ASSET_SLOTS: Record<OwnerKind, { value: string; label: string }[]> = {
  avatar: [
    { value: "hero", label: "Main picture (hero)" },
    { value: "reference_sheet", label: "Reference sheet" },
    { value: "expression_sheet", label: "Expression sheet" },
    { value: "outfit_sheet", label: "Outfit sheet" },
    { value: "lifestyle", label: "Lifestyle shot" },
    { value: "logo", label: "Logo" },
    { value: "other", label: "Other" },
  ],
  ingredient: [
    { value: "hero", label: "Main picture (hero)" },
    { value: "reference", label: "Reference" },
    { value: "other", label: "Other" },
  ],
};

export function slotLabel(kind: OwnerKind, value: string): string {
  return ASSET_SLOTS[kind].find((s) => s.value === value)?.label || value;
}

/** Studio image jobs that have a picture to save (saved ones can be saved again). */
export function finishedImageJobs(jobs: StudioJob[]): StudioJob[] {
  return jobs.filter((j) => j.output_kind === "image" && ["completed", "saved"].includes(j.status));
}

/**
 * Generation reads the FIRST hero, so a new main picture only takes effect
 * if older heroes step aside. Moves them to the plain reference slot.
 */
export async function demoteOtherHeroes(kind: OwnerKind, assets: Asset[], keepId: number): Promise<number> {
  const others = assets.filter((a) => a.asset_type === "hero" && a.id !== keepId);
  const fallback = kind === "avatar" ? "reference_sheet" : "reference";
  await Promise.all(others.map((a) => api.updateAsset(a.id, { asset_type: fallback })));
  return others.length;
}

function useEscape(onClose: () => void) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
}

/**
 * Copy a finished Studio picture to a character or scene, in a slot, and say
 * so. A new main picture moves the ones before it to the reference slot.
 */
export async function saveAsPicture(
  toast: ReturnType<typeof useToast>,
  jobId: number,
  to: { kind: OwnerKind; id: number; name: string },
  slot: string
): Promise<Asset> {
  const asset = await api.saveStudioJob(jobId, { owner_kind: to.kind, owner_id: to.id, asset_type: slot });
  // The asset exists now; a demotion failure must not look like a failed
  // save, or a retry would make a duplicate (second) main picture.
  const refLabel = slotLabel(to.kind, to.kind === "avatar" ? "reference_sheet" : "reference");
  let demoted = 0;
  let demoteFailed = false;
  if (slot === "hero") {
    try {
      // Re-read the owner so heroes added since the dialog opened count too.
      const fresh = to.kind === "avatar" ? await api.getAvatar(to.id) : await api.getIngredient(to.id);
      demoted = await demoteOtherHeroes(to.kind, fresh.assets, asset.id);
    } catch {
      demoteFailed = true;
    }
  }
  toast.success(
    `Saved to ${to.name} as ${slotLabel(to.kind, slot)}` + (demoted ? ` (previous main picture moved to ${refLabel})` : "")
  );
  if (demoteFailed) toast.error(`Saved, but couldn't move the old main picture to ${refLabel}`);
  return asset;
}

/** From a card in Cast: pick a finished Studio picture and copy it there, in a chosen slot. */
export function AssignDialog({
  owner,
  onClose,
  onSaved,
}: {
  owner: { kind: OwnerKind; id: number; name: string };
  onClose: () => void;
  onSaved: (asset: Asset) => void;
}) {
  const toast = useToast();
  useEscape(onClose);
  const [jobs, setJobs] = useState<StudioJob[] | null>(null);
  const [pickedJobId, setPickedJobId] = useState<number | null>(null);
  const [slot, setSlot] = useState("hero");
  const [busy, setBusy] = useState(false);
  const slots = ASSET_SLOTS[owner.kind];

  useEffect(() => {
    api
      .listStudioJobs({ output_kind: "image", status: "completed", limit: 200 })
      .then((js) => setJobs(finishedImageJobs(js)))
      .catch(() => setJobs([]));
  }, []);

  const save = async () => {
    if (!pickedJobId) return;
    setBusy(true);
    try {
      onSaved(await saveAsPicture(toast, pickedJobId, owner, slot));
    } catch (e) {
      toast.error(errorText(e, "Couldn't save the picture"));
    }
    setBusy(false);
  };

  const titleId = "assign-dialog-h";
  return (
    <div className="fixed inset-0 z-40 bg-black/70 flex items-center justify-center p-4" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="card w-full max-w-2xl p-5 max-h-[85vh] overflow-y-auto space-y-4"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-3">
          <h2 id={titleId} className="text-lg font-medium">
            Add a Studio image to {owner.name}
          </h2>
          <button className="text-ink-300 hover:text-white p-2 -m-2" onClick={onClose} aria-label="Close">
            ✕
          </button>
        </div>

        <fieldset>
          <legend className="label">Studio image</legend>
          {jobs === null ? (
            <div className="text-sm text-ink-400">Loading…</div>
          ) : jobs.length === 0 ? (
            <div className="text-sm text-ink-400">
              No finished Studio images yet. Generate one in{" "}
              <a href="/studio" className="underline">Studio</a>, then come back.
            </div>
          ) : (
            <ul className="grid grid-cols-3 sm:grid-cols-4 gap-2">
              {jobs.map((j) => (
                <li key={j.id}>
                  <button
                    type="button"
                    onClick={() => setPickedJobId(j.id)}
                    aria-pressed={pickedJobId === j.id}
                    title={j.prompt}
                    className={clsx(
                      "block w-full aspect-9/16 rounded-md overflow-hidden bg-ink-800 border-2 transition",
                      pickedJobId === j.id ? "border-accent" : "border-ink-700 hover:border-ink-500"
                    )}
                  >
                    <img src={api.small(api.studioPreview(j.id), "s")} alt={j.prompt || "Studio image"} className="w-full h-full object-cover" loading="lazy" />
                  </button>
                </li>
              ))}
            </ul>
          )}
        </fieldset>

        <div>
          <label className="label" htmlFor="assign-slot">Use it as</label>
          <select id="assign-slot" className="input" value={slot} onChange={(e) => setSlot(e.target.value)}>
            {slots.map((s) => (
              <option key={s.value} value={s.value}>{s.label}</option>
            ))}
          </select>
        </div>
        {slot === "hero" && (
          <p className="text-xs text-ink-400">
            The main picture is the face/look used for generation. Any current main picture moves to the reference slot.
          </p>
        )}

        <div className="flex justify-end gap-2 pt-1">
          <button className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn-primary disabled:opacity-50"
            disabled={busy || !pickedJobId}
            onClick={save}
          >
            {busy ? "Saving…" : "Save"}
          </button>
        </div>
      </div>
    </div>
  );
}
