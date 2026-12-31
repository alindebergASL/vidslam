"use client";
import { useEffect, useRef, useState } from "react";
import { Dialog } from "@/components/Dialog";
import { Dropzone } from "@/components/Dropzone";
import { OwnerSelect } from "@/components/FrameFromVideo";
import { NOBODY, parseOwner } from "@/components/StudioOwner";
import { api, ApiError, Avatar, FRAME_VIDEO_MAX_MB, Ingredient, StudioJob } from "@/lib/api";

const wait = (seconds: number) => new Promise((done) => setTimeout(done, seconds * 1000));

/** Uploads one photo. Many at once can reach the server's limit: it says
 *  when to go on, and this waits for that. */
async function uploadPhoto(file: File, owner: string, folderId?: number | null): Promise<StudioJob> {
  if (file.type.startsWith("video/")) throw new Error("That's a video. Add it with Upload → A video…");
  if (file.size > FRAME_VIDEO_MAX_MB * 1024 * 1024)
    throw new Error(`This photo is larger than ${FRAME_VIDEO_MAX_MB} MB. Pick a smaller one.`);
  for (let tries = 0; ; tries++) {
    try {
      return await api.uploadPhoto(file, parseOwner(owner), folderId);
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 429 || tries >= 10) throw e;
      await wait(Math.min(60, Math.max(1, Number(e.headers.get("Retry-After")) || 5)));
    }
  }
}

/**
 * Upload photos from this device as Studio pictures, for nobody unless
 * someone is picked. A safety check looks at each one first (a vision call
 * that costs a fraction of a cent). The window can be closed meanwhile.
 */
export function UploadPhotosDialog({
  avatars,
  ingredients,
  defaultOwner,
  folderId,
  folderName,
  initial,
  onClose,
  onAdded,
}: {
  avatars: Avatar[];
  ingredients: Ingredient[];
  /** "avatar:3" or "ingredient:5"; left out = nobody yet. */
  defaultOwner?: string;
  /** The Studio folder they go in. */
  folderId?: number | null;
  folderName?: string;
  /** Dropped on the page: uploaded at once. */
  initial?: File[];
  onClose: () => void;
  /** Once per pick, when all of it is done. `stillOpen`: the window is, and lists what failed. */
  onAdded: (added: StudioJob[], failed: { name: string; error: string }[], stillOpen: boolean) => void;
}) {
  const [owner, setOwner] = useState(defaultOwner || NOBODY);
  const [busy, setBusy] = useState(0);
  const added = useRef<StudioJob[]>([]);
  const going = useRef(0); // photos not done yet, over all picks
  const failedOnce = useRef(false);
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);

  const count = (by: number) => {
    going.current += by;
    setBusy(going.current);
  };

  return (
    <Dialog title="Upload photos" onClose={onClose}>
      <p className="text-xs text-ink-300">
        They go in {folderName ? <>the folder {folderName}</> : "Studio"}, ready to change, animate or save to a
        character. A safety check looks at each photo first (it costs a fraction of a cent), and photos that show
        anyone under 18 can&apos;t be added.
      </p>
      <OwnerSelect id="photos-owner" label="Who are they for" avatars={avatars} ingredients={ingredients} value={owner} onChange={setOwner} />
      <Dropzone
        capture
        initial={initial}
        hint={`HEIC, JPEG, PNG or WebP, up to ${FRAME_VIDEO_MAX_MB} MB each. Pick as many as you like.`}
        onUpload={async (file) => {
          if (going.current === 0) failedOnce.current = false; // a new pick clears the list
          count(1);
          try {
            added.current.push(await uploadPhoto(file, owner, folderId));
          } finally {
            count(-1);
          }
        }}
        onSettled={(results) => {
          const failed = results.flatMap((r) => (r.ok ? [] : [{ name: r.name, error: r.error }]));
          if (failed.length > 0) failedOnce.current = true;
          onAdded(added.current.splice(0), failed, open.current);
          if (open.current && going.current === 0 && !failedOnce.current) onClose();
        }}
      />
      <div className="flex flex-wrap items-center gap-2 justify-end">
        {busy > 0 && (
          <p className="text-xs text-ink-400 mr-auto" role="status">
            Uploading and checking… you can close this meanwhile.
          </p>
        )}
        <button type="button" className="btn-ghost text-sm" onClick={onClose}>
          Close
        </button>
      </div>
    </Dialog>
  );
}

/** Photos dragged from the desktop onto the page open "Upload photos" with them. */
export function DropPhotos({ onDrop }: { onDrop: (files: File[]) => void }) {
  const [over, setOver] = useState(false);
  const dropRef = useRef(onDrop);
  dropRef.current = onDrop;

  useEffect(() => {
    // A picture of the page itself being dragged also counts as a file.
    let fromPage = false;
    const files = (e: DragEvent) => !fromPage && Boolean(e.dataTransfer?.types.includes("Files"));
    const busy = () => document.querySelector('[role="dialog"]') !== null;
    const start = () => {
      fromPage = true;
    };
    const end = () => {
      fromPage = false;
    };
    const dragOver = (e: DragEvent) => {
      if (!files(e)) return;
      if (e.defaultPrevented) return setOver(false); // over a drop area of its own
      e.preventDefault(); // else the browser would open the file in place of Studio
      if (busy() && e.dataTransfer) e.dataTransfer.dropEffect = "none";
      else setOver(true);
    };
    const leave = (e: DragEvent) => {
      if (!e.relatedTarget) setOver(false);
    };
    const drop = (e: DragEvent) => {
      setOver(false);
      if (!files(e) || e.defaultPrevented) return;
      e.preventDefault();
      const dropped = Array.from(e.dataTransfer?.files ?? []);
      if (dropped.length > 0 && !busy()) dropRef.current(dropped);
    };
    const all: [string, (e: DragEvent) => void][] = [
      ["dragstart", start],
      ["dragend", end],
      ["dragover", dragOver],
      ["dragleave", leave],
      ["drop", drop],
    ];
    all.forEach(([name, f]) => window.addEventListener(name, f as EventListener));
    return () => all.forEach(([name, f]) => window.removeEventListener(name, f as EventListener));
  }, []);

  if (!over) return null;
  return (
    <div className="fixed inset-2 z-40 grid place-items-center rounded-lg border-2 border-dashed border-accent bg-ink-950/80 pointer-events-none">
      <p className="text-lg text-ink-100">Drop photos to add them to Studio</p>
    </div>
  );
}
