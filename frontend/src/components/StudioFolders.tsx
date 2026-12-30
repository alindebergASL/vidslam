"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { api, errorText, type StudioFolder, type StudioFolders } from "@/lib/api";
import type { StudioPlace } from "@/lib/studioPlace";
import { Dialog } from "./Dialog";
import { useToast } from "./Toaster";

/** The folders with their counts. `changed` is anything that changes when a count may have. */
export function useStudioFolders(changed: string) {
  const [data, setData] = useState<StudioFolders | null>(null);
  const seq = useRef(0);
  const refresh = useCallback(async () => {
    const mine = ++seq.current;
    const next = await api.studioFolders();
    if (mine === seq.current) setData(next);
  }, []);
  useEffect(() => {
    const t = setTimeout(() => refresh().catch(() => undefined), 300);
    return () => clearTimeout(t);
  }, [changed, refresh]);
  return { data, refresh };
}

/** One row: Everything, Unsorted, each folder, New folder. It scrolls sideways when it's too long. */
export function FolderBar({
  data,
  place,
  onOpen,
  onChanged,
  onEmptied,
}: {
  data: StudioFolders;
  place: StudioPlace;
  onOpen: (place: StudioPlace) => void;
  /** After a folder was made, renamed or deleted. */
  onChanged: () => Promise<void> | void;
  /** After the bin was emptied, or a part of it. */
  onEmptied: () => Promise<void> | void;
}) {
  const toast = useToast();
  const [emptying, setEmptying] = useState(false);
  const [naming, setNaming] = useState<StudioFolder | "new" | null>(null);
  const open = data.folders.find((f) => f.id === place) || null;
  const chip = (key: string, target: StudioPlace, name: string, count: number, title: string) => (
    <button
      key={key}
      type="button"
      onClick={() => onOpen(target)}
      aria-pressed={place === target}
      title={title}
      className={clsx("chip text-xs shrink-0", place === target && "chip-active")}
    >
      <span className="max-w-[180px] truncate">{name}</span>
      <span className={place === target ? "opacity-70" : "text-ink-400"}>{count}</span>
    </button>
  );
  const remove = async (f: StudioFolder) => {
    if (!window.confirm(`Delete the folder "${f.name}"? What's in it stays in Studio.`)) return;
    try {
      await api.deleteStudioFolder(f.id);
      onOpen("all");
      toast.success("Folder deleted");
      await onChanged();
    } catch (e) {
      toast.error(errorText(e, "Couldn't delete the folder"));
    }
  };
  const empty = async () => {
    const stay = (n: number) =>
      n > 0 ? ` ${n === 1 ? "1 is" : `${n} are`} used in a storyboard or a story, so ${n === 1 ? "it stays" : "they stay"}.` : "";
    setEmptying(true);
    try {
      // Asked about what is in it now, not when the page counted; what another device puts in later stays.
      const now = await api.studioBin();
      const n = now.count - now.in_use;
      if (n > 0) {
        const has = `${now.picked === 1 ? "has" : "have"} a star or a name.`;
        const kept = now.picked === 0 ? "" : n === 1 ? ` It ${has}` : ` ${now.picked} of them ${has}`;
        const ask = `Delete ${n === 1 ? "1 result" : `${n} results`} in the bin for good?${kept}${stay(now.in_use)} This can't be undone.`;
        if (!window.confirm(ask)) {
          setEmptying(false);
          return;
        }
        const { deleted, in_use } = await api.emptyStudioBin(now.until);
        toast.success(`Deleted ${deleted === 1 ? "1 result" : `${deleted} results`} for good.${stay(in_use)}`, { duration: 8000 });
      } else toast.info(now.count > 0 ? `Nothing to delete.${stay(now.in_use)}` : "The bin is empty");
    } catch (e) {
      toast.error(errorText(e, "Couldn't empty the bin"));
    }
    await onEmptied();
    setEmptying(false);
  };
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2" role="group" aria-label="Folders">
      <div className="flex min-w-0 max-w-full items-center gap-2 overflow-x-auto pb-1">
        {chip("all", "all", "Everything", data.everything, "Every Studio result")}
        {chip("unsorted", "unsorted", "Unsorted", data.unsorted, "For nobody yet and not in a folder")}
        {data.folders.map((f) => chip(`f${f.id}`, f.id, f.name, f.count, f.name))}
        <button type="button" className="chip text-xs shrink-0" onClick={() => setNaming("new")}>
          + New folder
        </button>
        {(data.binned > 0 || place === "bin") &&
          chip("bin", "bin", "Bin", data.binned, `What you deleted or put aside, for ${data.bin_days} days`)}
      </div>
      {place === "bin" && (
        <>
          <p className="text-xs text-ink-300">
            What is here is deleted for good {data.bin_days} days after it went in. Until then you can put it back. Star it,
            name it, keep it with someone or move it to a folder, and it leaves the bin too. What already had a star or a name
            waits until you delete it here.
          </p>
          {data.binned > 0 && (
            <button type="button" className="btn-ghost text-xs hover:text-accent" onClick={empty} disabled={emptying}>
              {emptying ? "Emptying…" : "Empty bin"}
            </button>
          )}
        </>
      )}
      {open && (
        <div className="flex gap-2">
          <button type="button" className="btn-ghost text-xs" onClick={() => setNaming(open)}>
            Rename folder
          </button>
          <button type="button" className="btn-ghost text-xs" onClick={() => remove(open)}>
            Delete folder
          </button>
        </div>
      )}
      {naming && (
        <FolderNameDialog
          folder={naming === "new" ? null : naming}
          onClose={() => setNaming(null)}
          onDone={async (f) => {
            const made = naming === "new";
            setNaming(null);
            await onChanged();
            if (made) onOpen(f.id);
          }}
        />
      )}
    </div>
  );
}

