"use client";
import { useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { Dialog } from "@/components/Dialog";
import { useToast } from "@/components/Toaster";
import { IMAGE_ACCEPT } from "@/components/Dropzone";
import { askBeforeDiscard, loopAtStakeText, ownPictureVideo } from "@/components/ambient/shared";
import { api, AmbientScene, DEFAULT_AMBIENT_CONFIG, errorText } from "@/lib/api";

/** Pictures the user brought (services.ambient.OWN_PICTURE). */
const OWN_PICTURE = ["upload", "studio", "asset"];

export type PickedImage = { kind: "studio" | "asset"; id: number; url: string; label: string };

const ORIGIN_LABEL: Record<string, string> = {
  upload: "Your upload",
  generated: "Made for this scene",
  studio: "From Studio",
  asset: "From your Cast",
};

/** Studio image results + Cast images, for the "Choose" dialog. */
async function loadChoices(): Promise<PickedImage[]> {
  const [jobs, avatars, ingredients] = await Promise.all([
    api.listStudioJobs({ output_kind: "image", status: "completed", limit: 200 }).catch(() => []),
    api.listAvatars().catch(() => []),
    api.listIngredients().catch(() => []),
  ]);
  const studio: PickedImage[] = jobs
    .filter((j) => j.output_kind === "image" && ["completed", "saved"].includes(j.status))
    .map((j) => ({ kind: "studio", id: j.id, url: api.studioPreview(j.id), label: j.prompt || "Studio image" }));
  const cast: PickedImage[] = [...ingredients, ...avatars].flatMap((o) =>
    (o.assets ?? [])
      .filter((a) => (a.mime_type || "").startsWith("image/"))
      .map((a) => ({ kind: "asset" as const, id: a.id, url: api.publicAsset(a.public_token), label: `${o.name} · ${a.asset_type}` }))
  );
  return [...studio, ...cast];
}

/** Modal grid of Studio + Cast images. */
export function PicturePicker({ onPick, onClose }: { onPick: (p: PickedImage) => void; onClose: () => void }) {
  const [items, setItems] = useState<PickedImage[] | null>(null);
  useEffect(() => {
    loadChoices().then(setItems);
  }, []);
  return (
    <Dialog title="Choose a picture" onClose={onClose} className="max-w-3xl">
      {items === null ? (
        <div className="text-sm text-ink-400">Loading…</div>
      ) : items.length === 0 ? (
        <div className="text-sm text-ink-400">
          No pictures yet. Make one in Studio, or add pictures to your Cast, then come back.
        </div>
      ) : (
        <ul className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-3">
          {items.map((it) => (
            <li key={`${it.kind}-${it.id}`}>
              <button
                type="button"
                onClick={() => onPick(it)}
                className="group block w-full text-left"
                title={it.label}
              >
                <div className="aspect-video rounded-md overflow-hidden bg-ink-800 border border-ink-700 group-hover:border-iris/60">
                  <img src={api.small(it.url, "s")} alt="" className="w-full h-full object-contain" loading="lazy" />
                </div>
                <div className="text-xs text-ink-300 mt-1 truncate">
                  <span className="text-ink-400">{it.kind === "studio" ? "Studio" : "Cast"} · </span>
                  {it.label}
                </div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </Dialog>
  );
}

/** What happens to the picture, for the scene's source. */
export function pictureUse(source: string): string {
  return source === "image_drift"
    ? "The video is this picture, slowly zooming in and back out. No other picture is made."
    : "The loop starts and ends on this picture, so the video is built from it.";
}

/** Scene page card: show, upload, choose, generate or remove the scene picture. */
export function ScenePicture({
  scene,
  onChange,
  disabled,
}: {
  scene: AmbientScene;
  onChange: (s: AmbientScene) => void;
  disabled?: boolean;
}) {
  const toast = useToast();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [picking, setPicking] = useState(false);
  const origin = scene.config.picture_origin;
  const has = !!scene.picture_ready;
  // Generating over a picture you brought replaces it: say so, and price it.
  const own = has && OWN_PICTURE.includes(origin);
  const cost = scene.picture_cost != null && scene.picture_cost >= 0.005 ? `about $${scene.picture_cost.toFixed(2)}` : "";
  // Nothing to make a picture from: no description, and the preset is the default one.
  // (/new stores "the scene in the given image" for a picture with no description.)
  const described = scene.config.scene_prompt.trim();
  const nothingToDescribe =
    (!described || described.toLowerCase() === "the scene in the given image") &&
    (scene.config.scene_preset === "custom" || scene.config.scene_preset === DEFAULT_AMBIENT_CONFIG.scene_preset);
  // A video scene made from your picture hides the preset, look and picture
  // model in Settings (they don't change its clip), yet a generated picture
  // would be made from them: remove the picture first to see and set them.
  const hiddenStill = own && ownPictureVideo(scene.config);
  // With no picture, only a custom scene with no description has nothing to
  // make one from (a preset has its own prompt): as the server refuses.
  const noText = !described || described.toLowerCase() === "the scene in the given image";
  const blocked = own ? nothingToDescribe : !has && noText && scene.config.scene_preset === "custom";

  // Every picture change needs a new loop: when one is already made, ask
  // first and say about what it cost (the server refuses without the flag).
  const run = async (
    key: string,
    action: string,
    fn: (discardLoop: boolean) => Promise<AmbientScene>,
    ok: string,
    // The caller already asked (and said what is discarded).
    confirmed = false
  ) => {
    setBusy(key);
    try {
      const next = confirmed ? await fn(true) : await askBeforeDiscard(scene, true, action, fn);
      if (!next) return;
      onChange(next);
      toast.success(ok);
    } catch (e: any) {
      toast.error(errorText(e, "Picture update failed"));
    } finally {
      setBusy(null);
    }
  };
  const lock = disabled || busy !== null;

  return (
    <section className="card p-4" aria-labelledby="picture-h">
      <div className="flex flex-col sm:flex-row gap-4">
        <div
          className={clsx(
            "shrink-0 rounded-md overflow-hidden bg-ink-800 border border-ink-700 flex items-center justify-center",
            scene.aspect_ratio === "9:16" ? "w-28 aspect-9/16" : scene.aspect_ratio === "1:1" ? "w-36 aspect-square" : "w-full sm:w-56 aspect-video"
          )}
        >
          {has ? (
            <img
              src={api.ambientPictureUrl(scene.id, scene.picture_version || scene.updated_at)}
              alt="Scene picture"
              className="w-full h-full object-cover"
            />
          ) : (
            <span className="text-xs text-ink-400 px-3 text-center">No picture yet</span>
          )}
        </div>
        <div className="min-w-0 flex-1">
          <h2 id="picture-h" className="text-base font-medium">Picture</h2>
          <p className="text-xs text-ink-400 mt-0.5">
            {has
              ? `${ORIGIN_LABEL[origin] ?? "Your picture"}. ${pictureUse(scene.config.source)}`
              : "Made from your description when you make the loop. Or start from a picture of your own."}
          </p>
          {has && scene.loop_status === "pending" && (
            <p className="text-xs text-amber-300 mt-1">
              No video has been made from this picture yet. If it looks right, make the loop below.
            </p>
          )}
          <div className="flex flex-wrap gap-2 mt-3">
            <button type="button" className="btn-ghost text-xs" disabled={lock} onClick={() => fileRef.current?.click()}>
              {busy === "upload" ? "Uploading…" : has ? "Upload another" : "Upload"}
            </button>
            <button type="button" className="btn-ghost text-xs" disabled={lock} onClick={() => setPicking(true)}>
              Choose from Studio / Cast
            </button>
            <button
              type="button"
              className="btn-ghost text-xs"
              disabled={lock || hiddenStill || blocked}
              title={
                hiddenStill
                  ? "Remove your picture first, to choose the ready-made scene, look and picture model for a new one"
                  : blocked
                  ? "Describe the scene in Settings first: there is nothing to make a picture from"
                  : own
                  ? "Makes a new picture from the description and replaces yours"
                  : "See the scene as a picture before paying for any video"
              }
              onClick={() => {
                if (!own) {
                  run("gen", "Making a new picture", (d) => api.generateAmbientPicture(scene.id, d), "Picture ready");
                  return;
                }
                // One question covers both: the picture and any loop made from it.
                const stake = scene.loop_at_stake ? ` This also discards ${loopAtStakeText(scene)}.` : "";
                if (
                  !window.confirm(
                    `Replace your picture with a new one made from the description${cost ? ` (${cost})` : ""}? Your picture is not kept.${stake}`
                  )
                )
                  return;
                run("gen", "", (d) => api.generateAmbientPicture(scene.id, d), "Picture ready", true);
              }}
            >
              <span>
                {busy === "gen"
                  ? "Making the picture…"
                  : own
                  ? "Replace with a new picture"
                  : origin === "generated"
                  ? "Make a new picture"
                  : "Make the picture"}
                {busy !== "gen" && cost && <span className="text-ink-300"> · {cost}</span>}
              </span>
            </button>
            {has && (
              <button
                type="button"
                className="text-xs text-ink-400 hover:text-ink-100 px-2"
                disabled={lock}
                onClick={() =>
                  run("clear", "Removing the picture", (d) => api.clearAmbientPicture(scene.id, d), "Picture removed")
                }
              >
                Remove
              </button>
            )}
          </div>
          <input
            ref={fileRef}
            type="file"
            accept={IMAGE_ACCEPT}
            className="hidden"
            aria-label="Upload a scene picture"
            onChange={(e) => {
              const f = e.target.files?.[0];
              e.target.value = "";
              if (f)
                run("upload", "Uploading a new picture", (d) => api.uploadAmbientPicture(scene.id, f, d), "Picture uploaded");
            }}
          />
        </div>
      </div>
      {picking && (
        <PicturePicker
          onClose={() => setPicking(false)}
          onPick={(p) => {
            setPicking(false);
            run(
              "pick",
              "Choosing another picture",
              (d) =>
                api.ambientPictureFrom(scene.id, p.kind === "studio" ? { studio_job_id: p.id } : { asset_id: p.id }, d),
              "Picture set"
            );
          }}
        />
      )}
    </section>
  );
}
