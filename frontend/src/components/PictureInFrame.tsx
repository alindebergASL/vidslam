"use client";
import clsx from "clsx";
import { useState } from "react";

/** A picture in a wide frame: a wide one fills it, an upright or square one
 *  is shown whole over a dim blurred copy (as story_compose.fit_picture does
 *  in a story's video), never cropped to its middle. */
export function PictureInFrame({ url, className }: { url: string; className?: string }) {
  const [upright, setUpright] = useState(false);
  return (
    <span className={clsx("relative block h-full w-full overflow-hidden", className)}>
      <img
        src={url}
        alt=""
        loading="lazy"
        className={clsx("absolute inset-0 h-full w-full object-cover", upright && "scale-110 blur-sm brightness-50")}
        onLoad={(e) => setUpright(e.currentTarget.naturalWidth / e.currentTarget.naturalHeight < 1.25)}
      />
      {upright && <img src={url} alt="" className="absolute inset-0 h-full w-full object-contain" />}
    </span>
  );
}
