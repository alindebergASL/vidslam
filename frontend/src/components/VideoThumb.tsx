"use client";
import clsx from "clsx";
import { useState } from "react";
import { PictureInFrame } from "@/components/PictureInFrame";
import { api } from "@/lib/api";

/** Small wide thumbnail of a video from a backend-relative URL (an upright one
 *  is shown whole); blank tile when missing. */
export function VideoThumb({ url, className }: { url: string | null | undefined; className?: string }) {
  const [broken, setBroken] = useState(false);
  return (
    <div
      className={clsx("aspect-video rounded-md bg-ink-800 overflow-hidden flex items-center justify-center", className)}
      onErrorCapture={() => setBroken(true)}
    >
      {url && !broken ? (
        <PictureInFrame url={api.backendUrl(url)} />
      ) : (
        <span className="text-ink-400 text-lg" aria-hidden>▷</span>
      )}
    </div>
  );
}

/** Message for an API failure: the backend's plain-language detail when there is one. */
export function errText(e: unknown, fallback: string): string {
  const any = e as { detail?: unknown; message?: unknown } | null;
  if (any && typeof any.detail === "string" && any.detail) return any.detail;
  if (any && typeof any.message === "string" && any.message) return any.message;
  return fallback;
}
