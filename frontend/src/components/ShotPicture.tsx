"use client";
import { useEffect, useMemo, useState } from "react";
import clsx from "clsx";
import { Dialog } from "@/components/Dialog";
import { useToast } from "@/components/Toaster";
import { AutoTextarea } from "@/components/AutoTextarea";
import { priceSuffix, usd, withKnownPrice } from "@/components/ImageOps";
import { editorFor, editorPriceText, ModelOption, pictureIntent } from "@/components/StudioLibrary";
import { PicturePicker } from "@/components/ambient/ScenePicture";
import { api, Asset, errorText, Project, Shot, StudioJob } from "@/lib/api";
import { usePoll } from "@/lib/usePoll";

const RUNNING = ["pending", "submitted", "polling"];
const SHAPES: Record<string, number> = { "9:16": 9 / 16, "16:9": 16 / 9, "1:1": 1 };

/** The Cast pictures a picture of this shot is made with: the shot's own
 *  picks, else the first two of each Cast member (the server's rule). */
function shotReferences(shot: Shot, castAssets: Asset[]): Asset[] {
  const picked = shot.reference_asset_ids_json || [];
  if (picked.length) return castAssets.filter((a) => picked.includes(a.id));
  const seen = new Map<string, number>();
  return castAssets.filter((a) => {
    const who = `${a.owner_kind}-${a.avatar_id ?? a.ingredient_id}`;
    const n = seen.get(who) ?? 0;
    seen.set(who, n + 1);
    return n < 2;
  });
}

