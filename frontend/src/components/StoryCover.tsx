"use client";
import { useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { useToast } from "@/components/Toaster";
import { api, CoverPlace, errorText, Render } from "@/lib/api";

const PLACES: { id: CoverPlace; label: string }[] = [
  { id: "auto", label: "Automatic" },
  { id: "top", label: "Top" },
  { id: "middle", label: "Middle" },
  { id: "bottom", label: "Bottom" },
];

/** Words on the cover of a story's finished video: shown as they would look
 *  while they are typed, and used only when the person says so. */
export function StoryCover({ render, onChanged }: { render: Render; onChanged: (r: Render) => void }) {
  const toast = useToast();
  const saved = render.composition_json?.cover as { words?: string; place?: CoverPlace; version?: number } | undefined;
  const now = { words: saved?.words || "", place: saved?.place || "auto" };
  const [words, setWords] = useState<string | null>(null); // null: not loaded yet
  const [place, setPlace] = useState<CoverPlace>(now.place);
  const [look, setLook] = useState<{ image: string; cut: boolean; of: string } | null>(null);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const asked = useRef(0);

  useEffect(() => {
    let gone = false;
    api.getCover(render.id).then(
      (c) => {
        if (gone) return;
        setWords(c.words || c.suggested);
        setPlace(c.place);
      },
      (e) => !gone && (setProblem(errorText(e, "Couldn't load the cover")), setWords(now.words))
    );
    return () => {
      gone = true;
    };
  }, [render.id]);

  const text = (words ?? "").trim();
  const key = `${place}:${text}`;
  const isNow = !!text && text === now.words && place === now.place;
  // The words as they would look, a moment after the last change.
  useEffect(() => {
    const n = ++asked.current;
    if (words === null) return;
    if (!text || isNow) {
      setLook(null);
      setProblem("");
      return;
    }
    const t = setTimeout(async () => {
      try {
        const c = await api.previewCover(render.id, { words: text, place });
        if (n !== asked.current) return;
        setLook({ ...c, of: key });
        setProblem("");
      } catch (e) {
        if (n !== asked.current) return;
        setLook(null);
        setProblem(errorText(e, "Couldn't draw the cover"));
      }
    }, 400);
    return () => clearTimeout(t);
  }, [key, isNow, words === null, render.id]);

  const save = async (w: string) => {
    setBusy(true);
    try {
      const r = await api.saveCover(render.id, { words: w, place });
      onChanged(r);
      if (w) setWords(r.composition_json?.cover?.words || w);
      toast.success(w ? "This is the cover now" : "The cover is the picture without words again");
    } catch (e) {
      setProblem(errorText(e, "Couldn't change the cover"));
    } finally {
      setBusy(false);
    }
  };

  const ready = !!look && look.of === key && !busy;
  const id = `cover-${render.id}`;
  return (
    <section className="card p-4" aria-labelledby={`${id}-h`}>
      <h2 id={`${id}-h`} className="font-medium">Cover</h2>
      <p className="text-xs text-ink-400 mt-0.5 mb-3">
        The picture people see before they press play. The story&apos;s name on it helps them find it in a list. The video itself stays as it is.
      </p>
      <div className="grid gap-4 md:grid-cols-2">
        <div>
          <img
            src={look ? look.image : api.renderThumb(render.id, saved?.version)}
            alt={look ? `Cover with the words “${text}”, not used yet` : now.words ? `The cover, with the words “${now.words}”` : "The cover, without words"}
            className={clsx("w-full aspect-video rounded-lg object-cover bg-ink-800", look && look.of !== key && "opacity-60")}
          />
          <p className="text-xs text-ink-400 mt-1.5" aria-live="polite">
            {look ? "A preview. Nothing changes until you use it." : "This is the cover now."}
          </p>
        </div>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (ready) save(text);
          }}
        >
          <div>
            <label className="label" htmlFor={id}>Words on the cover</label>
            <input
              id={id}
              className="input"
              maxLength={120}
              value={words ?? ""}
              disabled={words === null}
              onChange={(e) => setWords(e.target.value)}
            />
          </div>
          <div>
            <div className="label">Where</div>
            <div role="group" aria-label="Where the words go" className="flex flex-wrap gap-2">
              {PLACES.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  aria-pressed={place === p.id}
                  onClick={() => setPlace(p.id)}
                  className={clsx("chip text-xs", place === p.id && "chip-active")}
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>
          {problem && <p className="text-xs text-amber-200" role="alert">{problem}</p>}
          {look?.cut && look.of === key && (
            <p className="text-xs text-amber-200">These words are too long to show whole. Try fewer.</p>
          )}
          <div className="flex flex-wrap gap-2">
            <button type="submit" className="btn-primary" disabled={!ready}>
              {busy ? "Saving…" : isNow ? "In use" : "Use this cover"}
            </button>
            {now.words && (
              <button type="button" className="btn-ghost" disabled={busy} onClick={() => save("")}>
                No words
              </button>
            )}
          </div>
        </form>
      </div>
    </section>
  );
}
