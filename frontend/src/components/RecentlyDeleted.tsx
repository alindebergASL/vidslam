"use client";

import { useEffect, useState } from "react";
import { api, errorText, type DeletedCast } from "@/lib/api";
import { serverDate } from "@/lib/days";
import { useToast } from "./Toaster";

/** "in 47 hours", "in 20 minutes". */
function timeLeft(iso: string): string {
  const minutes = Math.max(0, Math.round(((serverDate(iso)?.getTime() ?? 0) - Date.now()) / 60_000));
  if (minutes < 1) return "any minute now";
  if (minutes < 60) return `in ${minutes} minute${minutes === 1 ? "" : "s"}`;
  const hours = Math.floor(minutes / 60);
  return `in ${hours} hour${hours === 1 ? "" : "s"}`;
}

/** Deleted characters, scenes, styles and objects, to put back for a while.
 *  `adult`: this deployment has the "Adult content allowed" tick. */
export function RecentlyDeleted({ adult }: { adult: boolean }) {
  const toast = useToast();
  const [items, setItems] = useState<DeletedCast[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<number | null>(null);

  const load = async () => {
    try {
      setItems(await api.castBin());
      setError(null);
    } catch (e) {
      setError(errorText(e, "Couldn't load what was deleted"));
    }
  };
  useEffect(() => {
    load();
  }, []);

  const act = async (item: DeletedCast, run: () => Promise<void>, done: string, failed: string) => {
    setBusy(item.id);
    try {
      await run();
      toast.success(done);
    } catch (e) {
      toast.error(errorText(e, failed));
    } finally {
      setBusy(null);
      await load();
    }
  };
  const putBack = (item: DeletedCast) =>
    act(item, () => api.restoreCast(item.id), `${item.name} is back in Cast`, "Couldn't put it back");
  const forGood = (item: DeletedCast) => {
    if (!window.confirm(`Delete ${item.name} and its pictures for good? This can't be undone.`)) return;
    act(item, () => api.deleteCastForGood(item.id), `Deleted ${item.name} for good`, "Couldn't delete it");
  };

  return (
    <section className="card p-4 mb-6" aria-labelledby="deleted-heading">
      <h2 id="deleted-heading" className="text-lg font-medium">
        Recently deleted
      </h2>
      <p className="text-sm text-ink-300 mt-1 mb-4">
        Characters, scenes, styles and objects you deleted wait here for 48 hours. After that they and their pictures are
        deleted for good.
      </p>
      {error && (
        <div role="alert" className="text-sm text-accent mb-4">
          {error}
        </div>
      )}
      {!items && !error && <div className="h-20 skeleton" aria-busy="true" />}
      {items?.length === 0 && <p className="text-sm text-ink-300 py-6 text-center">Nothing here.</p>}
      {items && items.length > 0 && (
        <ul className="divide-y divide-ink-800">
          {items.map((item) => (
            <li key={item.id} className="py-3 flex flex-wrap items-center gap-3">
              <div className="w-14 h-14 shrink-0 rounded-sm overflow-hidden bg-ink-800">
                {item.pictures > 0 && (
                  <img src={api.castBinPicture(item.id)} alt="" loading="lazy" className="w-full h-full object-cover object-top" />
                )}
              </div>
              <div className="min-w-0 flex-1 basis-40">
                <div className="text-sm font-medium truncate">{item.name}</div>
                <div className="text-xs text-ink-300">
                  <span className="capitalize">{item.kind === "avatar" ? "Character" : item.ingredient_kind}</span>
                  {` · ${item.pictures} picture${item.pictures === 1 ? "" : "s"}`}
                  {item.projects > 0 && ` · was in ${item.projects} project${item.projects === 1 ? "" : "s"}`}
                </div>
                <div className="text-xs text-ink-400">Deleted for good {timeLeft(item.gone_at)}</div>
              </div>
              <div className="flex gap-2">
                <button
                  type="button"
                  className="btn-ghost text-xs"
                  disabled={busy !== null}
                  onClick={() => putBack(item)}
                  aria-label={`Put back ${item.name}`}
                >
                  {busy === item.id ? "Working…" : "Put back"}
                </button>
                <button
                  type="button"
                  className="btn-ghost text-xs hover:text-accent"
                  disabled={busy !== null}
                  onClick={() => forGood(item)}
                  aria-label={`Delete ${item.name} for good`}
                >
                  Delete now
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
      <p className="text-xs text-ink-400 mt-4">
        What you put back is in the same projects again.
        {adult && " “Adult content allowed” stays off until you tick it again."} Studio results have their own bin, in Studio.
      </p>
    </section>
  );
}