function FolderNameDialog({
  folder,
  onClose,
  onDone,
}: {
  /** null = a new one. */
  folder: StudioFolder | null;
  onClose: () => void;
  onDone: (f: StudioFolder) => void;
}) {
  const [name, setName] = useState(folder?.name || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      onDone(folder ? await api.renameStudioFolder(folder.id, name) : await api.createStudioFolder(name));
    } catch (err) {
      setError(errorText(err, "Couldn't save the folder"));
      setBusy(false);
    }
  };
  return (
    <Dialog title={folder ? "Rename folder" : "New folder"} onClose={onClose}>
      <form onSubmit={save} className="space-y-3">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={60}
          placeholder="Folder name"
          aria-label="Folder name"
          className="input w-full"
        />
        {error && <p className="text-xs text-accent" role="alert">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className="btn-ghost text-sm" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary text-sm" disabled={busy || !name.trim()}>
            {folder ? "Rename" : "Create folder"}
          </button>
        </div>
      </form>
    </Dialog>
  );
}

/** Pick where results go: a folder, a new one, or none. */
export function MoveDialog({
  ids,
  from,
  folders,
  onClose,
  onMove,
}: {
  ids: number[];
  /** The folder they are all in now (left out of the list); undefined = they differ. */
  from: number | null | undefined;
  folders: StudioFolder[];
  onClose: () => void;
  /** Moves them and closes; false = it failed (and said so). */
  onMove: (folder: StudioFolder | null) => Promise<boolean>;
}) {
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const move = async (folder: StudioFolder | null) => {
    setBusy(true);
    if (!(await onMove(folder))) setBusy(false);
  };
  const create = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await move(await api.createStudioFolder(name));
    } catch (err) {
      setError(errorText(err, "Couldn't make the folder"));
      setBusy(false);
    }
  };
  const row = "w-full text-left rounded-md px-3 py-2 text-sm hover:bg-ink-800 disabled:opacity-50 flex justify-between gap-3";
  return (
    <Dialog title={ids.length === 1 ? "Move to a folder" : `Move ${ids.length} results`} onClose={onClose}>
      <div className="max-h-[45vh] overflow-y-auto">
        {folders
          .filter((f) => f.id !== from)
          .map((f) => (
            <button key={f.id} type="button" className={row} disabled={busy} onClick={() => move(f)}>
              <span className="truncate">{f.name}</span>
              <span className="text-ink-400">{f.count}</span>
            </button>
          ))}
        {from !== null && (
          <button type="button" className={row} disabled={busy} onClick={() => move(null)}>
            No folder
          </button>
        )}
      </div>
      <form onSubmit={create} className="mt-3 flex gap-2 border-t border-ink-800 pt-3">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={60}
          placeholder="New folder name"
          aria-label="New folder name"
          className="input text-sm flex-1 min-w-0"
        />
        <button type="submit" className="btn-primary text-sm" disabled={busy || !name.trim()}>
          Create and move
        </button>
      </form>
      {error && <p className="mt-2 text-xs text-accent" role="alert">{error}</p>}
      <p className="mt-3 text-xs text-ink-400">Moving something doesn&apos;t change who it is for.</p>
    </Dialog>
  );
}
