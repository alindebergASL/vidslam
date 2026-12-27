"use client";
import { useEffect, useState } from "react";
import { Dialog } from "@/components/Dialog";
import { priceSuffix } from "@/components/ImageOps";
import { editorFor, editorPriceText, type ModelOption } from "@/components/StudioLibrary";
import { api, errorText, type ImageOpSource, type StudioJob } from "@/lib/api";

/** The picture models that can change a picture they are sent. */
export function changeModels(models: ModelOption[]): ModelOption[] {
  return models.filter((m) => m.takes_pictures);
}

/** " · about $0.06" for one change with this model (the picture goes along as
 *  a reference picture, so that price counts); "" when it isn't known. */
export function changePrice(m: ModelOption | undefined): string {
  const editor = editorFor(m, "guide", 1);
  return priceSuffix(editor ? editorPriceText(editor, 1) : m?.price_text, true);
}

/**
 * "Change this…": say what should be different, and a new version is made
 * from the picture itself. The original stays; the new one lands beside it.
 */
export function ChangePictureDialog({
  source,
  pictureUrl,
  label,
  ownModel,
  models,
  modelsLoaded,
  onClose,
  onStarted,
}: {
  source: ImageOpSource;
  pictureUrl: string;
  /** What the picture is called on its tile. */
  label: string;
  /** The model that made the picture, picked first when it can change one. */
  ownModel?: string;
  /** Every picture model; only those that take a picture are offered. */
  models: ModelOption[];
  /** The models list was asked for: none after this means none can. */
  modelsLoaded: boolean;
  onClose: () => void;
  onStarted: (job: StudioJob) => void;
}) {
  const offered = changeModels(models);
  const first = () => (offered.find((m) => m.id === ownModel) || offered[0])?.id || "";
  const [model, setModel] = useState(first);
  const [what, setWhat] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The models list may arrive after the dialog opened.
  useEffect(() => {
    if (!model && offered.length) setModel(first());
  }, [offered.length]); // eslint-disable-line react-hooks/exhaustive-deps

  const picked = offered.find((m) => m.id === model);
  const price = changePrice(picked);
  const none = modelsLoaded && offered.length === 0;
  const start = async () => {
    setBusy(true);
    setError(null);
    try {
      onStarted(await api.changePicture(source, { prompt: what.trim(), model: model || undefined }));
    } catch (e) {
      setError(errorText(e, "Couldn't start the change"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog title="Change this picture" onClose={onClose}>
      <div className="flex gap-3">
        <img src={pictureUrl} alt={label} className="h-28 w-20 shrink-0 rounded-md border border-ink-800 object-cover" />
        <p className="text-xs text-ink-300">
          Say what should be different. A new version is made from this picture, and everything you don&apos;t mention
          is kept as well as the model can. The original stays.
        </p>
      </div>
      <div>
        <label htmlFor="change-what" className="label">
          What should change?
        </label>
        <textarea
          id="change-what"
          className="input text-sm min-h-20"
          value={what}
          onChange={(e) => setWhat(e.target.value)}
          maxLength={2000}
          autoFocus
          placeholder="e.g. make the coat red · put her on a beach at sunset · remove the cup"
        />
      </div>
      {none ? (
        <p className="text-xs text-amber-200">
          None of your picture models can change a picture. Pick one that takes a picture in{" "}
          <a href="/settings#models" className="underline">
            Settings → Models
          </a>
          .
        </p>
      ) : (
        <div>
          <label htmlFor="change-model" className="label">
            Picture model
          </label>
          <select id="change-model" className="input text-sm" value={model} onChange={(e) => setModel(e.target.value)}>
            {offered.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
                {changePrice(m)}
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-ink-400">
            Only models that can work from a picture are listed.
            {picked && !price ? " This model's price isn't listed; a picture is usually $0.03 to $0.15." : ""}
          </p>
        </div>
      )}
      {error && (
        <p className="text-xs text-accent" role="alert">
          {error}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-ghost text-sm" onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn-primary text-sm disabled:opacity-50"
          onClick={start}
          disabled={busy || none || !what.trim()}
        >
          {busy ? "Sending…" : `Make the change${price}`}
        </button>
      </div>
    </Dialog>
  );
}
