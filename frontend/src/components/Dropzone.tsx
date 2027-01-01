"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { errorText } from "@/lib/api";

/** Every image picker's `accept`: HEIC/HEIF is the iPhone camera default
 * (the backend converts it to JPEG). Extensions help pickers that don't know
 * the HEIC MIME types. */
export const IMAGE_ACCEPT = "image/png,image/jpeg,image/webp,image/heic,image/heif,.heic,.heif";

/** True for HEIC/HEIF files, which Chrome, Firefox and Android cannot preview from an object URL. */
export function isHeicFile(f: { type?: string; name?: string }): boolean {
  const t = (f.type || "").toLowerCase();
  return t === "image/heic" || t === "image/heif" || /\.hei[cf]$/i.test(f.name || "");
}

export type DropzoneFileResult =
  | { name: string; ok: true }
  | { name: string; ok: false; error: string };

type Props = {
  accept?: string;
  multiple?: boolean;
  disabled?: boolean;
  hint?: string;
  // Called once per file. Resolves to undefined on success, throws on failure.
  // The parent controls the actual upload + any side effects (e.g. refresh
  // the asset grid). Files are uploaded in parallel up to `concurrency`.
  onUpload: (file: File) => Promise<unknown>;
  concurrency?: number;
  // Called after the *whole* batch settles, so the parent can refresh once
  // instead of after every file.
  onSettled?: (results: DropzoneFileResult[]) => void;
  /** Adds a "Take photo" button (rear camera) on touch devices. */
  capture?: boolean;
  /** Files picked or dropped before this opened: uploaded at once. */
  initial?: File[];
};

export function Dropzone({
  accept = IMAGE_ACCEPT,
  multiple = true,
  disabled = false,
  hint,
  onUpload,
  concurrency = 2,
  onSettled,
  capture = false,
  initial,
}: Props) {
  const input = useRef<HTMLInputElement>(null);
  const camera = useRef<HTMLInputElement>(null);
  const [touch, setTouch] = useState(false);
  useEffect(() => {
    setTouch(Boolean(window.matchMedia?.("(pointer: coarse)").matches));
  }, []);
  const [over, setOver] = useState(false);
  const [progress, setProgress] = useState<
    { id: number; name: string; state: "pending" | "uploading" | "done" | "error"; error?: string }[]
  >([]);
  const nextId = useRef(0);

  const runBatch = useCallback(
    async (files: File[]) => {
      if (!files.length) return;
      // Beside what an earlier pick is still uploading.
      const ids = files.map(() => nextId.current++);
      const mark = (i: number, to: { state: "uploading" | "done" | "error"; error?: string }) =>
        setProgress((p) => p.map((r) => (r.id === ids[i] ? { ...r, ...to } : r)));
      setProgress((p) => [
        ...p.filter((r) => r.state !== "error"),
        ...files.map((f, i) => ({ id: ids[i], name: f.name, state: "pending" as const })),
      ]);

      const results: DropzoneFileResult[] = new Array(files.length);
      let cursor = 0;
      const workers = Array.from({ length: Math.min(concurrency, files.length) }, async () => {
        while (true) {
          const i = cursor++;
          if (i >= files.length) return;
          mark(i, { state: "uploading" });
          try {
            await onUpload(files[i]);
            results[i] = { name: files[i].name, ok: true };
            mark(i, { state: "done" });
          } catch (e) {
            const msg = errorText(e, "Upload failed");
            results[i] = { name: files[i].name, ok: false, error: msg };
            mark(i, { state: "error", error: msg });
          }
        }
      });
      await Promise.all(workers);
      onSettled?.(results);
      // Clear the per-file list shortly after success so the drawer doesn't
      // accumulate stale rows across batches; keep errors visible.
      setTimeout(() => {
        setProgress((p) => p.filter((r) => r.state !== "done" || !ids.includes(r.id)));
      }, 1800);
    },
    [concurrency, onUpload, onSettled]
  );

  const started = useRef(false);
  useEffect(() => {
    if (started.current || !initial?.length) return;
    started.current = true;
    runBatch(initial);
  }, [initial, runBatch]);

  const onFiles = (list: FileList | null) => {
    if (!list || disabled) return;
    runBatch(Array.from(list));
  };

  return (
    <div className="space-y-2">
      <div
        onDragOver={(e) => {
          if (disabled) return;
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          onFiles(e.dataTransfer.files);
        }}
        onClick={() => !disabled && input.current?.click()}
        role="button"
        tabIndex={disabled ? -1 : 0}
        onKeyDown={(e) => {
          if (disabled) return;
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            input.current?.click();
          }
        }}
        aria-disabled={disabled}
        className={clsx(
          "rounded-lg border border-dashed p-4 text-center transition cursor-pointer select-none",
          disabled
            ? "border-ink-800 text-ink-400 cursor-not-allowed"
            : over
            ? "border-accent bg-accent/10 text-ink-100"
            : "border-ink-700 hover:border-ink-500 text-ink-300"
        )}
      >
        <div className="text-sm">
          {over ? "Drop files to upload" : touch ? "Tap to choose pictures" : "Drag files here or click to browse"}
        </div>
        {hint && <div className="text-xs text-ink-400 mt-1">{hint}</div>}
        <input
          ref={input}
          type="file"
          hidden
          accept={accept}
          multiple={multiple}
          onChange={(e) => {
            onFiles(e.target.files);
            // Reset so re-selecting the same file still fires onChange.
            e.target.value = "";
          }}
        />
      </div>

      {capture && touch && (
        <>
          <button
            type="button"
            className="btn-ghost text-xs w-full"
            disabled={disabled}
            onClick={() => camera.current?.click()}
          >
            📷 Take photo
          </button>
          <input
            ref={camera}
            type="file"
            hidden
            accept="image/*"
            capture="environment"
            aria-label="Take a photo with the camera"
            onChange={(e) => {
              onFiles(e.target.files);
              e.target.value = "";
            }}
          />
        </>
      )}

      {progress.length > 0 && (
        <ul className="space-y-1 text-xs">
          {progress.map((r) => (
            <li
              key={r.id}
              className={clsx(
                "flex flex-wrap items-center gap-x-2 rounded-sm px-2 py-1",
                r.state === "done" && "bg-emerald-500/10 text-emerald-300",
                r.state === "error" && "bg-red-500/10 text-red-300",
                (r.state === "uploading" || r.state === "pending") && "bg-ink-800 text-ink-200"
              )}
            >
              <span className="w-4 text-center">
                {r.state === "done" ? "✓" : r.state === "error" ? "✕" : r.state === "uploading" ? "…" : "·"}
              </span>
              <span className="truncate flex-1">{r.name}</span>
              {r.state === "error" && r.error && <span className="basis-full pl-6 break-words">{r.error}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