/** A still picture of a shot: make some, pick the one its clip starts from. */
export function ShotPictureDialog({
  project,
  shot,
  castAssets,
  clipCost,
  locked,
  onClose,
  onChanged,
}: {
  project: Project;
  shot: Shot;
  castAssets: Asset[];
  /** About what a new clip of this shot costs (null = not known). */
  clipCost: number | null;
  /** Why the picture can't be changed right now (null = it can). */
  locked: string | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const toast = useToast();
  const [prompt, setPrompt] = useState(shot.prompt);
  const [models, setModels] = useState<ModelOption[]>([]);
  const [model, setModel] = useState("");
  const [made, setMade] = useState<StudioJob[] | null>(null);
  const [starting, setStarting] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [picking, setPicking] = useState(false);
  // The address of a chosen picture whose shape isn't the video's ("" = none).
  const [offShape, setOffShape] = useState("");
  const chosen = shot.start_picture ?? null;
  const clipReady = shot.status === "completed" && !!shot.clip_path && !shot.clip_stale;

  const load = async () => {
    try {
      setMade(await api.shotPictures(project.id, shot.id));
    } catch (e) {
      setMade((cur) => cur ?? []);
      toast.error(errorText(e, "Couldn't load this shot's pictures"));
    }
  };
  useEffect(() => {
    load();
    api
      .imageModels()
      .then((ms) => {
        setModels(ms.map(withKnownPrice));
        setModel(ms[0]?.id || "");
      })
      .catch(() => {}); // the picture model from Settings is used
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project.id, shot.id]);
  usePoll(load, { enabled: !!made?.some((j) => RUNNING.includes(j.status)), interval: 2500, liveInterval: 2500 });

  const refs = useMemo(() => shotReferences(shot, castAssets), [shot, castAssets]);
  const priceOf = (m: ModelOption | undefined) => {
    const editor = editorFor(m, pictureIntent(refs), refs.length);
    return priceSuffix(editor ? editorPriceText(editor, refs.length) : m?.price_text, refs.length > 0);
  };
  const priceText = priceOf(models.find((m) => m.id === model));

  const make = async () => {
    setStarting(true);
    try {
      const job = await api.makeShotPicture(project.id, shot.id, { prompt, ...(model ? { model } : {}) });
      setMade((cur) => [job, ...(cur ?? []).filter((j) => j.id !== job.id)]);
    } catch (e) {
      toast.error(errorText(e, "Couldn't make the picture"));
    } finally {
      setStarting(false);
    }
  };

  const choose = async (body: { studio_job_id?: number; asset_id?: number }) => {
    setChoosing(true);
    try {
      await api.chooseShotPicture(project.id, shot.id, body);
      toast.success(
        body.studio_job_id || body.asset_id
          ? `Shot ${shot.shot_order}'s next clip starts from this picture`
          : `Shot ${shot.shot_order}'s next clip is made without a picture`
      );
      onChanged();
    } catch (e) {
      toast.error(errorText(e, "Couldn't change the picture"));
    } finally {
      setChoosing(false);
    }
  };

  if (picking)
    return (
      <PicturePicker
        onClose={() => setPicking(false)}
        onPick={(p) => {
          setPicking(false);
          choose(p.kind === "studio" ? { studio_job_id: p.id } : { asset_id: p.id });
        }}
      />
    );

  return (
    <Dialog title={`Picture for shot ${shot.shot_order}`} onClose={onClose} className="max-w-3xl">
      <p className="text-sm text-ink-300">
        See the shot as a still picture before you pay for its clip
        {clipCost ? ` (about ${usd(clipCost)})` : ""}. Not right? Change the words and make another. The clip then
        starts from exactly the picture you choose.
      </p>

      {chosen && (
        <div className="flex flex-wrap items-start gap-3 rounded-md border border-accent/60 p-3">
          {!chosen.missing && (
            <img
              src={api.mediaUrl(chosen.url)}
              alt={`The picture shot ${shot.shot_order} starts from`}
              className="w-28 max-h-40 rounded-sm bg-black object-contain"
              onLoad={(e) => {
                const { naturalWidth: w, naturalHeight: h } = e.currentTarget;
                const want = SHAPES[project.aspect_ratio];
                setOffShape(want && w && h && Math.abs(Math.log(w / h / want)) > 0.15 ? chosen.url : "");
              }}
            />
          )}
          <div className="flex-1 min-w-48 space-y-2 text-sm">
            <p className={chosen.missing ? "text-amber-300" : "text-ink-100"}>
              {chosen.missing
                ? clipReady
                  ? "The picture this shot's clip was made from was deleted. The clip is still fine; a new one needs another picture, or none."
                  : "The picture this shot starts from was deleted. Choose another one, or make the clip without a picture."
                : clipReady
                  ? "The clip was made from this picture."
                  : "The next clip starts from this picture. “Generate video” or “New clip” makes it."}
            </p>
            {offShape !== "" && offShape === chosen.url && (
              <p className="text-xs text-amber-300">
                This picture isn&apos;t {project.aspect_ratio} like your video, so its edges may be cut off.
              </p>
            )}
            <button
              className="btn-ghost text-xs disabled:opacity-50"
              onClick={() => choose({})}
              disabled={choosing || !!locked}
            >
              Make the clip without a picture
            </button>
          </div>
        </div>
      )}
      {locked && <p className="text-xs text-amber-300">You can make pictures now, and choose one later. {locked}</p>}

      <div className="space-y-2">
        <label className="label" htmlFor="shot-picture-prompt">
          What the picture shows
        </label>
        <AutoTextarea
          id="shot-picture-prompt"
          className="input min-h-[80px]"
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
        />
        <p className="text-xs text-ink-400">
          Changing this changes only the picture. The shot keeps its own words for how the clip moves.
          {refs.length > 0 &&
            ` It's made with ${refs.length === 1 ? "the shot's reference picture" : `the shot's ${refs.length} reference pictures`}.`}
        </p>
        <div className="flex flex-wrap items-end gap-2">
          {models.length > 1 && (
            <div className="min-w-48 flex-1">
              <label className="label" htmlFor="shot-picture-model">
                Picture model
              </label>
              <select
                id="shot-picture-model"
                className="input text-sm"
                value={model}
                onChange={(e) => setModel(e.target.value)}
              >
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                    {priceOf(m)}
                  </option>
                ))}
              </select>
            </div>
          )}
          <button className="btn-primary disabled:opacity-50" onClick={make} disabled={starting || !prompt.trim()}>
            {starting ? "Sending…" : `${made?.length ? "Make another" : "Make a picture"}${priceText}`}
          </button>
          <button
            className="btn-ghost disabled:opacity-50"
            onClick={() => setPicking(true)}
            disabled={choosing || !!locked}
          >
            Use one I have
          </button>
        </div>
        {!priceText && (
          <p className="text-xs text-ink-400">
            You pay for each picture you make. This model&apos;s price isn&apos;t listed; a picture is usually $0.03 to $0.15.
          </p>
        )}
      </div>

      {made === null ? (
        <div className="h-24 skeleton" aria-busy="true" />
      ) : (
        made.length > 0 && (
          <ul className="grid grid-cols-2 sm:grid-cols-3 gap-3" aria-label="Pictures made for this shot">
            {made.map((j) => {
              const inUse = chosen?.kind === "studio" && chosen.id === j.id;
              const ready = ["completed", "saved"].includes(j.status);
              return (
                <li
                  key={j.id}
                  className={clsx("rounded-md border p-2 space-y-2", inUse ? "border-accent" : "border-ink-700")}
                >
                  {ready ? (
                    <div className="relative">
                      <img
                        src={api.small(api.studioPreview(j.id), "m")}
                        alt={j.prompt}
                        className="w-full h-56 rounded-sm bg-black object-contain"
                      />
                      {/* Over the picture: holding it on a phone reaches the full file, not the small copy. */}
                      <a
                        href={api.studioPreview(j.id)}
                        target="_blank"
                        rel="noreferrer"
                        className="absolute inset-0 rounded-sm focus-visible:outline-2 focus-visible:outline-accent"
                        aria-label="Open the picture full size"
                        title="Open it full size"
                      />
                    </div>
                  ) : RUNNING.includes(j.status) ? (
                    <div
                      className="h-56 rounded-sm skeleton flex items-center justify-center text-xs text-ink-300"
                      role="status"
                    >
                      Making the picture…
                    </div>
                  ) : (
                    <div className="h-56 rounded-sm bg-ink-800 p-2 overflow-y-auto text-xs text-amber-300">
                      {j.error || "This picture couldn't be made."}
                    </div>
                  )}
                  <p className="text-xs text-ink-300 line-clamp-2" title={j.prompt}>
                    {j.prompt}
                  </p>
                  {inUse ? (
                    <span className="chip text-xs py-0.5 chip-active">The clip starts from this</span>
                  ) : (
                    ready && (
                      <button
                        className="btn-ghost w-full text-xs disabled:opacity-50"
                        onClick={() => choose({ studio_job_id: j.id })}
                        disabled={choosing || !!locked}
                      >
                        Use this picture
                      </button>
                    )
                  )}
                </li>
              );
            })}
          </ul>
        )
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-ink-400">
          {made?.length ? "They're also kept in the Studio, in a folder named after this video." : ""}
        </p>
        <button className="btn-ghost text-xs" onClick={onClose}>
          Close
        </button>
      </div>
    </Dialog>
  );
}
