"use client";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { PicturePicker } from "@/components/ambient/ScenePicture";
import { useEvents } from "@/components/NotificationsProvider";
import { PictureInFrame } from "@/components/PictureInFrame";
import { fmtClock } from "@/components/sound/RenderPanel";
import { useToast } from "@/components/Toaster";
import { api, errorText, type SoundStory, type StoryVideo } from "@/lib/api";
import { carryPicks } from "@/lib/storyPictures";
import type { Made } from "@/lib/storySteps";
import { usePoll } from "@/lib/usePoll";

type Pick = { kind: "studio" | "asset"; id: number; url: string };

const DARK_DEFAULT = 10;
// "Night closes in" takes this long, at most half the time until it is dark
// (services/story_compose.py NIGHT_SECONDS).
const NIGHT_SECONDS = 300;
// Measured on the server: about six minutes more for a five-minute night.
const NIGHT_WORK = 1.2;

/**
 * The finished story as a video: a picture for the first chapter, and for any
 * other chapter that should look different, from pictures already made. Free,
 * and made on the server, so the page can be left meanwhile.
 */
export function VideoPanel({
  story,
  dirty,
  onMade,
}: {
  story: SoundStory;
  /** Unsaved edits in the editor: they wouldn't be in the video. */
  dirty: boolean;
  /** Whether the video is finished and where it is, for the steps. */
  onMade: (v: { made: Made; href: string | null }) => void;
}) {
  const toast = useToast();
  const [data, setData] = useState<StoryVideo | null>(null);
  const [failed, setFailed] = useState(false);
  const [picks, setPicks] = useState<Record<number, Pick>>({});
  const [dark, setDark] = useState(false);
  const [darkAfter, setDarkAfter] = useState(String(DARK_DEFAULT));
  const [night, setNight] = useState(false);
  const [choosing, setChoosing] = useState<number | null>(null);
  const [sending, setSending] = useState(false);
  // The server's last choices fill the form once; after that it is the
  // person's, and moves with the chapters when the story is rendered again.
  const filled = useRef<StoryVideo | null>(null);

  const seq = useRef(0);
  const load = useCallback(async () => {
    const n = ++seq.current;
    try {
      const v = await api.storyVideo(story.id);
      if (n !== seq.current) return;
      setData(v);
      const before = filled.current;
      if (v.chapters.length > 0) filled.current = v;
      if (before && v.chapters.length > 0 && v.sound_render_id !== before.sound_render_id) {
        setPicks((now) => carryPicks(now, before.chapters, v.chapters));
        setChoosing(null);
      } else if (!before && v.chapters.length > 0) {
        setPicks(
          Object.fromEntries(
            v.chapters.flatMap((c) =>
              c.picture ? [[c.index, { ...c.picture, url: api.renderFileUrl(c.picture.url) }]] : []
            )
          )
        );
        setDark(v.dark_after_minutes != null);
        setDarkAfter(String(v.dark_after_minutes ?? DARK_DEFAULT));
        setNight(v.night);
      }
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, [story.id]);

  useEffect(() => {
    load();
  }, [load, story.status, story.updated_at]);

  const poke = usePoll(load, { enabled: !!data?.busy, interval: 3000 });
  useEvents(
    (ev) => ev.kind === "render" && data?.project_id != null && ev.project_id === data.project_id,
    () => poke()
  );

  const made: Made | undefined = !data ? undefined : data.busy ? "busy" : !data.video ? "" : data.video.outdated ? "old" : "ready";
  const href = data?.video ? `/projects/${data.project_id}/render?id=${data.video.render_id}` : null;
  useEffect(() => {
    if (made !== undefined) onMade({ made, href });
  }, [made, href, onMade]);

  if (!data)
    return (
      <section className="card p-3 text-sm text-ink-300" aria-live="polite">
        {failed ? "The video part couldn't be loaded. " : "Loading…"}
        {failed && (
          <button type="button" className="tap underline" onClick={() => load()}>
            Try again
          </button>
        )}
      </section>
    );

  const chapters = data.chapters;
  const chosen = chapters.filter((c) => picks[c.index]);
  const minutes = Number(darkAfter);
  const minutesOk = !dark || (Number.isInteger(minutes) && minutes >= 1 && minutes <= 600);
  const many = chapters.length > 1;
  const black = Math.min(minutes * 60, data.duration ?? Infinity);
  const nightSeconds = Math.min(NIGHT_SECONDS, black / 2);
  const extra = Math.max(1, Math.round((nightSeconds * NIGHT_WORK) / 60));
  const longer = `${extra} minute${extra === 1 ? "" : "s"}`;

  /** What a chapter shows: its own picture, else the one before it (and
   *  before the first one chosen, that one). */
  const shown = (i: number): Pick | null => {
    for (let k = i; k >= 0; k--) if (picks[chapters[k].index]) return picks[chapters[k].index];
    return chosen[0] ? picks[chosen[0].index] : null;
  };

  const make = async () => {
    if (dirty) {
      toast.error("Save or discard your changes first.");
      return;
    }
    if (data.sound_render_id == null) return;
    setSending(true);
    try {
      const made = await api.makeStoryVideo(story.id, {
        sound_render_id: data.sound_render_id,
        pictures: chosen.map((c) => ({ chapter: c.index, kind: picks[c.index].kind, id: picks[c.index].id })),
        dark_after_minutes: dark ? minutes : null,
        night: dark && night,
      });
      // Shown as busy from the answer itself, even if the refresh below fails.
      setData((d) => d && { ...d, busy: true, error: "", project_id: made.project_id });
    } catch (e) {
      toast.error(errorText(e, "The video couldn't be started"));
    } finally {
      setSending(false);
      load();
    }
  };

  const cancel = async () => {
    if (data.project_id == null) return;
    try {
      await api.cancelRender(data.project_id);
      toast.success("Cancelled");
    } catch (e) {
      toast.error(errorText(e, "It couldn't be cancelled"));
    } finally {
      load();
    }
  };

  return (
    <section className="card p-3" aria-labelledby="video-h" id="video">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 id="video-h" className="text-sm font-semibold">
            Video
          </h2>
          <p className="text-xs text-ink-400">
            Shows your pictures while the finished audio plays, ready for YouTube. Free: it uses pictures you already have.
          </p>
        </div>
        {data.busy ? (
          <button type="button" className="btn-ghost" onClick={cancel}>
            Cancel
          </button>
        ) : null}
      </div>

      {data.blocked && !data.busy && (
        <p className="mt-2 rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-2 text-xs text-sky-200">
          {data.blocked}
        </p>
      )}
      {data.busy && (
        <p className="mt-3 text-sm text-ink-200" aria-live="polite">
          Making the video… It takes a few minutes, and you can leave this page.
        </p>
      )}
      {data.error && (
        <p className="mt-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          The last video wasn&apos;t made: {data.error}
        </p>
      )}

      {data.video && (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <img
            src={api.renderThumb(data.video.render_id)}
            alt=""
            className="h-16 aspect-video rounded-md object-cover bg-ink-800"
          />
          <div className="text-xs text-ink-300">
            <Link href={href ?? ""} className="btn-primary text-sm">
              Watch and publish
            </Link>
            {data.video.outdated && <p className="mt-2">Made from an earlier version of the story.</p>}
          </div>
        </div>
      )}

      {chapters.length > 0 && !data.busy && (
        <>
          {many && (
            <p className="mt-3 text-xs text-ink-300">
              One picture is enough for the whole story. If you give a chapter its own, the video changes to it there.
            </p>
          )}
          <ol className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {chapters.map((c, i) => {
              const own = picks[c.index];
              const pic = shown(i);
              return (
                <li key={c.index} className="flex items-center gap-3 rounded-lg border border-ink-800 p-2">
                  <button
                    type="button"
                    onClick={() => setChoosing(c.index)}
                    className="shrink-0 h-14 aspect-video rounded-md overflow-hidden bg-ink-800 border border-ink-700 hover:border-iris/60 text-xs text-ink-200"
                    aria-label={`${own ? "Change" : "Choose"} the picture for ${c.title}`}
                  >
                    {pic ? (
                      <span className={`block h-full w-full ${own ? "" : "opacity-60"}`}>
                        <PictureInFrame key={pic.url} url={pic.url} />
                      </span>
                    ) : (
                      "Choose"
                    )}
                  </button>
                  <div className="min-w-0 text-xs">
                    <div className="line-clamp-2 text-ink-200" title={c.title}>
                      {c.title}
                    </div>
                    <div className="text-ink-400 truncate">
                      <span className="tabular-nums">{fmtClock(c.start)}</span>
                      {!own && pic && " · same picture"}
                    </div>
                    <div className="-mb-1 flex gap-4">
                      <button type="button" className="min-h-9 pointer-coarse:min-h-11 underline text-ink-200" onClick={() => setChoosing(c.index)}>
                        {own ? "Change" : "Choose"}
                      </button>
                      {own && (
                        <button
                          type="button"
                          className="min-h-9 pointer-coarse:min-h-11 underline text-ink-300"
                          onClick={() => setPicks(({ [c.index]: _gone, ...rest }) => rest)}
                        >
                          Remove
                        </button>
                      )}
                    </div>
                  </div>
                </li>
              );
            })}
          </ol>
          <div className="mt-3 flex items-center gap-2 text-xs text-ink-200">
            <label className="inline-flex items-center gap-2 min-h-9">
              <input type="checkbox" className="accent-iris" checked={dark} onChange={(e) => setDark(e.target.checked)} />
              Go black after
            </label>
            <input
              className="input w-16 py-1 text-xs"
              inputMode="numeric"
              aria-label="Minutes before the screen goes black"
              value={darkAfter}
              disabled={!dark}
              onChange={(e) => setDarkAfter(e.target.value.replace(/\D/g, "").slice(0, 3))}
            />
            <span>minutes</span>
          </div>
          {dark && (
            <fieldset className="mt-1 text-xs text-ink-200">
              <legend className="sr-only">How it goes black</legend>
              {[
                { on: false, label: "Fade to black in half a minute" },
                { on: true, label: "Night closes in: slowly darker, the brightest spot last" },
              ].map((o) => (
                <label key={o.label} className="flex items-center gap-2 min-h-9 pointer-coarse:min-h-11">
                  <input
                    type="radio"
                    name="how-it-goes-black"
                    className="accent-iris"
                    checked={night === o.on}
                    onChange={() => setNight(o.on)}
                  />
                  {o.label}
                </label>
              ))}
            </fieldset>
          )}
          <p className="text-xs text-ink-400">
            {dark && night && minutesOk
              ? `It starts to get darker at ${fmtClock(black - nightSeconds)} and is black at ${fmtClock(black)}${black < minutes * 60 ? ", when the story ends" : ". The story plays on"}. Making the video takes about ${longer} longer.`
              : "Good for falling asleep: the screen fades to black and the story plays on."}
          </p>
          <div className="mt-3 flex flex-wrap items-center gap-3 border-t border-ink-800 pt-3">
            <button
              type="button"
              className={made === "ready" ? "btn-ghost" : "btn-primary"}
              disabled={sending || !!data.blocked || chosen.length === 0 || !minutesOk}
              onClick={make}
            >
              {sending ? "Starting…" : data.video ? "Make it again ($0)" : "Make the video ($0)"}
            </button>
            {!data.blocked && (
              <span className={chosen.length === 0 || !minutesOk ? "text-xs text-amber-300" : "text-xs text-ink-300"}>
                {chosen.length === 0
                  ? "Choose a picture first."
                  : !minutesOk
                    ? "The minutes must be a number from 1 to 600."
                    : "It takes a few minutes, and you can leave this page meanwhile."}
              </span>
            )}
          </div>
          {data.flagged > 0 && (
            <p className="mt-2 text-xs text-amber-300">
              {data.flagged} clip{data.flagged === 1 ? "" : "s"} marked to check {data.flagged === 1 ? "is" : "are"} in
              this story. Listen to {data.flagged === 1 ? "it" : "them"} before you publish the video.
            </p>
          )}
        </>
      )}

      {choosing !== null && (
        <PicturePicker
          onClose={() => setChoosing(null)}
          onPick={(p) => {
            setPicks((now) => ({ ...now, [choosing]: { kind: p.kind, id: p.id, url: p.url } }));
            setChoosing(null);
          }}
        />
      )}
    </section>
  );
}
